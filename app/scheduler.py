import asyncio
import html
import json
import datetime
import logging
import time
import uuid

from telegram.error import BadRequest, ChatMigrated, Forbidden, RetryAfter

from app.db import get_connection

logger = logging.getLogger(__name__)

# Delivery guarantee: at-least-once. A reminder is marked sent only after
# Telegram accepts the message. A crash between the send and the database
# update, or an outage that outlasts the lease, can deliver the same
# reminder twice. Reminders are never silently dropped unless they exhaust
# MAX_ATTEMPTS (status 'failed', kept for inspection).
#
# Claim ownership: every state change after the claim is conditional on
# claim_token, so a worker whose claim was taken over cannot overwrite the
# new owner's state.
#
# Lease: claimed_at is the lease timestamp. The worker renews it for its
# whole batch before every delivery. One step (send + database updates) is
# bounded by SEND_TIMEOUT_SECONDS plus a few seconds, far below
# STALE_AFTER_SECONDS, so a live worker never loses its lease. Only a worker
# that stopped renewing (crash, DB outage) is recovered.
#
# Database connection: app.db exposes a single pymysql connection shared by
# the whole bot. That is safe because all database access happens on the
# event loop thread and every database operation here is a synchronous
# helper with no await in the middle, so statements never interleave.
# Keep it that way: do not await between execute() and fetch*(), and do not
# call these helpers from other threads.
POLL_SECONDS = 30
BATCH_SIZE = 20
MAX_ATTEMPTS = 5
STALE_AFTER_SECONDS = 300
SEND_TIMEOUT_SECONDS = 60
RETRY_BASE_SECONDS = 60
RETRY_MAX_SECONDS = 1800
MARK_SENT_TRIES = 3

# Health tracking (read by /health and /status). Updated only by the worker
# loop below; it does not influence reminder processing.
# last_ok is a heartbeat: set after every successful claim and after every
# processed reminder, so a long batch is not mistaken for a stalled worker.
HEALTHY_MAX_AGE_SECONDS = POLL_SECONDS * 3
STALE_MAX_AGE_SECONDS = STALE_AFTER_SECONDS
STARTUP_GRACE_SECONDS = POLL_SECONDS * 2
HEALTH = {
 "started": None,
 "last_ok": None,
 "last_ok_wall": None,
 "consecutive_failures": 0,
 "last_error": None,
 "fatal": None,
}


def record_worker_start():
 HEALTH.update(
  started=time.monotonic(),
  last_ok=None,
  last_ok_wall=None,
  consecutive_failures=0,
  last_error=None,
  fatal=None,
 )


def record_ok():
 HEALTH["last_ok"] = time.monotonic()
 HEALTH["last_ok_wall"] = datetime.datetime.now()
 HEALTH["consecutive_failures"] = 0


def record_failure(label):
 HEALTH["consecutive_failures"] += 1
 HEALTH["last_error"] = label


def get_scheduler_health(task):
 """Return (state, reason, last_ok_wall, age_seconds).

 state is "healthy", "degraded" or "unhealthy". Only the exception class
 name is ever exposed.
 """
 last_wall = HEALTH["last_ok_wall"]
 if task is None:
  return "unhealthy", "not running", last_wall, None
 if task.done():
  if HEALTH["fatal"]:
   return "unhealthy", f"crashed ({HEALTH['fatal']})", last_wall, None
  return "unhealthy", "stopped", last_wall, None
 now = time.monotonic()
 if HEALTH["last_ok"] is None:
  if HEALTH["started"] is not None and now - HEALTH["started"] <= STARTUP_GRACE_SECONDS:
   return "degraded", "starting, no cycle completed yet", None, None
  reason = "no successful cycle yet"
  if HEALTH["last_error"]:
   reason += f" (last error: {HEALTH['last_error']})"
  return "unhealthy", reason, None, None
 age = int(now - HEALTH["last_ok"])
 if age > STALE_MAX_AGE_SECONDS:
  return "unhealthy", "stale, no recent activity", last_wall, age
 if HEALTH["consecutive_failures"]:
  return "degraded", f"last cycle failed ({HEALTH['last_error']})", last_wall, age
 if age > HEALTHY_MAX_AGE_SECONDS:
  return "degraded", "cycle delayed", last_wall, age
 return "healthy", "running", last_wall, age


# reminder id -> claim token for reminders Telegram accepted but whose "sent"
# update failed. Retried every cycle and never re-sent by this process.
UNMARKED = {}


def requester_mention(requester):
 user_id = requester.get("id")
 full_name = requester.get("full_name") or str(user_id)

 return f'<a href="tg://user?id={user_id}">{html.escape(full_name)}</a>'


