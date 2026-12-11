-- Why a URL was deactivated. 'deregistered' = sync_urls turned it off because its domain left the
-- CISA list, and turns it back on if the domain returns. NULL with active = false = turned off by hand,
-- which sync never undoes.
ALTER TABLE urls ADD COLUMN IF NOT EXISTS deactivated_reason TEXT;
