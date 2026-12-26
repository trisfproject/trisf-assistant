import re
import secrets
import time
from collections import OrderedDict

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, TelegramError

from app.db import conn
from app.features.notes import answer_callback
from app.messages import ACCESS_DENIED, GROUP_NOT_ALLOWED
from app.permissions import is_superuser
from app.runtime import OWNER_CONTACT, is_admin, is_restricted_mode_blocked

AUDIT_PAGE_SIZE = 10
# Values of audit_log.action written by log_action(). `/audit <action>` filters
# on these; any other first argument is treated as a target (as before).
AUDIT_ACTIONS = ("save", "update", "delete", "approve", "revoke")

# Callback data is "audit_p_<token>_<page>" (at most 23 bytes; Telegram allows
# 64). The filter itself is kept in memory under the token, because a target
# can be longer than the callback data limit. [0-9a-f] and \Z, not \w and $.
AUDIT_CALLBACK_RE = re.compile(r"^audit_p_([0-9a-f]{8})_([0-9]{1,6})\Z")
MAX_VIEWS = 500
VIEW_TTL_SECONDS = 3600


class AuditView:
    """Who asked for a paged audit list and with which filters.

    The chat is deliberately not stored: it is always taken from the message
    that carries the buttons.
    """

    __slots__ = ("owner", "action", "target", "user", "touched")

    def __init__(self, owner, action, target, user):
        self.owner = owner
        self.action = action
        self.target = target
        self.user = user
        self.touched = time.monotonic()


VIEWS = OrderedDict()


def purge_views(now):
    while VIEWS:
        token, view = next(iter(VIEWS.items()))
        if now - view.touched <= VIEW_TTL_SECONDS and len(VIEWS) <= MAX_VIEWS:
            break
        del VIEWS[token]


def remember_view(owner, action, target, user):
    purge_views(time.monotonic())
    token = secrets.token_hex(4)
    while token in VIEWS:
        token = secrets.token_hex(4)
    VIEWS[token] = AuditView(owner, action, target, user)
    purge_views(time.monotonic())
    return token


def get_view(token):
    now = time.monotonic()
    purge_views(now)
    view = VIEWS.get(token)
    if view is not None:
        view.touched = now
        VIEWS.move_to_end(token)
    return view


def build_where(chat, action, target, user):
    """WHERE clause made only of fixed fragments; values are bound params."""
    clauses, params = ["chat_id=%s"], [chat]
    if action is not None:
        clauses.append("action=%s")
        params.append(action)
    if target is not None:
        clauses.append("target=%s")
        params.append(target)
    if user is not None:
        clauses.append("user_id=%s")
        params.append(user)
    return " AND ".join(clauses), params


