import asyncio
import logging
import re
import secrets
import time
from collections import OrderedDict

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import (
    BadRequest,
    ChatMigrated,
    Forbidden,
    NetworkError,
    RetryAfter,
    TelegramError,
    TimedOut,
)

from app.db import conn
from app.messages import ACCESS_DENIED
from app.permissions import is_superuser

logger = logging.getLogger(__name__)

ALLOWED_CHAT_TYPES = ("group", "supergroup")
# Supergroup and channel IDs are "-100" followed by up to 10 digits, so they
# are always <= -1000000000000. Used only when Telegram did not return a type.
SUPERGROUP_CHANNEL_MAX_ID = -1000000000000
CHAT_ID_RE = re.compile(r"^-?[0-9]{1,19}\Z")
MAX_BIGINT = 2**63 - 1

GROUPS_PAGE_SIZE = 15
# "groups_p_<8 hex>_<page>" is at most 24 bytes. Telegram allows 64.
GROUPS_CALLBACK_RE = re.compile(r"^groups_p_([0-9a-f]{8})_([0-9]{1,6})\Z")
MAX_VIEWS = 500
VIEW_TTL_SECONDS = 3600
CACHE_TTL_SECONDS = 600
MAX_CACHE_ENTRIES = 500
MAX_NAME_LENGTH = 80
PAGE_FAILED = "⚠ Could not load the group list. Please try again."

# Telegram answers these when a callback query is too old to be answered.
EXPIRED_QUERY_MARKERS = (
    "query is too old",
    "response timeout expired",
    "query id is invalid",
)


class ChatInfo:
    """Result of one metadata lookup. Temporary failures are not cached."""

    __slots__ = ("status", "name", "chat_type", "new_chat_id", "halt")

    def __init__(self, status, name=None, chat_type=None, new_chat_id=None, halt=False):
        self.status = status
        self.name = name
        self.chat_type = chat_type
        self.new_chat_id = new_chat_id
        # halt is set only for RetryAfter and TimedOut. It is not cached.
        self.halt = halt


class GroupsView:
    """Who opened a paged list, and in which chat the buttons are valid."""

    __slots__ = ("owner", "chat_id", "touched")

    def __init__(self, owner, chat_id):
        self.owner = owner
        self.chat_id = chat_id
        self.touched = time.monotonic()


VIEWS = OrderedDict()
# chat_id -> (stored_at, ChatInfo). Never holds a temporary failure.
METADATA_CACHE = OrderedDict()


def ensure_allowed_groups_table():
    cursor = conn.cursor()
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS allowed_groups (
            chat_id BIGINT PRIMARY KEY,
            added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )


def cache_get(chat_id):
    item = METADATA_CACHE.get(chat_id)
    if item is None:
        return None
    stored_at, info = item
    if time.monotonic() - stored_at > CACHE_TTL_SECONDS:
        del METADATA_CACHE[chat_id]
        return None
    METADATA_CACHE.move_to_end(chat_id)
    return info


def cache_put(chat_id, info):
    now = time.monotonic()
    METADATA_CACHE[chat_id] = (now, info)
    METADATA_CACHE.move_to_end(chat_id)
    expired = [
        key
        for key, (stored_at, _info) in METADATA_CACHE.items()
        if now - stored_at > CACHE_TTL_SECONDS
    ]
    for key in expired:
        del METADATA_CACHE[key]
    while len(METADATA_CACHE) > MAX_CACHE_ENTRIES:
        METADATA_CACHE.popitem(last=False)


def purge_views(now):
    while VIEWS:
        token, view = next(iter(VIEWS.items()))
        if now - view.touched <= VIEW_TTL_SECONDS and len(VIEWS) <= MAX_VIEWS:
            break
        del VIEWS[token]


def remember_view(owner, chat_id):
    purge_views(time.monotonic())
    token = secrets.token_hex(4)
    while token in VIEWS:
        token = secrets.token_hex(4)
    VIEWS[token] = GroupsView(owner, chat_id)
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


async def answer_callback(query, *args, **kwargs):
    """Answer a callback query, ignoring only an expired or invalid query."""
    try:
        await query.answer(*args, **kwargs)
        return True
    except BadRequest as exc:
        if not any(marker in str(exc).lower() for marker in EXPIRED_QUERY_MARKERS):
            raise
        return False


async def require_superuser(update):
    """True for a superuser. Anyone else is refused.

    Channel posts have no user at all, so they can never be a superuser; they
    are ignored without a reply instead of crashing the handler.
    """
    user = update.effective_user
    if user is None:
        return False
    if not is_superuser(user.id):
        await update.effective_message.reply_text(ACCESS_DENIED)
        return False
    return True