def parse_reminder_payload(raw_message, user_id):
 try:
  payload = json.loads(raw_message)
 except (TypeError, json.JSONDecodeError):
  return {
   "text": raw_message,
   "requester": {
    "id": user_id,
    "full_name": str(user_id),
   },
   "thread_id": None,
  }

 if not isinstance(payload, dict):
  return {
   "text": raw_message,
   "requester": {
    "id": user_id,
    "full_name": str(user_id),
   },
   "thread_id": None,
  }

 requester = payload.get("requester") or {}
 if not requester.get("id"):
  requester["id"] = user_id
 if not requester.get("full_name"):
  requester["full_name"] = str(requester["id"])

 return {
  "text": payload.get("text") or "",
  "requester": requester,
  "thread_id": payload.get("thread_id"),
 }


def retry_delay(attempts, exc):
 delay = RETRY_BASE_SECONDS * (2 ** max(attempts - 1, 0))
 if isinstance(exc, RetryAfter):
  wait = exc.retry_after
  wait = wait.total_seconds() if hasattr(wait, "total_seconds") else wait
  delay = max(delay, int(wait) + 1)
 return int(min(delay, RETRY_MAX_SECONDS))


def is_permanent_failure(exc):
 return isinstance(exc, (Forbidden, BadRequest, ChatMigrated))


def claim_due_reminders(cursor):
 """Atomically claim due reminders. Returns the claimed rows.

 A single UPDATE both selects and locks the rows, so concurrent workers
 cannot claim the same reminder. Rows stuck in 'processing' longer than
 STALE_AFTER_SECONDS (worker died) are claimed again. Legacy rows
 (sent=FALSE, status 'pending') are claimed like new ones.
 """
 cursor.execute(
  """
  UPDATE reminders
  SET status='failed', claim_token=NULL, claimed_at=NULL
  WHERE sent=FALSE AND status='processing'
  AND claimed_at < NOW() - INTERVAL %s SECOND
  AND attempts >= %s
  """,
  (STALE_AFTER_SECONDS, MAX_ATTEMPTS),
 )
 token = uuid.uuid4().hex
 cursor.execute(
  """
  UPDATE reminders
  SET status='processing', claim_token=%s, claimed_at=NOW(),
   attempts=attempts+1
  WHERE sent=FALSE AND remind_at<=NOW() AND attempts < %s
  AND (
   (status='pending'
    AND (next_attempt_at IS NULL OR next_attempt_at<=NOW()))
   OR (status='processing'
    AND claimed_at < NOW() - INTERVAL %s SECOND)
  )
  ORDER BY remind_at, id
  LIMIT %s
  """,
  (token, MAX_ATTEMPTS, STALE_AFTER_SECONDS, BATCH_SIZE),
 )
 if cursor.rowcount == 0:
  return token, []
 cursor.execute(
  """
  SELECT id,chat_id,user_id,message,attempts
  FROM reminders
  WHERE claim_token=%s AND status='processing' AND sent=FALSE
  ORDER BY remind_at, id
  """,
  (token,),
 )
 return token, cursor.fetchall()


def with_cursor(func, *args):
 """Run one synchronous database operation on the shared connection."""
 cursor = get_connection().cursor()
 try:
  return func(cursor, *args)
 finally:
  cursor.close()


def renew_and_check(cursor, reminder_id, token):
 """Extend the lease of the whole batch, then confirm this row is still ours."""
 cursor.execute(
  """
  UPDATE reminders
  SET claimed_at=NOW()
  WHERE claim_token=%s AND status='processing' AND sent=FALSE
  """,
  (token,),
 )
 # rowcount cannot be used here: an unchanged claimed_at (same second) is
 # reported as 0 affected rows, so ownership is checked explicitly.
 cursor.execute(
  """
  SELECT 1 FROM reminders
  WHERE id=%s AND claim_token=%s AND status='processing' AND sent=FALSE
  """,
  (reminder_id, token),
 )
 return cursor.fetchone() is not None


def mark_sent(cursor, reminder_id, token):
 """Returns True only if this worker still owned the claim."""
 cursor.execute(
  """
  UPDATE reminders
  SET sent=TRUE, status='sent', claim_token=NULL, claimed_at=NULL
  WHERE id=%s AND claim_token=%s AND status='processing' AND sent=FALSE
  """,
  (reminder_id, token),
 )
 return cursor.rowcount == 1


async def mark_sent_with_retry(reminder_id, token):
 for attempt in range(1, MARK_SENT_TRIES + 1):
  try:
   owned = with_cursor(mark_sent, reminder_id, token)
  except Exception as exc:
   logger.error(
    "reminder id=%s delivered but could not be marked sent "
    "(try %s/%s): %s",
    reminder_id, attempt, MARK_SENT_TRIES, type(exc).__name__,
   )
   if attempt < MARK_SENT_TRIES:
    await asyncio.sleep(1)
   continue
  UNMARKED.pop(reminder_id, None)
  if not owned:
   logger.warning(
    "reminder id=%s delivered but its claim was no longer ours; "
    "state left unchanged",
    reminder_id,
   )
  return owned
 UNMARKED[reminder_id] = token
 return False


