# trisf-assistant Documentation

**trisf-assistant** is a Telegram assistant bot built for internal team workflows.

It provides shared notes, approvals, on-call tracking, and small operational utilities directly inside Telegram, with group data safely scoped by `chat_id` using MySQL.

## Implemented Commands

Current registered command handlers:

```text
/save
/update
/delete
/notes
/approve
/revoke
/approvelist
/promote
/demote
/admins
/del
/purge
/allowgroup
/removegroup
/allowedgroups
/allowlist
/groups
/audit
/afk
/oncall
/export
/import
/health
/help
/status
/id
/chatid
/pw
/coffee
/ghost
/pin
/unpin
```

Messages that start with `#` are handled as note lookups. For example, `#deploy` looks for a saved note with key `deploy`.

## Deployment

Copy the environment template and start Docker Compose:

```bash
cp .env.sample .env
nano .env
docker compose up -d
```

`sql/schema.sql` is applied automatically only when MySQL initializes a fresh data directory. For an existing database, apply new schema changes from `sql/migrations/` manually.

The production layout is expected to be:

```text
/mnt/nfs/docker/trisf-assistant/
├── apps
├── mysql
└── logs
```

`docker-compose.yml` reads `.env` from the repo root, mounts MySQL data at `/mnt/nfs/docker/trisf-assistant/mysql`, and persists bot logs at `/mnt/nfs/docker/trisf-assistant/logs`.

## Configuration

Example `.env`:

```env
BOT_TOKEN=

DB_HOST=db
DB_USER=
DB_PASS=
DB_NAME=trisf_assistant

MYSQL_DATABASE=trisf_assistant
MYSQL_USER=
MYSQL_PASSWORD=
MYSQL_ROOT_PASSWORD=

SUPERUSER_IDS=12345678

BOT_MODE=restricted
OWNER_CONTACT=@trisf
```

`DB_HOST=db` is required for the bot container to connect to the MySQL service in Docker Compose.

## Access Control Model

`SUPERUSER_IDS` is a comma-separated list of Telegram user IDs. Superusers bypass restricted mode and can run superuser-only commands.

Approved users are stored per group in `approved_users`. Approved users can save notes in that group.

Allowed groups are stored in `allowed_groups`. In restricted mode, a group must be allowed before normal users can use commands.

Restricted mode blocks a command only when both conditions are true:

```text
chat_id is not in allowed_groups
AND
user_id is not in SUPERUSER_IDS
```

Group admins can run admin commands in allowed groups. Superusers can run privileged commands even before a group is allowed.

## Notes

Create a note directly:

```text
/save key value
```

Save a replied message as a note:

```text
reply to a text message or media caption
/save key
```

Examples:

```text
/save deploy deploy jam 23:00
```

If a user replies to `Kong Production eli...` and sends:

```text
/save kong-prod
```

the note key is `kong-prod` and the note value is the replied message text or caption.

Lookup a note:

```text
#key
```

Use `#note_key` to retrieve saved notes.

List notes:

```text
/notes
```

Update an existing note:

```text
/update key new value
```

Delete a note:

```text
/delete key
```

Notes are stored in a per-group namespace using `chat_id`.

### Note formatting

Notes are shown as normal Telegram text. Code formatting appears only when it is written in the note. The note is stored exactly as typed (Markdown source); it is converted to Telegram HTML only when displayed.

Supported Markdown:
```text
**bold**   *italic*   ~~strikethrough~~
# Heading   ## Heading
- bullet item
1. numbered item
[link text](https://example.com)
`inline code`
```
Fenced code blocks use triple backticks on their own lines, optionally with a language after the opening fence. Markdown inside code is not interpreted.

Add URL buttons below the note with `button:` links on their own lines:
```text
# Google Apps (GApps)

1. Pilih tipe CPU arm64.
2. Pilih versi Android.

[button:OpenGApps](https://opengapps.org)
[button:BitGApps](https://example.com)
```
Button lines are not shown in the message. Buttons are placed two per row, up to 10 per note. Only `http` and `https` URLs are accepted; a `button:` or normal link with any other URL is shown as plain text. Without `button:` links no keyboard is attached.

Formatting that cannot be rendered safely (for example overlapping `**` and `*`) is shown as plain text for that line. Existing plain-text notes keep working without changes. Because notes are no longer shown in a monospace block, column alignment with spaces is not preserved unless the text is placed in a fenced code block.

