-- One row per (scrape_result, model, check_version): what kind of page the scrape captured.
-- Sentiment skips scrapes whose latest check is not 'content'.
CREATE TABLE IF NOT EXISTS content_checks (
    id               SERIAL PRIMARY KEY,
    scrape_result_id INTEGER     NOT NULL REFERENCES scrape_results(id),
    model            TEXT        NOT NULL,
    check_version    TEXT        NOT NULL,
    kind             TEXT        NOT NULL,
    reason           TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (scrape_result_id, model, check_version)
);
CREATE INDEX IF NOT EXISTS idx_content_checks_scrape ON content_checks (scrape_result_id, created_at DESC);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'content_checks_kind_check') THEN
        ALTER TABLE content_checks ADD CONSTRAINT content_checks_kind_check CHECK (kind IN
            ('content', 'blocked', 'error', 'maintenance', 'login', 'archived', 'placeholder', 'empty'));
    END IF;
END $$;