def parse_chat_id(value):
    """Returns the int chat ID, or None if the text is not a valid chat ID."""
    if not CHAT_ID_RE.match(value):
        return None
    chat_id = int(value)
    if chat_id == 0 or abs(chat_id) > MAX_BIGINT:
        return None
    return chat_id


def classify_chat_id(chat_id):
    """Type guess from the ID alone. Nothing here is verified with Telegram."""
    if chat_id > 0:
        return "private chat", True
    if chat_id <= SUPERGROUP_CHANNEL_MAX_ID:
        return "supergroup/channel (unverified)", False
    return "group (unverified)", False


def clean_name(value):
    text = " ".join(str(value).split())
    if len(text) > MAX_NAME_LENGTH:
        return text[: MAX_NAME_LENGTH - 1] + "…"
    return text


def chat_name(chat):
    title = getattr(chat, "title", None)
    if title:
        return clean_name(title)
    full_name = getattr(chat, "full_name", None)
    if full_name:
        return clean_name(full_name)
    username = getattr(chat, "username", None)
    if username:
        return "@" + clean_name(username).lstrip("@")
    return None


def chat_type_name(chat):
    chat_type = getattr(chat, "type", None)
    value = getattr(chat_type, "value", chat_type)
    if not value:
        return None
    return str(value)


async def lookup_chat(bot, chat_id):
    """Look up one chat. Temporary failures are returned but not cached."""
    cached = cache_get(chat_id)
    if cached is not None:
        return cached
    try:
        chat = await bot.get_chat(chat_id)
    except ChatMigrated as exc:
        info = ChatInfo("migrated", new_chat_id=exc.new_chat_id)
    except Forbidden:
        info = ChatInfo("forbidden")
    except BadRequest:
        # BadRequest is a NetworkError, so it must be handled before that one.
        info = ChatInfo("unavailable")
    except (RetryAfter, TimedOut):
        # Flood control or a hung request. The caller stops the rest of the page.
        return ChatInfo("unknown", halt=True)
    except (NetworkError, TelegramError):
        return ChatInfo("unknown")
    else:
        info = ChatInfo(
            "available",
            name=chat_name(chat),
            chat_type=chat_type_name(chat),
        )
    cache_put(chat_id, info)
    return info


async def allowgroup(update, context):
    if not await require_superuser(update):
        return
    message = update.effective_message
    chat = update.effective_chat
    if context.args:
        await message.reply_text(
            "📘 Usage:\n/allowgroup\nRun it inside the group you want to allow."
        )
        return
    if chat.type not in ALLOWED_CHAT_TYPES:
        await message.reply_text(
            "⚠ /allowgroup only works inside a group or supergroup "
            f"(this is a {chat.type} chat)."
        )
        return
    ensure_allowed_groups_table()
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT IGNORE INTO allowed_groups (chat_id)
        VALUES (%s)
        """,
        (chat.id,),
    )
    label = f"{chat.title or 'untitled'} ({chat.id})"
    if cursor.rowcount == 1:
        await message.reply_text(f"👥 Group allowed: {label}")
    else:
        await message.reply_text(f"👥 Group already allowed: {label}")


async def removegroup(update, context):
    if not await require_superuser(update):
        return
    message = update.effective_message
    chat = update.effective_chat
    if len(context.args) > 1:
        await message.reply_text("📘 Usage:\n/removegroup [chat_id]")
        return
    if context.args:
        chat_id = parse_chat_id(context.args[0])
        if chat_id is None:
            await message.reply_text("📘 Usage:\n/removegroup [chat_id]")
            return
        label = str(chat_id)
    else:
        chat_id = chat.id
        label = f"{chat.title} ({chat_id})" if chat.title else str(chat_id)
    ensure_allowed_groups_table()
    cursor = conn.cursor()
    cursor.execute(
        "DELETE FROM allowed_groups WHERE chat_id=%s",
        (chat_id,),
    )
    if cursor.rowcount == 0:
        await message.reply_text(f"⚠ Chat {chat_id} is not in the allowed list.")
        return
    text = f"👥 Group removed: {label}"
    if chat_id > 0:
        text += (
            "\n⚠ This was a private chat ID. Removing it can take away that "
            "user's access in direct messages while the bot is in restricted mode."
        )
    await message.reply_text(text)


def fetch_allowed_ids():
    ensure_allowed_groups_table()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT chat_id
        FROM allowed_groups
        ORDER BY chat_id
        """
    )
    return [row[0] for row in cursor.fetchall()]


