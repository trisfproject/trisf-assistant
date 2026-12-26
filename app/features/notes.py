import html
import logging
import re

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest

from app.db import conn
from app.features.note_markdown import button_rows, escape, render_note
from app.messages import ACCESS_DENIED, NOTE_NOT_FOUND, WRITE_DENIED
from app.permissions import is_writer
from app.runtime import (
    OWNER_CONTACT,
    check_group,
    is_admin,
    is_restricted_mode_blocked,
    log_action,
)
from app.messages import GROUP_NOT_ALLOWED

logger = logging.getLogger(__name__)

PLAIN_FALLBACK_LIMIT = 4000
NOTES_PAGE_SIZE = 15
# [0-9] and \Z, not \d and $: those would also accept other Unicode digits and a trailing newline.
NOTES_PAGE_CALLBACK_RE = re.compile(r"^notes_p_([0-9]{1,16})_([0-9]{1,6})\Z")
# Telegram answers these when a callback query is too old to be answered.
EXPIRED_QUERY_MARKERS = (
    "query is too old",
    "response timeout expired",
    "query id is invalid",
)


def command_content(update, fallback_args):
    text = update.message.text or update.message.caption or ""
    parts = text.split(maxsplit=2)

    if len(parts) >= 3:
        return parts[2]

    return " ".join(fallback_args)


def build_markup(buttons):
    if not buttons:
        return None
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(label, url=url) for label, url in row]
            for row in button_rows(buttons)
        ]
    )


async def send_note(message, key, content):
    """Show a note as normal Telegram text, with optional URL buttons.

    The stored Markdown is rendered to safe HTML. If Telegram still rejects
    the message, retry without the keyboard (buttons become plain links),
    then as plain text, so a note is always shown.
    """
    rendered = render_note(content)
    header = f"📌 {html.escape(key)}"
    body = rendered.html
    try:
        await message.reply_text(
            f"{header}\n\n{body}" if body else header,
            parse_mode="HTML",
            reply_markup=build_markup(rendered.buttons),
        )
        return
    except BadRequest as exc:
        logger.warning("note could not be sent as formatted text: %s", type(exc).__name__)
    if rendered.buttons:
        links = "\n".join(
            f'<a href="{html.escape(url, quote=True)}">{escape(label)}</a>'
            for label, url in rendered.buttons
        )
        body = f"{body}\n\n{links}" if body else links
    try:
        await message.reply_text(
            f"{header}\n\n{body}" if body else header,
            parse_mode="HTML",
        )
        return
    except BadRequest as exc:
        logger.warning("note could not be sent with links: %s", type(exc).__name__)
    plain = f"📌 {key}\n\n{content or ''}"
    await message.reply_text(plain[:PLAIN_FALLBACK_LIMIT])


async def save(update, context):

    if not await check_group(update):
        return

    chat = update.effective_chat.id
    user = update.effective_user.id

    if not is_writer(chat, user) and not await is_admin(update, context):
        await update.message.reply_text(WRITE_DENIED)
        return

    if len(context.args) >= 2:
        key = context.args[0]
        content = command_content(update, context.args[1:])

    elif len(context.args) == 1 and update.message.reply_to_message:
        key = context.args[0]
        reply = update.message.reply_to_message
        content = reply.text or reply.caption

        if not content:
            await update.message.reply_text(
                "📘 Usage:\n/save key value\nor reply to a message then run:\n/save key"
            )
            return

    else:
        await update.message.reply_text(
            "📘 Usage:\n/save key value\nor reply to a message then run:\n/save key"
        )
        return

    cursor = conn.cursor()

    cursor.execute(
        """
        INSERT IGNORE INTO saved_notes
        (chat_id,key_name,content,created_by)
        VALUES (%s,%s,%s,%s)
        """,
        (chat, key, content, user),
    )

    if cursor.rowcount == 0:
        await update.message.reply_text(
            f"⚠️ Note already exists: {key}\n"
            f"To change it, use (admins only):\n"
            f"/update {key} <value>"
        )
        return

    log_action(chat, user, "save", key)

    await update.message.reply_text(f"✅ Saved note: {key}")


async def update_note(update, context):

    if not await is_admin(update, context):
        await update.message.reply_text(ACCESS_DENIED)
        return

    chat = update.effective_chat.id

    if len(context.args) < 2:
        await update.message.reply_text("📘 Usage:\n/update key value")
        return

    key = context.args[0]
    content = command_content(update, context.args[1:])

    cursor = conn.cursor()

    # Existence is checked with a SELECT, not rowcount: MySQL reports 0
    # affected rows for an UPDATE that leaves the row unchanged. The check and
    # the update run with no await in between.
    cursor.execute(
        """
        SELECT 1
        FROM saved_notes
        WHERE chat_id=%s AND key_name=%s
        """,
        (chat, key),
    )

    if cursor.fetchone() is None:
        await update.message.reply_text(NOTE_NOT_FOUND)
        return

    cursor.execute(
        """
        UPDATE saved_notes
        SET content=%s,updated_at=NOW()
        WHERE chat_id=%s AND key_name=%s
        """,
        (content, chat, key),
    )

    log_action(chat, update.effective_user.id, "update", key)

    await update.message.reply_text(f"✅ Updated note: {key}")


