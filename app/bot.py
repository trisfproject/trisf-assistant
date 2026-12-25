import os
import json
import logging
import re
import sys
import urllib.parse
import contextlib
import asyncio

from dotenv import load_dotenv
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

from app.features.approvals import approve, approvelist, revoke
from app.features.admin_tools import (
    admins_command,
    demote_command,
    promote_command,
)
from app.features.afk import (
    afk_auto_clear,
    afk_check_mentions,
    afk_command,
)
from app.features.audit import audit
from app.features.backup import (
    export_handler,
    import_document_handler,
    import_handler,
)
from app.features.chatid import chatid
from app.features.coffee import coffee_command
from app.features.delete_message import delete_command
from app.features.dns_audit import dns_audit_command
from app.features.ghost import ghost_command
from app.features.groups import allowedgroups, allowgroup, removegroup
from app.features.health import health, status
from app.features.help import help_button_handler, help_command
from app.features.id import show_id
from app.features.network import (
    dns_command,
    http_command,
    ping_command,
    whois_command,
)
from app.features.notes import delete, lookup, notes, save, update_note
from app.features.oncall import oncall_handler
from app.features.password import password_command
from app.features.pin import (
    cleanup_pin_service_message,
    pin_command,
    unpin_command,
)
from app.features.purge import purge_command
from app.features.reminders import remind
from app.features.todos import todo
from app.features.user_moderation import (
    ban_command,
    kick_command,
    unban_command,
)
from app.scheduler import reminder_worker

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
LOG_FILE = "/app/logs/bot.log"
logger = logging.getLogger(__name__)


LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"

# Environment variables whose values must never appear in logs.
SECRET_ENV_NAMES = (
    "BOT_TOKEN",
    "DB_PASS",
    "MYSQL_PASSWORD",
    "MYSQL_ROOT_PASSWORD",
    "CF_API_TOKEN",
)
MIN_SECRET_LENGTH = 4  # shorter values would corrupt ordinary log text
REDACTED = "<redacted>"

# Telegram Bot API URLs: https://api.telegram.org/bot<TOKEN>/method
TELEGRAM_URL_RE = re.compile(
    r"(api\.telegram\.org/(?:file/)?bot)[^/\s'\"?#]+", re.IGNORECASE
)
# Bot token shape: <bot id>:<35 character secret>
TELEGRAM_TOKEN_RE = re.compile(r"\d{6,}:[A-Za-z0-9_-]{25,}")
KEY_VALUE_RE = re.compile(
    r"(?i)\b(password|passwd|secret|api[_-]?key|token)(\s*[=:]\s*)(['\"]?)"
    r"[^\s,;&'\"]+"
)
BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+")


def collect_secret_values(environ):
    """Map every literal form a configured secret could take in a log line."""
    values = {}
    for name in SECRET_ENV_NAMES:
        value = environ.get(name) or ""
        if len(value) < MIN_SECRET_LENGTH:
            continue
        for form in {
            value,
            urllib.parse.quote(value, safe=""),
            urllib.parse.quote_plus(value),
            repr(value)[1:-1],
            json.dumps(value)[1:-1],
        }:
            values[form] = name
    return values


def build_redactor(environ):
    values = collect_secret_values(environ)
    literal_re = None
    if values:
        ordered = sorted(values, key=len, reverse=True)
        literal_re = re.compile("|".join(re.escape(v) for v in ordered))

    def redact(text):
        if literal_re is not None:
            text = literal_re.sub(
                lambda m: f"<redacted:{values[m.group(0)]}>", text
            )
        text = TELEGRAM_URL_RE.sub(lambda m: m.group(1) + REDACTED, text)
        text = TELEGRAM_TOKEN_RE.sub(REDACTED, text)
        text = BEARER_RE.sub(lambda m: m.group(1) + REDACTED, text)
        return KEY_VALUE_RE.sub(
            lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{REDACTED}", text
        )

    return redact


class RedactingFormatter(logging.Formatter):
    """Redacts the complete rendered record: message, arguments, traceback."""

    def __init__(self, fmt, redact):
        super().__init__(fmt)
        self._redact = redact

    def format(self, record):
        return self._redact(super().format(record))


