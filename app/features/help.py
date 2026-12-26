from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from app.features.audit import AUDIT_ACTIONS, AUDIT_PAGE_SIZE, VIEW_TTL_SECONDS
from app.features.groups import (
    CACHE_TTL_SECONDS as GROUPS_CACHE_TTL_SECONDS,
    GROUPS_PAGE_SIZE,
    MAX_CACHE_ENTRIES as GROUPS_CACHE_MAX,
    VIEW_TTL_SECONDS as GROUPS_VIEW_TTL_SECONDS,
)
from app.features.note_markdown import MAX_BUTTONS
from app.features.notes import NOTES_PAGE_SIZE
from app.permissions import is_superuser
from app.runtime import OWNER_CONTACT, check_group, is_restricted_mode_blocked
from app.messages import GROUP_NOT_ALLOWED


def describe_duration(seconds):
    if seconds % 3600 == 0:
        amount, unit = seconds // 3600, "hour"
    else:
        amount, unit = max(1, seconds // 60), "minute"
    return f"{amount} {unit}" + ("" if amount == 1 else "s")


AUDIT_ACTIONS_TEXT = ", ".join(AUDIT_ACTIONS[:-1]) + " or " + AUDIT_ACTIONS[-1]
AUDIT_VIEW_TTL_TEXT = describe_duration(VIEW_TTL_SECONDS)
GROUPS_CACHE_TTL_TEXT = describe_duration(GROUPS_CACHE_TTL_SECONDS)
GROUPS_VIEW_TTL_TEXT = describe_duration(GROUPS_VIEW_TTL_SECONDS)


async def can_view_admin(context, chat_id, user_id):
    if is_superuser(user_id):
        return True

    return await is_telegram_group_admin(context, chat_id, user_id)


async def is_telegram_group_admin(context, chat_id, user_id):
    if chat_id is None:
        return False

    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
    except Exception:
        return False

    return member.status in ("administrator", "creator")


def build_help_keyboard(show_admin=False):
    keyboard = [
        [
            InlineKeyboardButton("📌 Notes", callback_data="help_notes"),
            InlineKeyboardButton("📍 Messages", callback_data="help_messages"),
        ],
        [
            InlineKeyboardButton("👤 Info", callback_data="help_info"),
        ],
    ]

    channel_button = InlineKeyboardButton(
        "📢 Channel",
        url="https://t.me/trisfproject",
    )

    if show_admin:
        keyboard.append(
            [
                InlineKeyboardButton("🧰 Utilities", callback_data="help_utilities"),
                InlineKeyboardButton("🔐 Admin", callback_data="help_admin"),
            ]
        )
    else:
        keyboard.append(
            [
                InlineKeyboardButton("🧰 Utilities", callback_data="help_utilities"),
            ]
        )

    keyboard.append(
        [
            channel_button,
            InlineKeyboardButton("✅ Done", callback_data="help_done"),
        ]
    )

    return keyboard


def submenu_keyboard():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "⬅ Back",
                    callback_data="help_back",
                ),
                InlineKeyboardButton(
                    "✅ Done",
                    callback_data="help_done",
                ),
            ]
        ]
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_group(update):
        return
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id if update.effective_chat else None
    show_admin = await can_view_admin(context, chat_id, user_id)
    keyboard = build_help_keyboard(show_admin)

    await update.message.reply_text(
        "🤖 trisf assistant\n\nWhat do you want to check?",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def help_button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.from_user or not query.message or not query.message.chat:
        if query:
            await query.answer()
        return

    data = query.data
    user_id = query.from_user.id
    chat_id = query.message.chat.id
    if is_restricted_mode_blocked(chat_id, user_id):
        await query.answer(GROUP_NOT_ALLOWED(OWNER_CONTACT), show_alert=True)
        return
    await query.answer()
    show_admin = await can_view_admin(context, chat_id, user_id)
    show_admin_management = await is_telegram_group_admin(context, chat_id, user_id)

    if data == "help_done":
        try:
            await query.delete_message()
        except Exception:
            await query.edit_message_text("✅ Done")
        return

    if data == "help_back":
        keyboard = build_help_keyboard(show_admin)
        await query.edit_message_text(
            "🤖 trisf assistant\n\nWhat do you want to check?",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return

    if data == "help_notes":
        text = (
            "📌 Notes\n\n"
            "#<key>\n"
            "Open a saved note, e.g. #deploy\n\n"
            "/notes\n"
            f"List notes in this group ({NOTES_PAGE_SIZE} per page).\n\n"
            "/save <key> <text>\n"
            "Save a note (approved users, group admins and superuser).\n"
            "Or reply to a message and send /save <key>.\n\n"
            "/update <key> <text>\n"
            "Replace an existing note (admins only).\n\n"
            "/delete <key>\n"
            "Delete a note (admins only).\n\n"
            "Keys are single words without spaces. Text can have several lines.\n\n"
            "Formatting\n"
            "**bold**  *italic*  ~~strike~~\n"
            "`code` or a block between two ``` lines\n"
            "# Heading\n"
            "- bullet   1. numbered\n"
            "[text](https://example.com)\n\n"
            f"URL buttons (up to {MAX_BUTTONS}, two per row)\n"
            "[button:Label](https://example.com)\n"
            "Put each on its own line. Buttons appear under the note and are not "
            "shown as text. Only http and https links work."
        )
        await query.edit_message_text(
            text,
            reply_markup=submenu_keyboard(),
        )
        return

    if data == "help_messages":
        await query.edit_message_text(
            "📍 Messages\n\n"
            "/pin\nPin replied message (silent)\n\n"
            "/pin loud\nPin replied message with notification\n\n"
            "/unpin\nRemove pinned message (silent)\n\n"
            "/unpin loud\nRemove pinned message with notification\n\n"
            "/ghost\n"
            "Send anonymous relay message via bot\n\n"
            "/afk <reason>\n"
            "Mark yourself as away.\n"
            "The bot notifies others when they mention or reply to you.",
            reply_markup=submenu_keyboard(),
        )
        return


    if data == "help_info":
        await query.edit_message_text(
            "👤 Info\n\n"
            "/id\n"
            "Show your Telegram user ID.\n"
            "Reply to a user message to show their ID.\n\n"
            "/chatid\n"
            "Show current chat ID and type.\n"
            "In forum topics, also shows thread ID.",
            reply_markup=submenu_keyboard(),
        )
        return

    if data == "help_utilities":
        await query.edit_message_text(
            "🧰 Utilities\n\n"
            "/pw\n"
            "Generate secure password\n\n"
            "/coffee\n"
            "Check current coffee status (totally scientific)",
            reply_markup=submenu_keyboard(),
        )
        return

    if data == "help_admin":
        if show_admin:
            text = (
                "🔐 Admin tools\n\n"
                "/approve\n"
                "Reply to a user to approve them, or use /approve <user_id>.\n\n"
                "/revoke\n"
                "Reply to a user, or use /revoke @username or /revoke <user_id>.\n\n"
                "/approvelist\n"
                "Show approved users in this group.\n\n"
                "/update <key> <text>\n"
                "/delete <key>\n"
                "Change or remove a note (admins only).\n\n"
                "/audit\n"
                "Show recent activity in this group.\n\n"
                "/audit <action>\n"
                f"Filter by action: {AUDIT_ACTIONS_TEXT}.\n\n"
                "/audit <target>\n"
                "Filter by target (note key or user ID): what was acted on, "
                "not who did it.\n\n"
                "/audit target <value>\n"
                "Filter a target whose name matches an action keyword.\n"
                "/audit delete = action delete. "
                "/audit target delete = target named delete.\n\n"
                "/audit (as a reply)\n"
                "Reply to a user's message to filter activity by the actor, "
                "the user who performed it. Can be combined with an action "
                "or target.\n\n"
                f"Results show {AUDIT_PAGE_SIZE} entries per page. "
                "Use Previous and Next to navigate.\n"
                f"Audit pagination buttons expire after {AUDIT_VIEW_TTL_TEXT} "
                "or when the bot restarts.\n\n"
                "/health\n"
                "/status bot|db\n"
                "Check bot and database health."
            )
            if show_admin_management:
                text += (
                    "\n\n/admins\n"
                    "Show list of group admins.\n\n"
                    "/promote\n"
                    "Promote a user as moderator admin.\n\n"
                    "/demote\n"
                    "Remove admin role from user.\n\n"
                    "/del\n"
                    "Delete replied message.\n\n"
                    "/purge\n"
                    "Delete message range (reply to oldest message).\n\n"
                    "/kick\n"
                    "Remove user from group.\n\n"
                    "/ban\n"
                    "Ban user from group.\n\n"
                    "/unban\n"
                    "Unban user."
                )
            if is_superuser(user_id):
                text += (
                    "\n\nSuperuser only\n\n"
                    "/export\n"
                    "Create a backup export (/export all for every group).\n\n"
                    "/import\n"
                    "Restore data from a backup JSON file.\n\n"
                    "/allowgroup\n"
                    "Allow the current group or supergroup to use the bot.\n"
                    "Run it inside that group or supergroup. It takes no arguments.\n\n"
                    "/removegroup [chat_id]\n"
                    "Remove the current group, or one entry by chat ID.\n"
                    "Removing a positive ID can take away that user's DM access "
                    "in restricted mode.\n\n"
                    "/allowedgroups\n"
                    "List allowed groups. Each entry shows the chat ID, the "
                    "Telegram name when known, the chat type when Telegram "
                    "returns one, and a status:\n"
                    "available, unavailable, no access, migrated to <new id>, "
                    "or check failed.\n"
                    f"Up to {GROUPS_PAGE_SIZE} entries per page. "
                    "Use Previous and Next when there is another page.\n"
                    "Only the requester can use those buttons, only while they "
                    "are still a superuser, and only in the chat where the list "
                    "was opened.\n"
                    f"Buttons expire after {GROUPS_VIEW_TTL_TEXT} or when the bot "
                    "restarts.\n"
                    f"A lookup other than check failed is cached for {GROUPS_CACHE_TTL_TEXT}, "
                    f"up to {GROUPS_CACHE_MAX} entries. "
                    "A check failed result is not cached. A timeout or a "
                    "slow-down also marks the rest of that page as check failed.\n"
                    "Migration shows the new ID only and does not change the "
                    "allowlist. Unavailable and no-access entries stay until "
                    "you remove them.\n"
                    "If Telegram does not return a type, the ID is classified "
                    "as unverified."
                )
        else:
            text = (
                "🔐 Admin tools\n\n"
                "Admin menu is available to group admins, owners, and superusers."
            )

        await query.edit_message_text(
            text,
            reply_markup=submenu_keyboard(),
        )
        return
