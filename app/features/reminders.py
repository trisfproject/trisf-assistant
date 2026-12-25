import datetime
import json
import logging
import re

from app.db import conn
from app.messages import WRITE_DENIED
from app.permissions import is_writer
from app.runtime import check_group

logger = logging.getLogger(__name__)


USAGE = "📘 Usage:\n/remind 10m message"
MAX_DELAY = datetime.timedelta(days=365)
MAX_PENDING_PER_USER = 50
MINUTES_PER_UNIT = {"m": 1, "h": 60, "d": 24 * 60}
MAX_DELAY_MINUTES = int(MAX_DELAY.total_seconds() // 60)
# ASCII digits only: \d would also accept other Unicode digit characters.
# \Z, not $: "$" would also accept a trailing newline.
DELAY_RE = re.compile(r"^([0-9]+)([mhd])\Z")
NEGATIVE_DELAY_RE = re.compile(r"^-[0-9]+[mhd]\Z")


class DelayError(Exception):
    """Invalid reminder duration. The message is safe to show to users."""



def format_delay(value):
    match = DELAY_RE.match(value)
    if not match:
        return value

    amount = int(match.group(1))
    unit = match.group(2)
    labels = {
        "m": ("minute", "minutes"),
        "h": ("hour", "hours"),
        "d": ("day", "days"),
    }
    singular, plural = labels[unit]
    label = singular if amount == 1 else plural

    return f"{amount} {label}"


def parse_delay(value):
    """Return a timedelta between 1 minute and MAX_DELAY, or raise DelayError.

    The range is checked on plain integers before any timedelta is built, so
    no input can overflow datetime arithmetic.
    """
    if NEGATIVE_DELAY_RE.match(value):
        raise DelayError("⚠ Duration must be greater than zero.")
    match = DELAY_RE.match(value)
    if not match:
        raise DelayError(f"⚠ Invalid duration. Use a number plus m, h or d, up to 365d.\n\n{USAGE}")
    digits = match.group(1).lstrip("0")
    if not digits:
        raise DelayError("⚠ Duration must be greater than zero.")
    # More digits than the limit can have: reject without converting.
    if len(digits) > len(str(MAX_DELAY_MINUTES)):
        raise DelayError("⚠ Maximum reminder duration is 365 days.")
    minutes = int(digits) * MINUTES_PER_UNIT[match.group(2)]
    if minutes > MAX_DELAY_MINUTES:
        raise DelayError("⚠ Maximum reminder duration is 365 days.")
    return datetime.timedelta(minutes=minutes)


async def remind(update, context):
    if not await check_group(update):
        return

    chat = update.effective_chat.id
    user = update.effective_user.id

    if len(context.args) < 2:
        await update.message.reply_text("📘 Usage:\n/remind 10m message")
        return

    try:
        delay = parse_delay(context.args[0])
    except DelayError as exc:
        await update.message.reply_text(str(exc))
        return

    if not is_writer(chat, user):
        await update.message.reply_text(WRITE_DENIED)
        return

    requester = update.effective_user
    reminder_text = " ".join(context.args[1:])
    message = json.dumps(
        {
            "text": reminder_text,
            "requester": {
                "id": requester.id,
                "full_name": requester.full_name,
            },
            "thread_id": update.message.message_thread_id,
        }
    )
    remind_at = datetime.datetime.now() + delay

    # One statement checks the per-user limit and inserts, so concurrent
    # requests cannot both pass the check. Failed reminders do not count.
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO reminders (chat_id,user_id,message,remind_at)
            SELECT %s,%s,%s,%s FROM DUAL
            WHERE (
                SELECT COUNT(*) FROM reminders
                WHERE user_id=%s AND sent=FALSE
                AND status IN ('pending','processing')
            ) < %s
            """,
            (chat, user, message, remind_at, user, MAX_PENDING_PER_USER),
        )
        created = cursor.rowcount == 1
    except Exception as exc:
        logger.error("could not save reminder: %s", type(exc).__name__)
        await update.message.reply_text(
            "⚠ Could not save the reminder. Please try again later."
        )
        return
    if not created:
        await update.message.reply_text(
            f"⚠ You already have {MAX_PENDING_PER_USER} pending reminders. "
            "Wait for some to be delivered."
        )
        return

    await update.message.reply_text(
        f"⏰ Reminder scheduled for {requester.mention_html()} in {format_delay(context.args[0])}",
        parse_mode="HTML",
    )
