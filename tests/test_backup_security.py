import asyncio
import datetime
import io
import json
import sys
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

for name in ("dotenv", "app.db"):
    if name not in sys.modules:
        try:
            __import__(name)
        except Exception:
            sys.modules[name] = types.ModuleType(name)
sys.modules["dotenv"].load_dotenv = getattr(sys.modules["dotenv"], "load_dotenv", lambda *a, **k: None)
if not hasattr(sys.modules["app.db"], "conn"):
    sys.modules["app.db"].conn = MagicMock()

from app import permissions, runtime  # noqa: E402
from app.features import backup  # noqa: E402

SUPER, OTHER_USER = 1, 2
CHAT, FOREIGN = -100, -200


def good_backup(chat=CHAT):
    """Shape produced by build_backup() / earlier releases."""
    return {
        "format": "trisf-assistant-backup",
        "version": 1,
        "scope": "chat",
        "chat_id": chat,
        "exported_at": "2026-01-01 10:00:00",
        "tables": {
            "notes": [{"chat_id": chat, "key_name": "k", "content": "hello",
                       "created_by": 5, "created_at": "2026-01-01 10:00:00",
                       "updated_at": None}],
            "todos": [{"id": 1, "chat_id": chat, "task": "t", "created_by": 5,
                       "completed": 0, "created_at": "2026-01-01 10:00:00"}],
            "reminders": [{"id": 3, "chat_id": chat, "user_id": 5, "message": "{}",
                           "remind_at": "2026-01-02 10:00:00", "sent": 0}],
            "approvals": [{"chat_id": chat, "user_id": 7, "username": "bob",
                           "full_name": "Bob", "approved_at": "2026-01-01 10:00:00"}],
            "oncall_status": [{"chat_id": chat, "user_id": 7, "username": "bob",
                               "updated_at": "2026-01-01 10:00:00"}],
        },
    }


def all_scope_backup():
    data = good_backup(CHAT)
    data["scope"] = "all"
    data["chat_id"] = None
    other = good_backup(FOREIGN)["tables"]
    for key, rows in other.items():
        data["tables"][key] = data["tables"][key] + rows
    return data