def release_failed(cursor, reminder_id, token, attempts, exc):
 """Release a failed claim. Returns True only if this worker still owned it."""
 permanent = is_permanent_failure(exc) or attempts >= MAX_ATTEMPTS
 if permanent:
  cursor.execute(
   """
   UPDATE reminders
   SET status='failed', claim_token=NULL, claimed_at=NULL
   WHERE id=%s AND claim_token=%s AND status='processing' AND sent=FALSE
   """,
   (reminder_id, token),
  )
  delay = None
 else:
  delay = retry_delay(attempts, exc)
  cursor.execute(
   """
   UPDATE reminders
   SET status='pending', claim_token=NULL, claimed_at=NULL,
    next_attempt_at=NOW() + INTERVAL %s SECOND
   WHERE id=%s AND claim_token=%s AND status='processing' AND sent=FALSE
   """,
   (delay, reminder_id, token),
  )
 if cursor.rowcount != 1:
  logger.warning(
   "reminder id=%s claim no longer ours after failure (%s); "
   "state left unchanged",
   reminder_id, type(exc).__name__,
  )
  return False
 if permanent:
  logger.error(
   "reminder id=%s failed permanently after %s attempt(s): %s",
   reminder_id, attempts, type(exc).__name__,
  )
 else:
  logger.warning(
   "reminder id=%s delivery failed (attempt %s/%s), retry in %ss: %s",
   reminder_id, attempts, MAX_ATTEMPTS, delay, type(exc).__name__,
  )
 return True


async def deliver_reminder(app, row, token):
 """Deliver one claimed reminder. Returns False if the batch should stop."""
 reminder_id, chat_id, user_id, raw_message, attempts = row
 if reminder_id in UNMARKED:
  # Already delivered by this process; only the database update is missing.
  # The row was claimed again (new token), so mark it with the current one.
  UNMARKED[reminder_id] = token
  await mark_sent_with_retry(reminder_id, token)
  return True
 try:
  owned = with_cursor(renew_and_check, reminder_id, token)
 except Exception as exc:
  # Cannot extend the lease, so ownership cannot be guaranteed. Stop sending;
  # unprocessed rows are recovered when their lease expires.
  logger.error(
   "could not renew claim for reminder id=%s, stopping batch: %s",
   reminder_id, type(exc).__name__,
  )
  return False
 if not owned:
  logger.warning(
   "reminder id=%s was claimed by another worker, skipping", reminder_id
  )
  return True
 try:
  reminder = parse_reminder_payload(raw_message, user_id)
  send_kwargs = {
   "chat_id": chat_id,
   "text": (
    f"⏰ Reminder for {requester_mention(reminder['requester'])}\n\n"
    f"{html.escape(reminder['text'])}"
   ),
   "parse_mode": "HTML",
  }
  if reminder["thread_id"]:
   send_kwargs["message_thread_id"] = reminder["thread_id"]
  await asyncio.wait_for(
   app.bot.send_message(**send_kwargs),
   timeout=SEND_TIMEOUT_SECONDS,
  )
 except asyncio.CancelledError:
  raise
 except Exception as exc:
  try:
   with_cursor(release_failed, reminder_id, token, attempts, exc)
  except Exception as db_exc:
   # The claim stays 'processing' and is recovered once its lease expires.
   logger.error(
    "reminder id=%s could not be released after failure: %s",
    reminder_id, type(db_exc).__name__,
   )
  return True
 logger.info("reminder id=%s delivered (attempt %s)", reminder_id, attempts)
 await mark_sent_with_retry(reminder_id, token)
 return True


async def retry_unmarked():
 for reminder_id, token in list(UNMARKED.items()):
  await mark_sent_with_retry(reminder_id, token)


async def reminder_worker(app):
 record_worker_start()
 try:
  while True:
   await retry_unmarked()
   while True:
    try:
     token, rows = with_cursor(claim_due_reminders)
    except Exception as exc:
     record_failure(type(exc).__name__)
     logger.error(
      "failed to claim due reminders (is the reminder delivery "
      "migration applied?): %s",
      type(exc).__name__,
     )
     break
    record_ok()
    stopped = False
    for row in rows:
     if not await deliver_reminder(app, row, token):
      record_failure("lease renewal failed")
      stopped = True
      break
     record_ok()
    if stopped or len(rows) < BATCH_SIZE:
     break
   await asyncio.sleep(POLL_SECONDS)
 except asyncio.CancelledError:
  logger.info("reminder worker stopped")
  raise
 except Exception as exc:
  HEALTH["fatal"] = type(exc).__name__
  logger.error("reminder worker crashed: %s", type(exc).__name__)
  raise
