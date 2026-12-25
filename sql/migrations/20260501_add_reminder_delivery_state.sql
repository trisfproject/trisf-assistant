-- Reminder delivery state for atomic claiming, retries and stale-claim recovery.
-- Required by app/scheduler.py. Apply manually BEFORE deploying the new bot.
--
-- Non-destructive: only adds columns and an index. Existing rows keep their
-- data; they become status='pending' with attempts=0, and the scheduler always
-- filters on sent=FALSE, so reminders already sent are never re-delivered.
-- Not idempotent: running it twice fails with "Duplicate column name" and
-- changes nothing the second time.
--
-- status values: pending (waiting / retry scheduled), processing (claimed),
--                sent (delivered), failed (gave up, kept for inspection).

ALTER TABLE reminders
 ADD COLUMN status VARCHAR(16) NOT NULL DEFAULT 'pending',
 ADD COLUMN attempts INT NOT NULL DEFAULT 0,
 ADD COLUMN next_attempt_at DATETIME NULL,
 ADD COLUMN claimed_at DATETIME NULL,
 ADD COLUMN claim_token VARCHAR(32) NULL,
 ADD INDEX idx_reminders_due (sent, status, remind_at);

-- Rollback (only after stopping the new bot version / deploying the old one):
-- ALTER TABLE reminders
--  DROP INDEX idx_reminders_due,
--  DROP COLUMN claim_token,
--  DROP COLUMN claimed_at,
--  DROP COLUMN next_attempt_at,
--  DROP COLUMN attempts,
--  DROP COLUMN status;
