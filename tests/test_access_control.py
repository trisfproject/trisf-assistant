import sys
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

# Stub packages that are not installed / need external services.
for name in ("dotenv", "telegram", "telegram.ext", "app.db"):
    if name not in sys.modules:
        try:
            __import__(name)
        except Exception:
            sys.modules[name] = types.ModuleType(name)
sys.modules["dotenv"].load_dotenv = getattr(sys.modules["dotenv"], "load_dotenv", lambda *a, **k: None)
tg = sys.modules["telegram"]
for attr in ("Update", "InlineKeyboardButton", "InlineKeyboardMarkup", "MessageEntity"):
    if not hasattr(tg, attr):
        setattr(tg, attr, MagicMock())
tge = sys.modules["telegram.ext"]
for attr in ("ContextTypes", "CommandHandler"):
    if not hasattr(tge, attr):
        setattr(tge, attr, MagicMock())
if not hasattr(sys.modules["app.db"], "conn"):
    sys.modules["app.db"].conn = MagicMock()

from app import permissions, runtime  # noqa: E402
from app.features import (  # noqa: E402
    admin_tools, approvals, audit, delete_message, ghost, help as help_mod,
    notes, pin, purge, todos, user_moderation,
)

SUPER, ADMIN, APPROVED, STRANGER = 1, 2, 3, 4
ALLOWED_CHAT, OTHER_CHAT = -100, -200
DENIED = "🔒 You do not have permission"


class FakeDB:
    """Tiny stand-in for the MySQL connection."""

    def __init__(self, allowed_groups=(ALLOWED_CHAT,), approved=((ALLOWED_CHAT, APPROVED),)):
        self.allowed_groups = set(allowed_groups)
        self.approved = set(approved)
        self.executed = []
        self.cur = MagicMock()
        self.cur.execute.side_effect = self._execute
        self.cur.fetchone.side_effect = lambda: self._row
        self.cur.fetchall.return_value = []
        self.cur.rowcount = 1
        self._row = None

    def cursor(self):
        return self.cur

    def _execute(self, sql, params=()):
        self.executed.append((" ".join(sql.split()), tuple(params) if params else ()))
        self._row = None
        if "FROM allowed_groups" in sql:
            self._row = (1,) if params[0] in self.allowed_groups else None
        elif "FROM approved_users" in sql and "user_id=%s" in sql and "SELECT 1" in sql:
            self._row = (1,) if tuple(params) in self.approved else None


def make_update(chat=ALLOWED_CHAT, user=STRANGER, chat_type="supergroup", args=(), reply=None):
    update = MagicMock()
    update.effective_chat.id = chat
    update.effective_chat.type = chat_type
    update.effective_user.id = user
    update.effective_user.full_name = "U"
    update.message.reply_text = AsyncMock()
    update.message.reply_to_message = reply
    update.message.message_thread_id = None
    update.message.text = "/x " + " ".join(args)
    return update


def make_context(admin_ids=(ADMIN,), args=(), member_status=None):
    context = MagicMock()
    context.args = list(args)
    admins = []
    for uid in admin_ids:
        member = MagicMock()
        member.user.id = uid
        admins.append(member)
    context.bot.get_chat_administrators = AsyncMock(return_value=admins)

    async def get_member(chat_id, user_id):
        member = MagicMock()
        member.status = member_status or ("administrator" if user_id in admin_ids else "member")
        return member

    context.bot.get_chat_member = AsyncMock(side_effect=get_member)
    return context


def replies(update):
    return [c.args[0] for c in update.message.reply_text.call_args_list]


class Base(unittest.IsolatedAsyncioTestCase):
    mode = "restricted"

    def setUp(self):
        self.db = FakeDB()
        patches = [
            patch.object(permissions, "SUPERUSER_IDS", [SUPER]),
            patch.object(runtime, "BOT_MODE", self.mode),
            patch.object(runtime, "conn", self.db),
            patch.object(permissions, "conn", self.db),
        ]
        for mod in (approvals, audit, notes, todos):
            patches.append(patch.object(mod, "conn", self.db))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        patch.object(approvals, "log_action", MagicMock()).start()
        patch.object(notes, "log_action", MagicMock()).start()
        self.addCleanup(patch.stopall)