def fetch_audit_page(chat, action, target, user, page):
    """Returns (total, pages, page, rows) for a 1-based page, clamped to a
    valid page if entries were added or removed since it was requested."""
    where, params = build_where(chat, action, target, user)
    cursor = conn.cursor()
    cursor.execute(f"SELECT COUNT(*) FROM audit_log WHERE {where}", params)
    total = cursor.fetchone()[0]
    pages = max(1, -(-total // AUDIT_PAGE_SIZE))
    page = min(max(page, 1), pages)
    if total == 0:
        return 0, 1, 1, []
    cursor.execute(
        f"""
        SELECT action,target,user_id,created_at
        FROM audit_log
        WHERE {where}
        ORDER BY created_at DESC, id DESC
        LIMIT %s OFFSET %s
        """,
        params + [AUDIT_PAGE_SIZE, (page - 1) * AUDIT_PAGE_SIZE],
    )
    return total, pages, page, cursor.fetchall()


def render_audit_page(total, pages, page, rows, action, target, user, token):
    """Returns (text, markup_or_None)."""
    if total == 0:
        return "📊 No audit entries found", None
    noun = "entry" if total == 1 else "entries"
    lines = [f"📊 Audit log ({total} {noun})"]
    filters = []
    if action is not None:
        filters.append(f"action={action}")
    if target is not None:
        filters.append(f"target={target}")
    if user is not None:
        filters.append(f"user={user}")
    if filters:
        lines.append("Filter: " + ", ".join(filters))
    if pages > 1:
        lines.append(f"Page {page}/{pages}")
    lines.append("")
    for row_action, row_target, row_user, created_at in rows:
        label = f" {row_target}" if row_target else ""
        lines.append(f"{created_at} - {row_action}{label} by {row_user}")
    buttons = []
    if token is not None and page > 1:
        buttons.append(
            InlineKeyboardButton("⬅ Previous", callback_data=f"audit_p_{token}_{page - 1}")
        )
    if token is not None and page < pages:
        buttons.append(
            InlineKeyboardButton("Next ➡", callback_data=f"audit_p_{token}_{page + 1}")
        )
    return "\n".join(lines), InlineKeyboardMarkup([buttons]) if buttons else None


async def audit(update, context):
    if not await is_admin(update, context):
        await update.message.reply_text(ACCESS_DENIED)
        return

    chat = update.effective_chat.id
    action = target = user = None

    args = context.args
    if args:
        first = args[0].lower()
        if first == "target" and len(args) >= 2:
            # Explicit form, for a target that is named like an action.
            target = args[1]
        elif first in AUDIT_ACTIONS:
            action = first
        else:
            target = args[0]

    reply = update.message.reply_to_message
    # In forum topics Telegram reports the topic's first message as the "reply"
    # of every plain message; that is not a user choosing someone to filter by.
    if reply is not None and reply.forum_topic_created is None:
        if reply.from_user is None:
            await update.message.reply_text(
                "⚠ Could not determine the user of that message."
            )
            return
        user = reply.from_user.id

    total, pages, page, rows = fetch_audit_page(chat, action, target, user, 1)
    token = None
    if pages > 1:
        token = remember_view(update.effective_user.id, action, target, user)
    text, markup = render_audit_page(
        total, pages, page, rows, action, target, user, token
    )
    await update.message.reply_text(text, reply_markup=markup)


async def can_view_audit(context, chat_id, user_id):
    """Same rule as the command: superuser, or a Telegram group admin/owner."""
    if is_superuser(user_id):
        return True
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
    except TelegramError:
        return False
    return member.status in ("administrator", "creator")


async def audit_page_handler(update, context):
    """Previous/Next buttons of the /audit list.

    The chat comes from the message the button is attached to, never from the
    callback data. Only the user who requested the list can page through it,
    and only while they are still allowed to run /audit.
    """
    query = update.callback_query
    if not query:
        return
    match = AUDIT_CALLBACK_RE.match(query.data or "")
    if not match or not query.from_user or not query.message or not query.message.chat:
        await answer_callback(query)
        return
    token, page = match.group(1), int(match.group(2))
    chat_id = query.message.chat.id
    user_id = query.from_user.id

    if is_restricted_mode_blocked(chat_id, user_id):
        await answer_callback(query, GROUP_NOT_ALLOWED(OWNER_CONTACT), show_alert=True)
        return
    view = get_view(token)
    if view is None:
        await answer_callback(
            query, "This audit view has expired. Run /audit again.", show_alert=True
        )
        return
    if user_id != view.owner:
        await answer_callback(
            query, "This list was requested by another user.", show_alert=True
        )
        return
    if not await can_view_audit(context, chat_id, user_id):
        await answer_callback(query, ACCESS_DENIED, show_alert=True)
        return

    await answer_callback(query)
    total, pages, page, rows = fetch_audit_page(
        chat_id, view.action, view.target, view.user, page
    )
    text, markup = render_audit_page(
        total, pages, page, rows, view.action, view.target, view.user,
        token if pages > 1 else None,
    )
    try:
        await query.edit_message_text(text, reply_markup=markup)
    except BadRequest as exc:
        # Pressing the same button twice re-sends identical content.
        if "message is not modified" not in str(exc).lower():
            raise