def format_entry(number, chat_id, info):
    lines = [f"{number}. {chat_id}"]
    if info.status == "available":
        if info.name:
            lines.append(f"   Name: {info.name}")
        if info.chat_type:
            lines.append(f"   Type: {info.chat_type}")
        lines.append("   Status: available")
    elif info.status == "migrated":
        lines.append(f"   Status: migrated to {info.new_chat_id}")
        lines.append("   ⚠ Old ID kept. Allow the new group, then remove this ID.")
    elif info.status == "forbidden":
        lines.append("   Status: no access")
        lines.append(f"   Type: {classify_chat_id(chat_id)[0]}")
    elif info.status == "unavailable":
        lines.append("   Status: unavailable")
        lines.append(f"   Type: {classify_chat_id(chat_id)[0]}")
    else:
        lines.append("   Status: check failed")
        lines.append(f"   Type: {classify_chat_id(chat_id)[0]}")
    if chat_id > 0:
        lines.append("   ⚠ Legacy entry")
    return "\n".join(lines)


async def build_groups_page(bot, ids, page, token):
    """Returns (text, markup_or_None, page) for a 1-based page number."""
    total = len(ids)
    pages = max(1, -(-total // GROUPS_PAGE_SIZE))
    page = min(max(page, 1), pages)
    if total == 0:
        return "👥 No allowed groups found", None, 1
    start = (page - 1) * GROUPS_PAGE_SIZE
    page_ids = ids[start:start + GROUPS_PAGE_SIZE]
    entries = []
    halt = False
    for offset, chat_id in enumerate(page_ids, start + 1):
        if halt:
            info = ChatInfo("unknown")
        else:
            info = await lookup_chat(bot, chat_id)
            halt = info.halt
        entries.append(format_entry(offset, chat_id, info))
    lines = [f"👥 Allowed Groups ({total})"]
    if pages > 1:
        lines.append(f"Page {page}/{pages}")
    lines += ["", "\n\n".join(entries)]
    if any(chat_id > 0 for chat_id in ids):
        lines.append(
            "\n⚠ Legacy entries are not groups. "
            "Remove one with /removegroup <chat_id>."
        )
    buttons = []
    if token is not None and page > 1:
        buttons.append(
            InlineKeyboardButton("⬅ Previous", callback_data=f"groups_p_{token}_{page - 1}")
        )
    if token is not None and page < pages:
        buttons.append(
            InlineKeyboardButton("Next ➡", callback_data=f"groups_p_{token}_{page + 1}")
        )
    markup = InlineKeyboardMarkup([buttons]) if buttons else None
    return "\n".join(lines), markup, page


async def allowedgroups(update, context):
    if not await require_superuser(update):
        return
    message = update.effective_message
    sent = False
    try:
        ids = fetch_allowed_ids()
        if not ids:
            await message.reply_text("👥 No allowed groups found")
            return
        pages = max(1, -(-len(ids) // GROUPS_PAGE_SIZE))
        token = None
        if pages > 1:
            token = remember_view(update.effective_user.id, update.effective_chat.id)
        text, markup, _page = await build_groups_page(context.bot, ids, 1, token)
        await message.reply_text(text, reply_markup=markup)
        sent = True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error("allowed groups page failed: %s", type(exc).__name__)
        if not sent:
            await message.reply_text(PAGE_FAILED)


async def groups_page_handler(update, context):
    """Previous/Next buttons of /allowedgroups. Never changes the allowlist.

    The list is global, but the button only works in the chat where it was
    opened. That chat comes from the message, never from the callback data.
    """
    query = update.callback_query
    if not query:
        return
    match = GROUPS_CALLBACK_RE.match(query.data or "")
    if not match or not query.from_user or not query.message or not query.message.chat:
        await answer_callback(query)
        return
    token, page = match.group(1), int(match.group(2))
    user_id = query.from_user.id
    view = get_view(token)
    if view is None:
        await answer_callback(
            query,
            "This group list has expired. Run /allowedgroups again.",
            show_alert=True,
        )
        return
    if user_id != view.owner:
        await answer_callback(
            query, "This list was requested by another user.", show_alert=True
        )
        return
    if query.message.chat.id != view.chat_id:
        await answer_callback(
            query, "This list belongs to another chat.", show_alert=True
        )
        return
    if not is_superuser(user_id):
        await answer_callback(query, ACCESS_DENIED, show_alert=True)
        return
    await answer_callback(query)
    edited = False
    try:
        ids = fetch_allowed_ids()
        text, markup, _page = await build_groups_page(
            context.bot, ids, page, token if len(ids) > GROUPS_PAGE_SIZE else None
        )
        try:
            await query.edit_message_text(text, reply_markup=markup)
            edited = True
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error("allowed groups page failed: %s", type(exc).__name__)
        if not edited:
            await query.edit_message_text(PAGE_FAILED)
