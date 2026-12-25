import datetime
import io
import json
import os

from app.db import conn
from app.messages import ACCESS_DENIED
from app.permissions import is_superuser
from app.runtime import check_group


IMPORT_WAITING = set()
BACKUP_FORMAT = "trisf-assistant-backup"
SUPPORTED_VERSION = 1
MAX_RECORDS_PER_TABLE = 10000
MAX_RECORDS_TOTAL = 30000
INT32 = 2**31
INT64 = 2**63
DEFAULT_MAX_BACKUP_BYTES = 10 * 1024 * 1024


def max_backup_bytes():
    try:
        value = int(os.getenv("BACKUP_MAX_BYTES", DEFAULT_MAX_BACKUP_BYTES))
    except ValueError:
        return DEFAULT_MAX_BACKUP_BYTES
    return value if value > 0 else DEFAULT_MAX_BACKUP_BYTES


class BackupError(Exception):
    """Validation failure. The message is safe to show to users."""


INVALID_FORMAT = "Invalid backup format"
TOO_LARGE = "Backup file is too large"
BAD_VERSION = "Unsupported backup version"
WRONG_GROUP = "Backup does not belong to this group"

# column -> (kind, required, max length). Unlisted columns are rejected.
COLUMN_RULES = {
    "notes": {
        "chat_id": ("int64", False, None),
        "key_name": ("str", True, 64),
        "content": ("str", True, None),
        "created_by": ("int64", False, None),
        "created_at": ("datetime", False, None),
        "updated_at": ("datetime", False, None),
    },
    "todos": {
        "id": ("int32", False, None),
        "chat_id": ("int64", False, None),
        "task": ("str", True, None),
        "created_by": ("int64", False, None),
        "completed": ("bool", False, None),
        "created_at": ("datetime", False, None),
    },
    "reminders": {
        "id": ("int32", False, None),
        "chat_id": ("int64", False, None),
        "user_id": ("int64", True, None),
        "message": ("str", True, None),
        "remind_at": ("datetime", True, None),
        "sent": ("bool", False, None),
    },
    "approvals": {
        "chat_id": ("int64", False, None),
        "user_id": ("int64", True, None),
        "username": ("str", False, 64),
        "full_name": ("str", False, 128),
        "approved_at": ("datetime", False, None),
    },
    "allowed_groups": {
        "chat_id": ("int64", False, None),
        "added_at": ("datetime", False, None),
    },
    "oncall_status": {
        "chat_id": ("int64", False, None),
        "user_id": ("int64", False, None),
        "username": ("str", False, None),
        "updated_at": ("datetime", False, None),
    },
}
UNIQUE_KEYS = {
    "notes": ("key_name",),
    "approvals": ("user_id",),
}
ONE_ROW_TABLES = ("allowed_groups", "oncall_status")
EXPORT_TABLE_KEYS = (
    "notes",
    "todos",
    "reminders",
    "approvals",
    "oncall_status",
)

BACKUP_TABLES = {
    "notes": {
        "table": "saved_notes",
        "columns": [
            "chat_id",
            "key_name",
            "content",
            "created_by",
            "created_at",
            "updated_at",
        ],
    },
    "todos": {
        "table": "todos",
        "columns": [
            "id",
            "chat_id",
            "task",
            "created_by",
            "completed",
            "created_at",
        ],
    },
    "reminders": {
        "table": "reminders",
        "columns": [
            "id",
            "chat_id",
            "user_id",
            "message",
            "remind_at",
            "sent",
        ],
    },
    "approvals": {
        "table": "approved_users",
        "columns": [
            "chat_id",
            "user_id",
            "username",
            "full_name",
            "approved_at",
        ],
    },
    "allowed_groups": {
        "table": "allowed_groups",
        "columns": [
            "chat_id",
            "added_at",
        ],
    },
    "oncall_status": {
        "table": "oncall_status",
        "columns": [
            "chat_id",
            "user_id",
            "username",
            "updated_at",
        ],
    },
}

PROGRESS_LABELS = [
    ("notes", "notes"),
    ("todos", "todos"),
    ("reminders", "reminders"),
    ("approvals", "approvals"),
    ("allowed_groups", "allowed_groups"),
    ("oncall_status", "oncall"),
]


def serialize_value(value):
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat(sep=" ")
    if isinstance(value, bytes):
        return value.decode()
    return value


def normalize_value(value):
    if value == "":
        return None
    return value


