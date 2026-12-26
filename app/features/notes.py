import html
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest

from app.db import conn
from app.features.note_markdown import button_rows, escape, render_note
from app.messages import ACCESS_DENIED, NOTE_NOT_FOUND, WRITE_DENIED
from app.permissions import is_writer
from app.runtime import check_group, is_admin, log_action

logger = logging.getLogger(__name__)

PLAIN_FALLBACK_LIMIT = 4000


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
            "⚠️ Note already exists"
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

    log_action(chat, update.effective_user.id, "delete", key)

    if cursor.rowcount == 0:
        await update.message.reply_text(NOTE_NOT_FOUND)
        return

    await update.message.reply_text(f"✅ Deleted note: {key}")


async def notes(update, context):

    if not await check_group(update):
        return

    chat = update.effective_chat.id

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

    rows = cursor.fetchall()

    if not rows:
        await update.message.reply_text("📝 No notes found")
        return

    msg = "📝 Available notes:\n\n"

    for r in rows:
        msg += r[0] + "\n"

    await update.message.reply_text(msg)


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
