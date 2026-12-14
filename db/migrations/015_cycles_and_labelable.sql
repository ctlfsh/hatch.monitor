-- One row per cycle. cycle_state only remembers the current one, so a cycle that was cut short could
-- not be told from a full day once the next had started.
-- complete: NULL while running, false if it ended with addresses still waiting.
CREATE TABLE IF NOT EXISTS cycles (
    cycle_started_at TIMESTAMPTZ PRIMARY KEY,
    started_by       TEXT NOT NULL DEFAULT 'scheduler',
    finished_at      TIMESTAMPTZ,
    complete         BOOLEAN
);
INSERT INTO cycles (cycle_started_at, finished_at, complete)
SELECT o.cycle_started_at, max(o.observed_at), true
FROM scrape_observations o
WHERE o.cycle_started_at IS NOT NULL
GROUP BY o.cycle_started_at
ON CONFLICT DO NOTHING;
UPDATE cycles c
SET started_by = s.cycle_started_by,
    finished_at = CASE WHEN s.reported_at >= s.cycle_started_at THEN s.reported_at END,
    complete = CASE WHEN s.reported_at >= s.cycle_started_at THEN true END
FROM cycle_state s WHERE c.cycle_started_at = s.cycle_started_at;

-- Scrapes that should get a label. The coordinator hands these out, and build_site.py leaves out a day
-- while too many of them are still waiting. Short pages count only if they mention a shutdown.
CREATE OR REPLACE VIEW v_labelable_scrapes AS
SELECT sr.id AS scrape_result_id
FROM scrape_results sr
WHERE sr.text_hash IS NOT NULL
  AND sr.status_code BETWEEN 200 AND 399
  AND (sr.word_count >= 50
       OR sr.text ~* ('lapse (in|of) (federal |government )?(appropriations|funding)|funding lapse'
                      '|\y(government|schumer|democrat\w*|republican\w*) shutdown'
                      '|shut(ting)? ?down the (federal )?government'))
  AND NOT EXISTS (SELECT 1 FROM v_noncontent_scrapes n WHERE n.scrape_result_id = sr.id);

-- A landing address is known from December 13, 2026. Earlier sightings use the first one recorded later,
-- so that every day counts pages the same way.
CREATE OR REPLACE VIEW v_first_landing AS
SELECT DISTINCT ON (url_id) url_id, final_url
FROM scrape_observations
WHERE final_url IS NOT NULL
ORDER BY url_id, observed_at;

-- As in 010, plus the landing address above, and without cycles that were cut short.
DROP MATERIALIZED VIEW IF EXISTS mv_partisan_over_time;
CREATE MATERIALIZED VIEW mv_partisan_over_time AS
WITH daily AS (
    SELECT DISTINCT ON (o.url_id, d.scrape_date)
        d.scrape_date, o.url_id, o.scrape_result_id, o.final_url
    FROM scrape_observations o
    CROSS JOIN LATERAL (
        SELECT (COALESCE(o.cycle_started_at, o.observed_at) AT TIME ZONE 'UTC')::date AS scrape_date
    ) d
    WHERE NOT EXISTS (SELECT 1 FROM cycles c
                      WHERE c.cycle_started_at = o.cycle_started_at AND NOT c.complete)
    ORDER BY o.url_id, d.scrape_date, o.observed_at DESC
),
g0 AS (
    SELECT d.scrape_date, c.model, c.prompt_version, c.is_partisan, sr.text_hash,
           page_key(COALESCE(d.final_url, fl.final_url, u.url)) AS addr
    FROM daily d
    JOIN urls u                       ON u.id = d.url_id
    LEFT JOIN v_first_landing fl      ON fl.url_id = d.url_id
    LEFT JOIN domains dm              ON dm.domain = u.domain
    JOIN scrape_results sr            ON sr.id = d.scrape_result_id
    JOIN v_complete_classifications c ON c.scrape_result_id = d.scrape_result_id
    WHERE COALESCE(dm.site_category, 'agency') = 'agency'
      AND NOT EXISTS (SELECT 1 FROM v_noncontent_scrapes n WHERE n.scrape_result_id = d.scrape_result_id)
),
g1 AS (SELECT *, MIN(addr) OVER (PARTITION BY scrape_date, model, prompt_version, text_hash) AS k1 FROM g0),
g2 AS (SELECT *, MIN(k1) OVER (PARTITION BY scrape_date, model, prompt_version, addr) AS k2 FROM g1),
g3 AS (SELECT *, MIN(k2) OVER (PARTITION BY scrape_date, model, prompt_version, text_hash) AS k3 FROM g2),
g4 AS (SELECT *, MIN(k3) OVER (PARTITION BY scrape_date, model, prompt_version, addr) AS page_group FROM g3)
SELECT
    scrape_date, model, prompt_version,
    COUNT(*)                                AS total_classified,
    COUNT(*) FILTER (WHERE is_partisan)     AS partisan_count,
    ROUND(100.0 * COUNT(*) FILTER (WHERE is_partisan) / NULLIF(COUNT(*), 0), 2) AS partisan_pct,
    COUNT(DISTINCT page_group)                                AS distinct_pages,
    COUNT(DISTINCT page_group) FILTER (WHERE is_partisan)     AS partisan_pages,
    ROUND(100.0 * COUNT(DISTINCT page_group) FILTER (WHERE is_partisan)
          / NULLIF(COUNT(DISTINCT page_group), 0), 2)         AS partisan_pages_pct
FROM g4
GROUP BY scrape_date, model, prompt_version
ORDER BY scrape_date, model, prompt_version;
CREATE UNIQUE INDEX ON mv_partisan_over_time (scrape_date, model, prompt_version);