def select_rows(key, chat, all_groups=False):
    config = BACKUP_TABLES[key]
    table = config["table"]
    columns = config["columns"]
    cursor = conn.cursor()

    if all_groups:
        cursor.execute(
            f"SELECT {','.join(columns)} FROM {table} ORDER BY chat_id"
        )
    else:
        cursor.execute(
            f"SELECT {','.join(columns)} FROM {table} WHERE chat_id=%s",
            (chat,),
        )

    rows = []
    for row in cursor.fetchall():
        rows.append({
            column: serialize_value(value)
            for column, value in zip(columns, row)
        })

    return rows


def build_backup(chat, all_groups=False):
    data = {
        "format": "trisf-assistant-backup",
        "version": 1,
        "scope": "all" if all_groups else "chat",
        "chat_id": None if all_groups else chat,
        "exported_at": datetime.datetime.now().isoformat(sep=" "),
        "tables": {},
    }

    for key in EXPORT_TABLE_KEYS:
        data["tables"][key] = select_rows(key, chat, all_groups=all_groups)

    return data


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def check_value(kind, required, max_len, value):
    """Return the validated value or raise BackupError."""
    if value is None or value == "":
        if required:
            raise BackupError(INVALID_FORMAT)
        return None
    if kind == "int64":
        ok = is_int(value) and -INT64 <= value < INT64
    elif kind == "int32":
        ok = is_int(value) and -INT32 <= value < INT32
    elif kind == "bool":
        ok = isinstance(value, bool) or (is_int(value) and value in (0, 1))
    elif kind == "str":
        ok = isinstance(value, str) and (max_len is None or len(value) <= max_len)
    elif kind == "datetime":
        ok = isinstance(value, str) and len(value) <= 32
        if ok:
            try:
                datetime.datetime.fromisoformat(value)
            except ValueError:
                ok = False
    else:
        ok = False
    if not ok:
        raise BackupError(INVALID_FORMAT)
    return value


def validate_backup(data, chat):
    """Validate a parsed backup for restoring into `chat`.

    Returns {table_key: [rows]} containing only rows owned by `chat`.
    Raises BackupError. Never touches the database.
    """
    if not isinstance(data, dict) or data.get("format") != BACKUP_FORMAT:
        raise BackupError(INVALID_FORMAT)
    version = data.get("version")
    if not is_int(version):
        raise BackupError(INVALID_FORMAT)
    if version != SUPPORTED_VERSION:
        raise BackupError(BAD_VERSION)
    tables = data.get("tables")
    if not isinstance(tables, dict):
        raise BackupError(INVALID_FORMAT)
    if any(key not in COLUMN_RULES for key in tables):
        raise BackupError(INVALID_FORMAT)
    for key in EXPORT_TABLE_KEYS:
        if not isinstance(tables.get(key), list):
            raise BackupError(INVALID_FORMAT)
    if "allowed_groups" in tables and not isinstance(tables["allowed_groups"], list):
        raise BackupError(INVALID_FORMAT)
    total = sum(len(rows) for rows in tables.values())
    if total > MAX_RECORDS_TOTAL or any(
        len(rows) > MAX_RECORDS_PER_TABLE for rows in tables.values()
    ):
        raise BackupError(INVALID_FORMAT)

    scope = data.get("scope")
    if scope == "chat":
        if not is_int(data.get("chat_id")) or data["chat_id"] != chat:
            raise BackupError(WRONG_GROUP)
    elif scope != "all":
        raise BackupError(INVALID_FORMAT)

    result = {}
    kept = 0
    for key, rows in tables.items():
        rules = COLUMN_RULES[key]
        clean_rows = []
        seen = set()
        for row in rows:
            if not isinstance(row, dict) or any(col not in rules for col in row):
                raise BackupError(INVALID_FORMAT)
            clean = {
                col: check_value(*rules[col], row.get(col))
                for col in rules
            }
            row_chat = clean["chat_id"]
            if scope == "chat":
                if row_chat is not None and row_chat != chat:
                    raise BackupError(WRONG_GROUP)
            else:
                if row_chat is None:
                    raise BackupError(INVALID_FORMAT)
                if row_chat != chat:
                    continue
            unique = UNIQUE_KEYS.get(key)
            if unique:
                marker = tuple(clean[col] for col in unique)
                if marker in seen:
                    raise BackupError(INVALID_FORMAT)
                seen.add(marker)
            clean_rows.append(clean)
        if key in ONE_ROW_TABLES and len(clean_rows) > 1:
            raise BackupError(INVALID_FORMAT)
        kept += len(clean_rows)
        result[key] = clean_rows
    if scope == "all" and kept == 0:
        raise BackupError(WRONG_GROUP)
    return result