async def delete(update, context):

    if not await is_admin(update, context):
        await update.message.reply_text(ACCESS_DENIED)
        return

    chat = update.effective_chat.id

    if not context.args:
        await update.message.reply_text("📘 Usage:\n/delete key")
        return

    key = context.args[0]

    cursor = conn.cursor()

    cursor.execute(
        """
        DELETE FROM saved_notes
        WHERE chat_id=%s AND key_name=%s
        """,
        (chat, key),
    )

    # For DELETE, rowcount is the number of rows actually removed.
    if cursor.rowcount == 0:
        await update.message.reply_text(NOTE_NOT_FOUND)
        return

    log_action(chat, update.effective_user.id, "delete", key)

    await update.message.reply_text(f"✅ Deleted note: {key}")


def fetch_note_keys(chat):
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT key_name
        FROM saved_notes
        WHERE chat_id=%s
        ORDER BY key_name
        """,
        (chat,),
    )
    keys = [row[0] for row in cursor.fetchall()]
    return sorted(keys, key=lambda key: (key.casefold(), key))


def notes_page_count(total):
    return max(1, -(-total // NOTES_PAGE_SIZE))


def build_notes_page(keys, page, user_id):
    """Return (html_text, markup_or_None, page) for a 1-based page number."""
    total = len(keys)
    pages = notes_page_count(total)
    page = min(max(page, 1), pages)
    start = (page - 1) * NOTES_PAGE_SIZE
    noun = "note" if total == 1 else "notes"
    lines = [f"📒 <b>Available Notes</b> ({total} {noun})", ""]
    for number, key in enumerate(keys[start:start + NOTES_PAGE_SIZE], start + 1):
        lines.append(f"{number}. {html.escape(key)}")
    if pages > 1:
        lines += ["", f"Page {page}/{pages}"]
    buttons = []
    if page > 1:
        buttons.append(
            InlineKeyboardButton("⬅ Previous", callback_data=f"notes_p_{user_id}_{page - 1}")
        )
    if page < pages:
        buttons.append(
            InlineKeyboardButton("Next ➡", callback_data=f"notes_p_{user_id}_{page + 1}")
        )
    markup = InlineKeyboardMarkup([buttons]) if buttons else None
    return "\n".join(lines), markup, page


async def answer_callback(query, *args, **kwargs):
    """Answer a callback query, ignoring only an expired or invalid query."""
    try:
        await query.answer(*args, **kwargs)
        return True
    except BadRequest as exc:
        if not any(marker in str(exc).lower() for marker in EXPIRED_QUERY_MARKERS):
            raise
        return False


async def notes(update, context):
    if not await check_group(update):
        return
    chat = update.effective_chat.id
    keys = fetch_note_keys(chat)
    if not keys:
        await update.message.reply_text(
            "📒 No notes saved yet.\n\nCreate one with:\n/save key value"
        )
        return
    text, markup, _page = build_notes_page(keys, 1, update.effective_user.id)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


async def notes_page_handler(update, context):
    """Previous/Next buttons of the /notes list.

    The chat comes from the message the button is attached to, never from the
    callback data. Only the user who requested the list can page through it.
    """
    query = update.callback_query
    if not query:
        return
    match = NOTES_PAGE_CALLBACK_RE.match(query.data or "")
    if not match or not query.from_user or not query.message or not query.message.chat:
        await answer_callback(query)
        return
    owner_id, page = int(match.group(1)), int(match.group(2))
    chat_id = query.message.chat.id
    user_id = query.from_user.id
    if is_restricted_mode_blocked(chat_id, user_id):
        await answer_callback(query, GROUP_NOT_ALLOWED(OWNER_CONTACT), show_alert=True)
        return
    if user_id != owner_id:
        await answer_callback(
            query, "This list was requested by another user.", show_alert=True
        )
        return
    await answer_callback(query)
    keys = fetch_note_keys(chat_id)
    if keys:
        text, markup, _page = build_notes_page(keys, page, owner_id)
        kwargs = {"parse_mode": "HTML", "reply_markup": markup}
    else:
        text, kwargs = "📒 No notes saved yet.\n\nCreate one with:\n/save key value", {}
    try:
        await query.edit_message_text(text, **kwargs)
    except BadRequest as exc:
        # Pressing the same button twice re-sends identical content.
        if "message is not modified" not in str(exc).lower():
            raise


async def lookup(update, context):
    message = update.message
    text = (message.text or "").strip() if message else ""

    if not text.startswith("#"):
        return

    if not await check_group(update):
        return

    chat = update.effective_chat.id

    parts = text[1:].split()

    if not parts:
        return

    key = parts[0]

    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT content
        FROM saved_notes
        WHERE chat_id=%s AND key_name=%s
        """,
        (chat, key),
    )

    row = cursor.fetchone()

    if row:
        await send_note(update.message, key, row[0])
        return