class Validation(unittest.TestCase):
    def check(self, data, chat=CHAT):
        return backup.validate_backup(data, chat)

    def rejected(self, data, message=backup.INVALID_FORMAT, chat=CHAT):
        with self.assertRaises(backup.BackupError) as ctx:
            self.check(data, chat)
        self.assertEqual(str(ctx.exception), message)

    def test_valid_backup(self):
        result = self.check(good_backup())
        self.assertEqual(set(result), set(good_backup()["tables"]))
        self.assertEqual(result["notes"][0]["key_name"], "k")

    def test_real_export_round_trips(self):
        cur = MagicMock()
        rows = {
            "saved_notes": [(CHAT, "k", "v", 5, datetime.datetime(2026, 1, 1, 10), None)],
            "todos": [(1, CHAT, "t", 5, 0, datetime.datetime(2026, 1, 1))],
            "reminders": [(2, CHAT, 5, "{}", datetime.datetime(2026, 1, 2), 0)],
            "approved_users": [(CHAT, 7, None, None, datetime.datetime(2026, 1, 1))],
            "oncall_status": [],
        }
        state = {}
        cur.execute.side_effect = lambda sql, p=(): state.update(
            table=next(t for t in rows if f"FROM {t}" in sql))
        cur.fetchall.side_effect = lambda: rows[state["table"]]
        with patch.object(backup, "conn", MagicMock(cursor=lambda: cur)):
            data = backup.build_backup(CHAT)
        data = json.loads(json.dumps(data))
        self.assertEqual(len(self.check(data)["notes"]), 1)

    def test_with_allowed_groups_table(self):
        data = good_backup()
        data["tables"]["allowed_groups"] = [{"chat_id": CHAT, "added_at": "2026-01-01 10:00:00"}]
        self.assertEqual(len(self.check(data)["allowed_groups"]), 1)

    def test_not_a_backup(self):
        for data in ([], "x", None, {"format": "other"}, {}):
            self.rejected(data)

    def test_versions(self):
        for version in (2, 0):
            data = good_backup(); data["version"] = version
            self.rejected(data, backup.BAD_VERSION)
        for version in (None, "1", 1.0, True):
            data = good_backup(); data["version"] = version
            self.rejected(data)
        data = good_backup(); del data["version"]
        self.rejected(data)

    def test_unexpected_tables(self):
        for name in ("users", "audit_log", "saved_notes; DROP TABLE x", "afk_status"):
            data = good_backup(); data["tables"][name] = []
            self.rejected(data)

    def test_missing_or_non_list_tables(self):
        data = good_backup(); del data["tables"]["notes"]
        self.rejected(data)
        data = good_backup(); data["tables"]["notes"] = {}
        self.rejected(data)
        data = good_backup(); data["tables"] = []
        self.rejected(data)

    def test_unexpected_fields_and_bad_rows(self):
        data = good_backup(); data["tables"]["notes"][0]["evil"] = 1
        self.rejected(data)
        data = good_backup(); data["tables"]["notes"] = ["x"]
        self.rejected(data)
        data = good_backup(); data["tables"]["notes"] = [None]
        self.rejected(data)

    def test_invalid_field_types(self):
        cases = [
            ("notes", "key_name", 5), ("notes", "key_name", "x" * 65), ("notes", "key_name", ""),
            ("notes", "content", None), ("notes", "content", ["a"]), ("notes", "created_by", "5"),
            ("notes", "created_by", True), ("notes", "created_by", 1.5),
            ("notes", "created_by", 2**63), ("notes", "created_at", "not a date"),
            ("notes", "created_at", 12345), ("todos", "completed", 2), ("todos", "completed", "yes"),
            ("todos", "task", None), ("todos", "id", 2**31), ("reminders", "user_id", "x"),
            ("reminders", "remind_at", None), ("reminders", "message", {}),
            ("approvals", "user_id", None), ("approvals", "username", "u" * 65),
            ("approvals", "full_name", "n" * 129), ("oncall_status", "user_id", "abc"),
        ]
        for table, col, value in cases:
            data = good_backup(); data["tables"][table][0][col] = value
            self.rejected(data)

    def test_record_count_limits(self):
        data = good_backup()
        data["tables"]["notes"] = [
            {"key_name": f"k{i}", "content": "x"} for i in range(backup.MAX_RECORDS_PER_TABLE + 1)
        ]
        self.rejected(data)
        data = good_backup()
        for key in ("notes", "todos", "reminders", "approvals"):
            data["tables"][key] = [
                {"key_name": f"k{i}", "content": "x"} if key == "notes" else
                {"task": "t"} if key == "todos" else
                {"user_id": i, "message": "m", "remind_at": "2026-01-01 00:00:00"} if key == "reminders" else
                {"user_id": i}
                for i in range(backup.MAX_RECORDS_PER_TABLE)
            ]
        self.rejected(data)

    def test_duplicates_rejected(self):
        data = good_backup(); data["tables"]["notes"] *= 2
        self.rejected(data)
        data = good_backup(); data["tables"]["oncall_status"] *= 2
        self.rejected(data)

    def test_cross_group_chat_scope(self):
        self.rejected(good_backup(FOREIGN), backup.WRONG_GROUP)
        data = good_backup(); data["chat_id"] = None
        self.rejected(data, backup.WRONG_GROUP)
        data = good_backup(); data["chat_id"] = str(CHAT)
        self.rejected(data, backup.WRONG_GROUP)
        # header says this chat, but a row belongs to another group
        data = good_backup(); data["tables"]["notes"][0]["chat_id"] = FOREIGN
        self.rejected(data, backup.WRONG_GROUP)

    def test_all_scope_only_restores_own_rows(self):
        result = self.check(all_scope_backup())
        for rows in result.values():
            self.assertTrue(all(r["chat_id"] == CHAT for r in rows))
        self.assertEqual(len(result["notes"]), 1)

    def test_all_scope_without_this_chat_rejected(self):
        data = all_scope_backup()
        with self.assertRaises(backup.BackupError) as ctx:
            self.check(data, chat=-999)
        self.assertEqual(str(ctx.exception), backup.WRONG_GROUP)

    def test_bad_scope(self):
        for scope in (None, "group", 1):
            data = good_backup(); data["scope"] = scope
            self.rejected(data)

    def test_size_and_json_parsing(self):
        with self.assertRaises(backup.BackupError) as ctx:
            backup.parse_backup(bytearray(backup.DEFAULT_MAX_BACKUP_BYTES + 1), CHAT)
        self.assertEqual(str(ctx.exception), backup.TOO_LARGE)
        for payload in (b"{not json", b"\xff\xfe", b"", b"[" * 100000):
            with self.assertRaises(backup.BackupError):
                backup.parse_backup(bytearray(payload), CHAT)

    def test_max_size_env(self):
        with patch.dict("os.environ", {"BACKUP_MAX_BYTES": "100"}):
            self.assertEqual(backup.max_backup_bytes(), 100)
        with patch.dict("os.environ", {"BACKUP_MAX_BYTES": "junk"}):
            self.assertEqual(backup.max_backup_bytes(), backup.DEFAULT_MAX_BACKUP_BYTES)
        with patch.dict("os.environ", {"BACKUP_MAX_BYTES": "-5"}):
            self.assertEqual(backup.max_backup_bytes(), backup.DEFAULT_MAX_BACKUP_BYTES)


