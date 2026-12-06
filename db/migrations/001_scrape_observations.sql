-- One row per successful sighting of a page. scrape_results stays the content table
-- (one row per distinct (url, text) plus error rows). See bugfixes-updates-dec.md §3.1.
CREATE TABLE IF NOT EXISTS scrape_observations (
    id               BIGSERIAL PRIMARY KEY,
    url_id           INTEGER     NOT NULL REFERENCES urls(id),
    scrape_result_id INTEGER     NOT NULL REFERENCES scrape_results(id),
    observed_at      TIMESTAMPTZ NOT NULL,
    cycle_started_at TIMESTAMPTZ,
    scraped_by       TEXT,
    status_code      INTEGER,
    warning          TEXT
);
CREATE INDEX IF NOT EXISTS idx_obs_url_observed ON scrape_observations (url_id, observed_at DESC);
CREATE INDEX IF NOT EXISTS idx_obs_cycle        ON scrape_observations (cycle_started_at);
CREATE INDEX IF NOT EXISTS idx_obs_scrape       ON scrape_observations (scrape_result_id);

CREATE INDEX IF NOT EXISTS idx_scrape_results_cycle_err
    ON scrape_results (cycle_started_at) WHERE text_hash IS NULL;

-- Backfill: one observation per existing success row (the only sighting still known).
INSERT INTO scrape_observations (url_id, scrape_result_id, observed_at, cycle_started_at, scraped_by, status_code)
SELECT sr.url_id, sr.id, sr.scraped_at, sr.cycle_started_at, sr.scraped_by, sr.status_code
FROM scrape_results sr
WHERE sr.text_hash IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM scrape_observations o WHERE o.scrape_result_id = sr.id);