## Group Access

These commands require a superuser.

Allow the current group:

```text
/allowgroup
```

Run it inside the group or supergroup you want to allow. Only chats of type `group` or `supergroup` can be registered. It is refused in private chats, channels, and any other chat type. It takes no arguments: if you pass one, the bot shows the usage text and does not allow the chat. The reply shows the group title and ID, and says the group is already allowed when it is already in the list.

Remove a group:

```text
/removegroup
/removegroup <chat_id>
```

Without an argument it removes the chat where the command is run. With one numeric chat ID it removes that entry from any chat, which is how to clean up groups the bot can no longer see and legacy entries. The reply confirms the removal only when an entry was actually deleted; otherwise it says the chat is not in the allowed list. An invalid ID or more than one argument shows the usage text.

Removing a positive ID (a private chat) can take away that user's access in direct messages while `BOT_MODE=restricted`, because their direct chat is allowed only by that entry. The reply includes a warning when this happens.

List allowed groups:

```text
/allowlist
/groups
/allowedgroups
```

The list is every row in `allowed_groups`, ordered by chat ID. It is not limited to the chat where you run the command. An empty list replies `👥 No allowed groups found`.

Each entry can show:

- the chat ID
- the Telegram name, when the lookup succeeds: the group title, or for a private chat the person's name or `@username`
- the chat type returned by Telegram, when a type is returned
- the check status

A name longer than 80 characters is shortened. The name line is left out when Telegram did not provide a name. A successful lookup also leaves out the type line when no type was provided. Failed lookups still show the unverified type line described below.

| Status | Meaning |
| --- | --- |
| `available` | Telegram returned the chat. |
| `unavailable` | Telegram rejected the lookup. The row stays in the allowlist. |
| `no access` | The bot cannot access the chat. The row stays in the allowlist. |
| `migrated to <new_id>` | The group now has a new chat ID. The old row is kept and the new ID is not added. |
| `check failed` | This entry was not confirmed. The failure is not cached. |

`unavailable` and `no access` are not deleted automatically. Remove a row yourself with `/removegroup <chat_id>` if you no longer want it.

A migrated group has to be allowed at its new ID by someone opening that supergroup and running `/allowgroup` there. Then remove the old ID with `/removegroup <chat_id>`. There is no command that writes the new ID for you.

Example:

```text
👥 Allowed Groups (4)

1. -1001234567890
   Name: Ops
   Type: supergroup
   Status: available

2. -1009876543210
   Status: migrated to -1001111111111
   ⚠ Old ID kept. Allow the new group, then remove this ID.

3. -1001234567891
   Status: unavailable
   Type: supergroup/channel (unverified)

4. 842184946
   Status: no access
   Type: private chat
   ⚠ Legacy entry

⚠ Legacy entries are not groups. Remove one with /removegroup <chat_id>.
```

The type in an `available` entry is the type Telegram returned (`private`, `group`, `supergroup`, or `channel`). It is not guessed from the ID. `migrated to <new_id>` does not include a type line.

When Telegram does not return a type (`unavailable`, `no access`, or `check failed`), the type line is an unverified classification of the ID:

| Chat ID | Shown as |
| --- | --- |
| Positive | `private chat` |
| `-1000000000000` or lower (the `-100…` form) | `supergroup/channel (unverified)` |
| Any other negative ID | `group (unverified)` |

A supergroup and a channel cannot be told apart from the ID alone, so both use `supergroup/channel (unverified)` until a lookup succeeds.

A positive ID is always marked `⚠ Legacy entry`, including when Telegram did verify it as `private`. Earlier versions saved whichever chat `/allowgroup` was typed in, so a user's ID can appear in the list. These rows are never removed automatically. They still allow that user's direct messages in restricted mode until you remove them with `/removegroup <chat_id>`. When the list contains any legacy entry, the reminder line in the example is shown under every page.

Long lists show 15 entries per page. The heading always includes the total. When there is more than one page, the message also shows `Page 1/2` and Previous and Next buttons. The first page has Next only, and the last page has Previous only. One page has no buttons.

Only the user who opened the list can use the buttons, and only in the chat where that message was sent. Another superuser cannot use them. The opener must still be a superuser when the button is pressed. The buttons stop working after 1 hour or when the bot restarts; run `/allowedgroups` again.