class FakeConn:
    def __init__(self, fail_on=None):
        self.statements = []
        self.fail_on = fail_on
        self.cur = MagicMock()
        self.cur.execute.side_effect = self._execute

    def cursor(self):
        return self.cur

    def _execute(self, sql, params=()):
        sql = " ".join(sql.split())
        self.statements.append((sql, tuple(params) if params else ()))
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("secret db detail 10.0.0.5")

    def writes(self):
        return [s for s, _ in self.statements]


def make_update(payload, user=SUPER, chat=CHAT, file_name="b.json", file_size=None):
    update = MagicMock()
    update.effective_chat.id = chat
    update.effective_user.id = user
    update.message.reply_text = AsyncMock()
    doc = update.message.document
    doc.file_name = file_name
    doc.file_size = len(payload) if file_size is None else file_size
    tfile = MagicMock()
    tfile.download_as_bytearray = AsyncMock(return_value=bytearray(payload))
    doc.get_file = AsyncMock(return_value=tfile)
    return update


def texts(update):
    return [c.args[0] for c in update.message.reply_text.call_args_list]


class ImportHandler(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.conn = FakeConn()
        for p in (
            patch.object(backup, "conn", self.conn),
            patch.object(permissions, "SUPERUSER_IDS", [SUPER]),
            patch.object(runtime, "BOT_MODE", "restricted"),
        ):
            p.start()
            self.addCleanup(p.stop)
        backup.IMPORT_WAITING.clear()

    async def run_import(self, payload, **kw):
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload).encode()
        update = make_update(payload, **kw)
        backup.IMPORT_WAITING.add((kw.get("chat", CHAT), kw.get("user", SUPER)))
        await backup.import_document_handler(update, MagicMock())
        return update

    async def test_valid_restore(self):
        update = await self.run_import(good_backup())
        out = texts(update)
        self.assertEqual(out[0], "📦 Import started")
        self.assertIn("📦 notes completed", out[1])
        self.assertEqual(out[-1], "✅ Import completed")
        writes = self.conn.writes()
        self.assertEqual(writes[0], "START TRANSACTION")
        self.assertEqual(writes[-1], "COMMIT")
        deletes = [(s, p) for s, p in self.conn.statements if s.startswith("DELETE")]
        self.assertTrue(deletes and all(p == (CHAT,) for _, p in deletes))
        inserts = [p for s, p in self.conn.statements if s.startswith("INSERT")]
        self.assertTrue(all(p[0] == CHAT or CHAT in p for p in inserts))
        self.assertNotIn(backup.WRONG_GROUP, " ".join(out))

    async def assert_no_db_changes(self, update, message):
        self.assertEqual(self.conn.statements, [])
        self.assertEqual(texts(update), [message])

    async def test_invalid_inputs_never_touch_db(self):
        cases = [
            (b"{broken", "❌ Invalid backup format"),
            (b"\xff", "❌ Invalid backup format"),
        ]
        bad_version = good_backup(); bad_version["version"] = 9
        cases.append((bad_version, "❌ Unsupported backup version"))
        bad_table = good_backup(); bad_table["tables"]["users"] = []
        cases.append((bad_table, "❌ Invalid backup format"))
        bad_type = good_backup(); bad_type["tables"]["notes"][0]["created_by"] = "x"
        cases.append((bad_type, "❌ Invalid backup format"))
        cases.append((good_backup(FOREIGN), "❌ Backup does not belong to this group"))
        for payload, message in cases:
            self.conn.statements.clear()
            update = await self.run_import(payload)
            await self.assert_no_db_changes(update, message)

    async def test_oversized_declared_and_actual(self):
        big = backup.DEFAULT_MAX_BACKUP_BYTES + 1
        update = make_update(b"{}", file_size=big)
        backup.IMPORT_WAITING.add((CHAT, SUPER))
        await backup.import_document_handler(update, MagicMock())
        update.message.document.get_file.assert_not_called()
        await self.assert_no_db_changes(update, "❌ Backup file is too large")
        # declared size lies, real payload is too large
        payload = b" " * big
        update = await self.run_import(payload, file_size=10)
        await self.assert_no_db_changes(update, "❌ Backup file is too large")

    async def test_excessive_record_count(self):
        data = good_backup()
        data["tables"]["todos"] = [{"task": "t"}] * (backup.MAX_RECORDS_PER_TABLE + 1)
        update = await self.run_import(data)
        await self.assert_no_db_changes(update, "❌ Invalid backup format")

    async def test_cross_group_restore_blocked(self):
        update = await self.run_import(good_backup(FOREIGN))
        await self.assert_no_db_changes(update, "❌ Backup does not belong to this group")
        # scope=all with no data for this chat must not wipe it
        data = all_scope_backup()
        update = await self.run_import(data, chat=-999)
        await self.assert_no_db_changes(update, "❌ Backup does not belong to this group")

    async def test_all_scope_restores_only_current_chat(self):
        update = await self.run_import(all_scope_backup())
        self.assertEqual(texts(update)[-1], "✅ Import completed")
        for sql, params in self.conn.statements:
            if sql.startswith(("INSERT", "DELETE")):
                self.assertIn(CHAT, params)
                self.assertNotIn(FOREIGN, params)

    async def test_non_superuser_and_filename(self):
        update = await self.run_import(good_backup(), user=OTHER_USER)
        self.assertEqual(texts(update), ["🔒 You do not have permission"])
        self.assertEqual(self.conn.statements, [])
        update = await self.run_import(good_backup(), file_name="../../etc/passwd")
        self.assertEqual(texts(update), ["❌ Invalid backup format"])
        self.assertEqual(self.conn.statements, [])
        update = await self.run_import(good_backup(), file_name=None)
        self.assertEqual(self.conn.statements, [])

    async def test_unsolicited_document_ignored(self):
        update = make_update(json.dumps(good_backup()).encode())
        await backup.import_document_handler(update, MagicMock())
        self.assertEqual(self.conn.statements, [])
        update.message.reply_text.assert_not_called()

    async def test_waiting_entry_consumed_even_on_failure(self):
        await self.run_import(b"{broken")
        self.assertNotIn((CHAT, SUPER), backup.IMPORT_WAITING)

    async def test_db_failure_rolls_back_with_safe_message(self):
        for fail_on in ("INSERT INTO todos", "DELETE FROM saved_notes", "START TRANSACTION"):
            self.conn.statements.clear()
            self.conn.fail_on = fail_on
            update = await self.run_import(good_backup())
            self.assertEqual(self.conn.writes()[-1], "ROLLBACK", fail_on)
            self.assertNotIn("COMMIT", self.conn.writes())
            out = texts(update)
            self.assertEqual(out[-1], "❌ Import failed. No changes were made.")
            self.assertNotIn("secret", " ".join(out))
            self.assertNotIn("10.0.0.5", " ".join(out))
            self.assertNotIn((CHAT, SUPER), backup.IMPORT_WAITING)

    async def test_rollback_failure_is_contained(self):
        self.conn.fail_on = "INSERT INTO todos"
        original = self.conn._execute

        def execute(sql, params=()):
            if sql == "ROLLBACK":
                raise RuntimeError("gone")
            return original(sql, params)

        self.conn.cur.execute.side_effect = execute
        update = await self.run_import(good_backup())
        self.assertEqual(texts(update)[-1], "❌ Import failed. No changes were made.")