def configure_logging():
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)

    handlers = [
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ]
    formatter = RedactingFormatter(LOG_FORMAT, build_redactor(os.environ))
    for handler in handlers:
        handler.setFormatter(formatter)

    logging.basicConfig(
        level=logging.INFO,
        handlers=handlers,
        force=True,
    )
    # httpx logs every request URL at INFO, and Telegram URLs contain the
    # bot token. Keep these libraries quiet; redaction is the second layer.
    for name in ("httpx", "httpcore", "hpack"):
        logging.getLogger(name).setLevel(logging.WARNING)


# =========================================================
# MAIN
# =========================================================

def main():
    configure_logging()

    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("save", save))
    app.add_handler(CommandHandler("update", update_note))
    app.add_handler(CommandHandler("delete", delete))
    app.add_handler(CommandHandler("notes", notes))

    app.add_handler(CommandHandler("approve", approve))
    app.add_handler(CommandHandler("revoke", revoke))
    app.add_handler(CommandHandler("approvelist", approvelist))
    app.add_handler(CommandHandler("promote", promote_command))
    app.add_handler(CommandHandler("demote", demote_command))
    app.add_handler(CommandHandler("admins", admins_command))
    app.add_handler(CommandHandler("del", delete_command))
    app.add_handler(CommandHandler("purge", purge_command))
    app.add_handler(CommandHandler("kick", kick_command))
    app.add_handler(CommandHandler("ban", ban_command))
    app.add_handler(CommandHandler("unban", unban_command))

    app.add_handler(CommandHandler("allowgroup", allowgroup))
    app.add_handler(CommandHandler("removegroup", removegroup))
    app.add_handler(CommandHandler("allowedgroups", allowedgroups))
    app.add_handler(CommandHandler("allowlist", allowedgroups))
    app.add_handler(CommandHandler("groups", allowedgroups))

    app.add_handler(CommandHandler("todo", todo))
    app.add_handler(CommandHandler("remind", remind))
    app.add_handler(CommandHandler("audit", audit))
    app.add_handler(CommandHandler("afk", afk_command))
    app.add_handler(CommandHandler("oncall", oncall_handler), group=-1)
    app.add_handler(CommandHandler("export", export_handler))
    app.add_handler(CommandHandler("import", import_handler))

    app.add_handler(CommandHandler("health", health))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("id", show_id))
    app.add_handler(CommandHandler("chatid", chatid))
    app.add_handler(CommandHandler("ping", ping_command))
    app.add_handler(CommandHandler("dns", dns_command))
    app.add_handler(CommandHandler("dns_audit", dns_audit_command))
    app.add_handler(CommandHandler("http", http_command))
    app.add_handler(CommandHandler("whois", whois_command))
    app.add_handler(CommandHandler("pw", password_command))
    app.add_handler(CommandHandler("coffee", coffee_command))
    app.add_handler(CommandHandler("ghost", ghost_command))
    app.add_handler(CommandHandler("pin", pin_command))
    app.add_handler(CommandHandler("unpin", unpin_command))
    app.add_handler(
        MessageHandler(filters.StatusUpdate.PINNED_MESSAGE, cleanup_pin_service_message),
        group=-1,
    )
    app.add_handler(CallbackQueryHandler(help_button_handler, pattern="^help_"))

    app.add_handler(
        MessageHandler(
            filters.Document.FileExtension("json"),
            import_document_handler,
        )
    )
    app.add_handler(MessageHandler(filters.TEXT, lookup))
    app.add_handler(MessageHandler(filters.ALL, afk_check_mentions), group=1)
    app.add_handler(MessageHandler(filters.ALL, afk_auto_clear), group=2)

    async def post_init(app):
        app.bot_data["reminder_worker_task"] = asyncio.create_task(
            reminder_worker(app)
        )

    async def stop_background_tasks(app):
        task = app.bot_data.pop("reminder_worker_task", None)
        if not task:
            return

        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    app.post_init = post_init
    app.post_stop = stop_background_tasks
    app.post_shutdown = stop_background_tasks

    logger.info("trisf-assistant bot running")

    app.run_polling()