class RestrictedMode(Base):
    async def test_unallowed_group_blocked_for_non_superuser(self):
        calls = [
            (admin_tools.promote_command, {}),
            (admin_tools.demote_command, {}),
            (admin_tools.admins_command, {}),
            (delete_message.delete_command, {}),
            (purge.purge_command, {}),
            (user_moderation.kick_command, {}),
            (user_moderation.ban_command, {}),
            (user_moderation.unban_command, {}),
            (pin.pin_command, {"reply": MagicMock()}),
            (pin.unpin_command, {}),
            (ghost.ghost_command, {}),
            (help_mod.help_command, {}),
            (notes.notes, {}),
            (todos.todo, {}),
        ]
        for handler, kw in calls:
            # Telegram admin and approved user: group-level access still wins.
            for user in (ADMIN, APPROVED):
                update = make_update(chat=OTHER_CHAT, user=user, **kw)
                context = make_context()
                await handler(update, context)
                self.assertIn("not allowed in this group", replies(update)[0], handler.__name__)
                context.bot.ban_chat_member.assert_not_called()
                context.bot.delete_message.assert_not_called()
                context.bot.promote_chat_member.assert_not_called()

    async def test_superuser_bypasses_group_restriction(self):
        update = make_update(chat=OTHER_CHAT, user=SUPER)
        self.assertTrue(await runtime.check_group(update))
        update = make_update(chat=OTHER_CHAT, user=SUPER, args=("x",))
        await audit.audit(update, make_context(args=("x",)))
        self.assertNotIn(DENIED, replies(update))

    async def test_allowed_group_passes(self):
        self.assertTrue(await runtime.check_group(make_update(user=STRANGER)))

    async def test_unknown_bot_mode_fails_closed(self):
        with patch.object(runtime, "BOT_MODE", "typo"):
            self.assertTrue(runtime.is_restricted_mode_blocked(OTHER_CHAT, STRANGER))
            self.assertFalse(runtime.is_restricted_mode_blocked(OTHER_CHAT, SUPER))


class OpenMode(Base):
    mode = "open"

    async def test_open_mode_allows_any_group(self):
        self.assertTrue(await runtime.check_group(make_update(chat=OTHER_CHAT)))


class Roles(Base):
    async def test_unauthorized_user_denied(self):
        update = make_update(user=STRANGER, args=("5",))
        await approvals.approve(update, make_context(args=("5",)))
        self.assertEqual(replies(update), [DENIED])
        self.assertFalse(any("REPLACE INTO" in s for s, _ in self.db.executed))

    async def test_admin_allowed(self):
        update = make_update(user=ADMIN, args=("5",))
        await approvals.approve(update, make_context(args=("5",)))
        self.assertIn("approved", replies(update)[0])
        self.assertTrue(any("REPLACE INTO approved_users" in s for s, _ in self.db.executed))

    async def test_superuser_allowed(self):
        update = make_update(user=SUPER, args=("5",))
        await approvals.approve(update, make_context(admin_ids=(), args=("5",)))
        self.assertIn("approved", replies(update)[0])

    async def test_approved_user_is_writer_not_admin(self):
        self.assertTrue(permissions.is_writer(ALLOWED_CHAT, APPROVED))
        self.assertFalse(permissions.is_writer(ALLOWED_CHAT, STRANGER))
        self.assertFalse(permissions.is_writer(OTHER_CHAT, APPROVED))  # approval is per group
        update = make_update(user=APPROVED, args=("5",))
        await approvals.approve(update, make_context(args=("5",)))
        self.assertEqual(replies(update), [DENIED])

    async def test_approved_user_can_write_todo_stranger_cannot(self):
        with patch.object(todos, "ensure_todo_schema", return_value={"id"}):
            update = make_update(user=APPROVED, args=("add", "x"))
            await todos.todo(update, make_context(args=("add", "x")))
            self.assertEqual(replies(update), ["📝 Todo added"])
            update = make_update(user=STRANGER, args=("add", "x"))
            await todos.todo(update, make_context(args=("add", "x")))
            self.assertEqual(replies(update), [DENIED])

    async def test_ghost_requires_admin_or_approved(self):
        update = make_update(user=STRANGER, args=("hi",))
        update.message.text = "/ghost hi"
        await ghost.ghost_command(update, make_context(args=("hi",)))
        self.assertIn("not allowed", replies(update)[0])
        self.assertFalse(update.message.delete.called)

    async def test_admin_lookup_failure_denies(self):
        context = make_context()
        context.bot.get_chat_administrators = AsyncMock(side_effect=RuntimeError("private chat"))
        update = make_update(user=STRANGER)
        self.assertFalse(await runtime.is_admin(update, context))

    async def test_telegram_admin_gate_on_moderation(self):
        for handler in (user_moderation.kick_command, user_moderation.ban_command,
                        delete_message.delete_command, purge.purge_command,
                        admin_tools.promote_command):
            update = make_update(user=STRANGER)
            context = make_context()
            await handler(update, context)
            self.assertIn("Only", replies(update)[0], handler.__name__)
            context.bot.ban_chat_member.assert_not_called()
            context.bot.promote_chat_member.assert_not_called()

    async def test_unauthorized_pin_denied(self):
        update = make_update(user=STRANGER, reply=MagicMock())
        await pin.pin_command(update, make_context())
        self.assertIn("don't have permission", replies(update)[0])


