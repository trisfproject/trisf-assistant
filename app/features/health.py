import asyncio
import logging
import os
import time

import pymysql

from app.messages import ACCESS_DENIED
from app.runtime import BOT_MODE, format_uptime, is_admin
from app.scheduler import get_scheduler_health

logger = logging.getLogger(__name__)

DB_CHECK_TIMEOUT = 3
DB_SLOW_MS = 1000
SEVERITY = {"healthy": 0, "degraded": 1, "unhealthy": 2}
ICONS = {"healthy": "✅", "degraded": "⚠", "unhealthy": "❌"}


def check_database_sync():
    """Probe the database on a dedicated short-lived connection.

    A separate connection is used because the shared bot connection must only
    be used from the event loop thread. Timeouts bound every step, and only a
    generic result is returned, never connection details.
    """
    started = time.monotonic()
    try:
        probe = pymysql.connect(
            host=os.getenv("DB_HOST"),
            user=os.getenv("DB_USER"),
            password=os.getenv("DB_PASS"),
            database=os.getenv("DB_NAME"),
            connect_timeout=DB_CHECK_TIMEOUT,
            read_timeout=DB_CHECK_TIMEOUT,
            write_timeout=DB_CHECK_TIMEOUT,
        )
        try:
            with probe.cursor() as cursor:
                cursor.execute("SELECT 1")
                cursor.fetchone()
        finally:
            probe.close()
    except Exception as exc:
        logger.warning("database health check failed: %s", type(exc).__name__)
        return None
    return int((time.monotonic() - started) * 1000)


async def check_database():
    """Returns (state, text). Runs off the event loop and never raises."""
    try:
        latency = await asyncio.wait_for(
            asyncio.to_thread(check_database_sync),
            timeout=DB_CHECK_TIMEOUT * 3,
        )
    except Exception:
        latency = None
    if latency is None:
        return "unhealthy", "error (unreachable)", None
    if latency > DB_SLOW_MS:
        return "degraded", f"connected, slow ({latency} ms)", latency
    return "healthy", f"connected ({latency} ms)", latency


def format_age(seconds):
    if seconds is None:
        return "never"
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    return f"{seconds // 3600}h ago"


def scheduler_report(context):
    task = context.application.bot_data.get("reminder_worker_task")
    state, reason, last_wall, age = get_scheduler_health(task)
    if last_wall is None:
        last = "never"
    elif age is None:
        last = f"{last_wall:%Y-%m-%d %H:%M:%S}"
    else:
        last = f"{last_wall:%Y-%m-%d %H:%M:%S} ({format_age(age)})"
    return state, reason, last


def bot_report(context):
    running = getattr(context.application, "running", True)
    if running:
        return "healthy", "online"
    return "degraded", "starting or stopping"


async def health(update, context):
    if not await is_admin(update, context):
        await update.message.reply_text(ACCESS_DENIED)
        return
    bot_state, bot_text = bot_report(context)
    db_state, db_text, _latency = await check_database()
    sched_state, sched_reason, sched_last = scheduler_report(context)
    overall = max((bot_state, db_state, sched_state), key=SEVERITY.get)
    msg = f"""🤖 trisf-assistant health check
{ICONS[overall]} overall: {overall}
🤖 bot: {bot_text}
📊 database: {db_text}
⏰ scheduler: {sched_reason} [{sched_state}]
⏱ last scheduler cycle: {sched_last}
ℹ mode: {BOT_MODE}
🕔 uptime: {format_uptime()}
"""
    await update.message.reply_text(msg)


async def status(update, context):
    if not await is_admin(update, context):
        await update.message.reply_text(ACCESS_DENIED)
        return
    if not context.args:
        await update.message.reply_text(
            "📘 Usage:\n/status bot\n/status db\n/status scheduler"
        )
        return
    target = context.args[0]
    if target == "bot":
        _state, text = bot_report(context)
        await update.message.reply_text(
            f"📊 status: {text}\n📊 uptime: {format_uptime()}"
        )
    elif target == "db":
        state, text, _latency = await check_database()
        if state == "unhealthy":
            await update.message.reply_text("❌ database: ERROR")
        else:
            await update.message.reply_text(f"📊 database {text}")
    elif target == "scheduler":
        state, reason, last = scheduler_report(context)
        await update.message.reply_text(
            f"⏰ scheduler: {state} ({reason})\n"
            f"⏱ last successful cycle: {last}"
        )
    else:
        await update.message.reply_text(
            "📘 Usage:\n/status bot\n/status db\n/status scheduler"
        )