class Export(unittest.IsolatedAsyncioTestCase):
    async def test_export_output_and_format_unchanged(self):
        update = MagicMock()
        update.effective_user.id = SUPER
        update.effective_chat.id = CHAT
        update.message.reply_text = AsyncMock()
        update.message.reply_document = AsyncMock()
        context = MagicMock(args=[])
        data = good_backup()
        with patch.object(permissions, "SUPERUSER_IDS", [SUPER]), patch.object(
            runtime, "BOT_MODE", "restricted"
        ), patch.object(backup, "build_backup", return_value=data):
            await backup.export_handler(update, context)
        kwargs = update.message.reply_document.call_args.kwargs
        self.assertRegex(kwargs["filename"], r"^trisf-assistant-backup-\d{4}-\d{2}-\d{2}\.json$")
        exported = json.loads(kwargs["document"].read().decode())
        self.assertEqual(exported, data)
        self.assertEqual(backup.validate_backup(exported, CHAT)["notes"][0]["key_name"], "k")
        self.assertEqual(
            [c.args[0] for c in update.message.reply_text.call_args_list],
            ["📦 Export started", "✅ Export completed"],
        )

    async def test_export_requires_superuser(self):
        update = MagicMock()
        update.effective_user.id = OTHER_USER
        update.message.reply_text = AsyncMock()
        with patch.object(permissions, "SUPERUSER_IDS", [SUPER]):
            await backup.export_handler(update, MagicMock(args=[]))
        self.assertEqual(update.message.reply_text.call_args.args[0], "🔒 You do not have permission")


if __name__ == "__main__":
    unittest.main()