A result other than `check failed` is kept in memory for 10 minutes, up to 500 chats. `check failed` is not stored, so a later list asks Telegram about that chat again unless an earlier result for it is already cached. The cache is dropped when the bot restarts.

If Telegram tells the bot to slow down, or a lookup times out, the rest of that page is not looked up. Those later rows are also shown as `check failed`, and that failure is not written to the cache. Any other lookup error stays on that one entry. If the list itself cannot be loaded, the bot replies `⚠ Could not load the group list. Please try again.` and does not change the allowlist.

## Identifier Commands

Show Telegram user information for the current user:

```text
/id
```

Reply to a user message and run:

```text
/id
```

The bot shows information for the replied user.

Username lookup with `/id @username` is not supported by Telegram for regular members. Reply to the user's message and run `/id` instead.

Output format:

```text
👤 User info

id:
username:
name:
is_bot:
```

`username` is shown as `none` if the user has no public username.

Show Telegram chat identifier information:

```text
/chatid
```

In a private chat, the output format is:

```text
👤 Chat info

chat_id:
type:
```

In a group without a topic, the output format is:

```text
👥 Chat info

chat_id:
type:
title:
```

In a forum topic thread, the output format is:

```text
🧵 Topic info

chat_id:
thread_id:
type:
```

`thread_id` only appears when the command is executed inside a forum topic thread.

## Help Menu

Open the interactive inline-button help menu:

```text
/help
```

The menu groups commands by category and includes Back and Done buttons. The Admin category is shown to superusers and Telegram group admins or owners.

Help categories:

```text
📌 Notes
📍 Messages
👤 Info
🧰 Utilities
🔐 Admin
📢 Channel
```

The Notes category lists `#key`, `/notes`, `/save`, `/update`, `/delete`, the supported Markdown formatting, and `[button:Label](url)` URL buttons.

The Admin category lists `/approve`, `/revoke`, `/approvelist`, `/update`, `/delete`, `/audit`, `/health`, and `/status`. Telegram group admins and owners also see the moderation commands `/admins`, `/promote`, `/demote`, `/del`, `/purge`, `/kick`, `/ban`, and `/unban`. A separate "Superuser only" section with `/export`, `/import`, `/allowgroup`, `/removegroup`, and `/allowedgroups` is shown to superusers only.

## Utility Commands

### /pw

Generate secure password.

Usage:

```text
/pw
/pw 24
```

Default:

```text
16 characters
```

Allowed range:

```text
8-64 characters
```

Charset:

```text
human-safe characters without ambiguous symbols
```

Example:

```text
/pw 20
```

### /coffee

Returns random coffee level status with ops-style witty message.

Usage:

```text
/coffee
```

Example output:

```text
☕ Coffee level: HIGH
deployment mood looks promising today.
```

## Ghost Relay Commands

### /ghost

Send message anonymously through the bot.

Usage:

```text
/ghost deploy production sekarang
```

Or:

```text
reply message + /ghost
```

Requirements:

```text
bot must have delete_messages permission
```

Allowed users:

```text
approved users
group admins
superusers
```

## Message Pinning Commands

Pin or unpin important messages in group chats by replying.

These commands require the bot to be group admin with pin permission enabled.

### /pin

Pin a message in the chat.

Usage:

Reply to a message. By default, `/pin` uses silent mode:

```text
/pin
```

Use loud mode to send a Telegram notification to group members:

```text
/pin loud
```

Example:

```text
(reply to deployment notice)
/pin
```

Response:

```text
📌 Message pinned
```

Permissions:

```text
Approved users
Group admins
Group owners
Superusers
```

### /unpin

Unpin pinned messages in the chat.

Usage:

Default silent mode:

```text
/unpin
```

Use loud mode to send a Telegram notification to group members:

```text
/unpin loud
```

Response:

```text
📍 Message unpinned
```

Permissions:

```text
Approved users
Group admins
Group owners
Superusers
```

If the bot is not admin in the group:

Response:

```text
❌ I need pin permission to do that.
```

## Approval

Approve a user by replying to their message:

```text
/approve
```

Approve by Telegram user ID:

```text
/approve 12345678
```

Revoke approval:

```text
/revoke 12345678
```

List approved users:

```text
/approvelist
```

Approval commands can be run by group admins in allowed groups and by superusers.

## Admin Management Commands

Manage Telegram supergroup administrators.

These commands only work in supergroups. They require the user running the command to already be a Telegram group admin or group owner. Superuser access alone is not enough.

