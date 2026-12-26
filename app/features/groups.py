import re

from app.db import conn
from app.messages import ACCESS_DENIED
from app.permissions import is_superuser

ALLOWED_CHAT_TYPES = ("group", "supergroup")
# Supergroup and channel IDs are "-100" followed by up to 10 digits, so they
# are always <= -1000000000001. Basic group IDs are smaller in magnitude, even
# when their digits happen to start with 100.
SUPERGROUP_CHANNEL_MAX_ID = -1000000000000
CHAT_ID_RE = re.compile(r"^-?[0-9]{1,19}\Z")
MAX_BIGINT = 2**63 - 1
# Stay well below Telegram's 4096 limit (counted in UTF-16 code units).
MESSAGE_BUDGET = 3900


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


def utf16_length(text):
    return len(text.encode("utf-16-le")) // 2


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


def format_entry(number, chat_id):
    kind, legacy = classify_chat_id(chat_id)
    lines = [f"{number}. {chat_id}", f"   Type: {kind}"]
    if legacy:
        lines.append("   ⚠ Legacy entry")
    return "\n".join(lines)


async def allowedgroups(update, context):
    if not await require_superuser(update):
        return
    ensure_allowed_groups_table()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT chat_id
        FROM allowed_groups
        ORDER BY chat_id
        """
    )
    rows = cursor.fetchall()
    if not rows:
        await update.effective_message.reply_text("👥 No allowed groups found")
        return
    total = len(rows)
    header = f"👥 Allowed Groups ({total})"
    legacy_count = sum(1 for row in rows if row[0] > 0)
    footer = ""
    if legacy_count:
        footer = (
            "\n\n⚠ Legacy entries are not groups. "
            "Remove one with /removegroup <chat_id>."
        )
    # Reserve room for the footer and the "not shown" notice.
    budget = MESSAGE_BUDGET - utf16_length(footer) - 120
    entries = []
    used = utf16_length(header)
    for number, row in enumerate(rows, 1):
        entry = format_entry(number, row[0])
        used += utf16_length(entry) + 2
        if used > budget:
            break
        entries.append(entry)
    text = header + "\n\n" + "\n\n".join(entries)
    if len(entries) < total:
        text += (
            f"\n\nShowing {len(entries)} of {total} entries. "
            f"{total - len(entries)} not shown."
        )
    text += footer
    await update.effective_message.reply_text(text)