class GroupIsolation(Base):
    async def test_queries_use_effective_chat_not_arguments(self):
        # Admin of the allowed chat passes a foreign chat id as an argument.
        update = make_update(user=ADMIN)
        await audit.audit(update, make_context(args=(str(OTHER_CHAT),)))
        params = [p for s, p in self.db.executed if "FROM audit_log" in s]
        self.assertEqual(params[0][0], ALLOWED_CHAT)
        self.assertNotIn(OTHER_CHAT, params[0][:1])

    async def test_notes_and_approvals_scoped_to_chat(self):
        await notes.notes(make_update(user=STRANGER), make_context())
        await approvals.approvelist(make_update(user=ADMIN), make_context())
        for s, p in self.db.executed:
            if "saved_notes" in s or "FROM approved_users" in s and "SELECT username" in s:
                self.assertEqual(p[0], ALLOWED_CHAT)

    async def test_todo_mutations_scoped_to_chat(self):
        with patch.object(todos, "ensure_todo_schema", return_value={"id"}):
            update = make_update(user=APPROVED, args=("delete", "7"))
            await todos.todo(update, make_context(args=("delete", "7")))
        deletes = [p for s, p in self.db.executed if s.startswith("DELETE FROM todos")]
        self.assertEqual(deletes, [(7, ALLOWED_CHAT)])

    async def test_approval_in_one_group_gives_no_rights_in_another(self):
        self.db.allowed_groups.add(OTHER_CHAT)
        update = make_update(chat=OTHER_CHAT, user=APPROVED)
        with patch.object(todos, "ensure_todo_schema", return_value={"id"}):
            update.message.text = "/todo add x"
            await todos.todo(update, make_context(args=("add", "x")))
        self.assertEqual(replies(update), [DENIED])


def make_callback(data, chat=ALLOWED_CHAT, user=STRANGER, message=True):
    update = MagicMock()
    query = update.callback_query
    query.data = data
    query.from_user.id = user
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.delete_message = AsyncMock()
    if message:
        query.message.chat.id = chat
    else:
        query.message = None
    return update, query


class Callbacks(Base):
    async def test_blocked_group_callback_rejected(self):
        update, query = make_callback("help_notes", chat=OTHER_CHAT, user=ADMIN)
        await help_mod.help_button_handler(update, make_context())
        query.edit_message_text.assert_not_called()
        self.assertTrue(query.answer.call_args.kwargs.get("show_alert"))
        self.assertIn("not allowed in this group", query.answer.call_args.args[0])

    async def test_non_admin_cannot_see_admin_page(self):
        update, query = make_callback("help_admin", user=STRANGER)
        await help_mod.help_button_handler(update, make_context())
        text = query.edit_message_text.call_args.args[0]
        self.assertNotIn("/approvelist", text)
        self.assertNotIn("/kick", text)

    async def test_admin_sees_admin_page_and_superuser_too(self):
        for user in (ADMIN, SUPER):
            update, query = make_callback("help_admin", user=user)
            await help_mod.help_button_handler(update, make_context())
            self.assertIn("/approvelist", query.edit_message_text.call_args.args[0])

    async def test_admin_rights_do_not_carry_to_other_chat(self):
        # Admin of the allowed chat presses a button on a message in another allowed chat
        # where they are not an admin: rights come from the message's chat only.
        self.db.allowed_groups.add(OTHER_CHAT)
        context = make_context()

        async def member(chat_id, user_id):
            m = MagicMock()
            m.status = "administrator" if (chat_id == ALLOWED_CHAT and user_id == ADMIN) else "member"
            return m

        context.bot.get_chat_member = AsyncMock(side_effect=member)
        update, query = make_callback("help_admin", chat=OTHER_CHAT, user=ADMIN)
        await help_mod.help_button_handler(update, context)
        self.assertNotIn("/approvelist", query.edit_message_text.call_args.args[0])

    async def test_missing_or_manipulated_callback_data(self):
        context = make_context()
        for data in (None, "", "help_", "help_../../x", "help_admin; DROP", "x" * 500, "help_downtime"):
            update, query = make_callback(data)
            await help_mod.help_button_handler(update, context)  # must not raise
            self.assertNotIn("/approvelist", str(query.edit_message_text.call_args))

    async def test_missing_message_or_query(self):
        update, query = make_callback("help_admin", message=False)
        await help_mod.help_button_handler(update, make_context())
        query.edit_message_text.assert_not_called()
        update = MagicMock()
        update.callback_query = None
        await help_mod.help_button_handler(update, make_context())


if __name__ == "__main__":
    unittest.main()