Promote a user as moderator-level admin:

```text
reply to a user message
/promote
```

Or resolve an existing admin by username:

```text
/promote @username
```

Remove admin role:

```text
reply to a user message
/demote
```

Show the current group admin list:

```text
/admins
```

Permissions:

```text
Telegram group admins only
```

The bot must also be a group admin with permission to add new admins.

## Moderation Commands

Promote a user as moderator admin:

```text
reply to a user message
/promote
```

Remove admin role from user:

```text
reply to a user message
/demote
```

Show list of group admins:

```text
/admins
```

Delete a replied message:

```text
reply to a message
/del
```

The bot deletes the replied message and the `/del` command message.

Permissions:

```text
Telegram group admins only
```

The bot must also be a group admin with permission to delete messages.

Delete messages in a range:

```text
reply to the oldest message
/purge
```

The bot deletes messages from the replied message through the `/purge` command message.

Limits:

```text
max 24 hours old
max 200 messages
```

Permissions:

```text
Telegram group admins only
```

Remove a user from the group:

```text
reply to a user message
/kick
```

Ban a user from the group:

```text
reply to a user message
/ban
```

Unban a user:

```text
/unban <user_id>
```

Permissions:

```text
Telegram group admins only
```

## Oncall

Show current on-call user:

```text
/oncall
/oncall status
```

Set on-call user:

```text
/oncall set @username
```

Clear on-call status:

```text
/oncall clear
```

`/oncall` and `/oncall status` are available to everyone in allowed groups. `/oncall set` and `/oncall clear` require a group admin or superuser.

## AFK

Set global AFK status:

```text
/afk lunch
/afk meeting
/afk driving
```

AFK status is global across all chats. When another user mentions an AFK user or replies to the AFK user's message, the bot replies with the AFK reason and how long the user has been AFK.

When the AFK user sends any new message, the bot clears the AFK status automatically and replies that the user is back.

## Audit

Show recent audit entries for the current group, newest first, 10 per page:

```text
/audit
```

The audit log records note changes (`save`, `update`, `delete`) and approval changes (`approve`, `revoke`).

Filter by action (`save`, `update`, `delete`, `approve` or `revoke`):

```text
/audit delete
```

Filter by target. The target is what the activity was applied to: a note key, or the user ID for `approve` and `revoke`:

```text
/audit deploy
/audit 12345678
```

The first argument is read as an action when it is one of the action names above, so `/audit delete` shows deletions. To look up a target that is named like an action, for example a note called `delete`, use the explicit form:

```text
/audit target delete
```

Filter by the actor, the user who performed the activity: reply to one of that user's messages with `/audit`. A reply can be combined with an action or a target, for example replying with `/audit delete` shows only that user's deletions. The reply filter matches the user who did the action, not the target.

```text
/audit    (as a reply to a user's message)
```

Each result shows the total number of entries, the active filter, and the current page. Use the Previous and Next buttons to move between pages. Only the admin who ran the command can use the buttons, and they stop working after 1 hour or when the bot restarts; run `/audit` again to get a fresh list.

Audit entries are stored per group.

Audit commands require a group admin or superuser.

## Backup

Export current group data:

```text
/export
```

Default export is group-scoped. It exports only the current `chat_id` for notes, approvals, and on-call status.

Export all groups data:

```text
/export all
```

`/export` and `/import` require a superuser. Operational rule: run full export from a private chat with the bot because it may contain data for multiple groups.

Import a backup:

```text
/import
```

The bot asks for a JSON backup file. Upload the exported JSON document. Import restores rows for the current `chat_id`.

Backups created by earlier versions may still contain `todos` and `reminders` tables. They are accepted and those tables are ignored.

## Health

General health check:

```text
/health
```

Status usage:

```text
/status
```

Database status:

```text
/status db
```

Other implemented status targets:

```text
/status bot
```

Health and status commands require a group admin or superuser.

## Logging

Runtime logs are written to:

```text
/app/logs/bot.log
```

In Docker deployment, this is mounted to:

```text
/mnt/nfs/docker/trisf-assistant/logs
```

Container logs are still available with:

```bash
docker logs trisf-assistant
```

## Security Notes

Use `BOT_MODE=restricted` for production.

Do not commit `.env`.

Use a dedicated MySQL user for the bot.

Keep `SUPERUSER_IDS` limited to trusted operators.
