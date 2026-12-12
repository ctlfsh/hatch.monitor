-- When the end-of-cycle notifications were sent, so a scheduler restart doesn't send them twice.
-- Compared with cycle_started_at: older than that means the current cycle is not reported yet.
ALTER TABLE cycle_state ADD COLUMN IF NOT EXISTS reported_at TIMESTAMPTZ;