def parse_backup(payload, chat):
    if len(payload) > max_backup_bytes():
        raise BackupError(TOO_LARGE)
    try:
        data = json.loads(bytes(payload).decode("utf-8"))
    except (ValueError, RecursionError):
        raise BackupError(INVALID_FORMAT)
    return validate_backup(data, chat)


def delete_existing_rows(key, chat):
    table = BACKUP_TABLES[key]["table"]
    cursor = conn.cursor()

    cursor.execute(
        f"DELETE FROM {table} WHERE chat_id=%s",
        (chat,),
    )


def insert_rows(key, rows, chat):
    config = BACKUP_TABLES[key]
    table = config["table"]
    columns = [
        column for column in config["columns"]
        if not (key in ("todos", "reminders") and column == "id")
    ]
    placeholders = ",".join(["%s"] * len(columns))
    cursor = conn.cursor()

    for row in rows:
        values = []
        for column in columns:
            value = normalize_value(row.get(column))
            if column == "chat_id":
                value = chat
            values.append(value)

        cursor.execute(
            f"INSERT INTO {table} ({','.join(columns)}) VALUES ({placeholders})",
            values,
        )


async def export_handler(update, context):
    if not is_superuser(update.effective_user.id):
        await update.message.reply_text(ACCESS_DENIED)
        return
    if not await check_group(update):
        return
    all_groups = bool(context.args and context.args[0].lower() == "all")
    await update.message.reply_text("📦 Export started")
    chat = update.effective_chat.id
    data = build_backup(chat, all_groups=all_groups)
    filename = f"trisf-assistant-backup-{datetime.date.today().isoformat()}.json"
    backup_file = io.BytesIO(
        json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    )
    await update.message.reply_document(
        document=backup_file,
        filename=filename,
    )
    await update.message.reply_text("✅ Export completed")


async def import_handler(update, context):
    if not is_superuser(update.effective_user.id):
        await update.message.reply_text(ACCESS_DENIED)
        return
    if not await check_group(update):
        return
    IMPORT_WAITING.add((update.effective_chat.id, update.effective_user.id))
    await update.message.reply_text("📦 Send a backup JSON file to restore")


async def import_document_handler(update, context):
    if not update.message or not update.message.document:
        return
    chat = update.effective_chat.id
    user = update.effective_user.id
    wait_key = (chat, user)
    if wait_key not in IMPORT_WAITING:
        return
    # A waiting entry is consumed by the first document, valid or not.
    IMPORT_WAITING.discard(wait_key)
    if not is_superuser(user):
        await update.message.reply_text(ACCESS_DENIED)
        return
    if not await check_group(update):
        return
    document = update.message.document
    if not document.file_name or not document.file_name.lower().endswith(".json"):
        await update.message.reply_text(f"❌ {INVALID_FORMAT}")
        return
    if document.file_size is not None and document.file_size > max_backup_bytes():
        await update.message.reply_text(f"❌ {TOO_LARGE}")
        return
    try:
        telegram_file = await document.get_file()
        payload = await telegram_file.download_as_bytearray()
    except Exception:
        await update.message.reply_text(f"❌ {INVALID_FORMAT}")
        return
    try:
        tables = parse_backup(payload, chat)
    except BackupError as exc:
        await update.message.reply_text(f"❌ {exc}")
        return
    except Exception:
        await update.message.reply_text(f"❌ {INVALID_FORMAT}")
        return
    await update.message.reply_text("📦 Import started")
    cursor = conn.cursor()
    try:
        cursor.execute("START TRANSACTION")
        for key, _label in PROGRESS_LABELS:
            if key not in tables:
                continue
            delete_existing_rows(key, chat)
            insert_rows(key, tables[key], chat)
        cursor.execute("COMMIT")
    except Exception:
        try:
            conn.cursor().execute("ROLLBACK")
        except Exception:
            pass
        await update.message.reply_text("❌ Import failed. No changes were made.")
        return
    progress = "\n".join(
        f"📦 {label} completed"
        for key, label in PROGRESS_LABELS
        if key in tables
    )
    await update.message.reply_text(progress)
    await update.message.reply_text("✅ Import completed")
