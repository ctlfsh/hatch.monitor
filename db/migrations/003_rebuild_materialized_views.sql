-- Rebuild both dashboard views on scrape_observations (sightings) and complete
-- classifications only. Column names are unchanged for the data.json build.
-- See bugfixes-updates-dec.md §3.2–3.3.
DROP MATERIALIZED VIEW IF EXISTS mv_latest_sentiment;
DROP MATERIALIZED VIEW IF EXISTS mv_partisan_over_time;

CREATE OR REPLACE VIEW v_complete_classifications AS
SELECT
    sn.scrape_result_id,
    sn.model,
    sn.prompt_version,
    bool_or(sn.label = 'partisan')  AS is_partisan,
    MAX(sn.score)                   AS max_score,
    COUNT(*)                        AS chunk_count,
    (ARRAY_AGG(sn.partisan_quote ORDER BY (sn.label = 'partisan') DESC, sn.score DESC NULLS LAST, sn.chunk_index))[1] AS partisan_quote,
    (ARRAY_AGG(sn.rationale      ORDER BY (sn.label = 'partisan') DESC, sn.score DESC NULLS LAST, sn.chunk_index))[1] AS rationale,
    bool_or(sn.label_override)      AS label_override,
    MAX(sn.created_at)              AS last_classified_at
FROM sentiment_runs sn
GROUP BY sn.scrape_result_id, sn.model, sn.prompt_version
HAVING COUNT(*) = MAX(sn.chunk_count);

-- Latest classified sighting per URL (a failed latest attempt no longer drops the URL).
CREATE MATERIALIZED VIEW mv_latest_sentiment AS
WITH classified_obs AS (
    SELECT DISTINCT ON (o.url_id)
        o.url_id, o.scrape_result_id, o.observed_at
    FROM scrape_observations o
    WHERE EXISTS (SELECT 1 FROM v_complete_classifications c WHERE c.scrape_result_id = o.scrape_result_id)
    ORDER BY o.url_id, o.observed_at DESC
),
latest_classification AS (
    SELECT DISTINCT ON (c.scrape_result_id) c.*
    FROM v_complete_classifications c
    ORDER BY c.scrape_result_id, c.last_classified_at DESC
)
SELECT
    u.id AS url_id, u.url, u.domain, u.organization, u.domain_type,
    co.scrape_result_id,
    co.observed_at          AS scraped_at,
    sr.status_code, sr.title,
    lc.model, lc.prompt_version, lc.chunk_count,
    CASE WHEN lc.is_partisan THEN 'partisan' ELSE 'neutral' END AS label,
    lc.max_score AS score, lc.rationale, lc.partisan_quote, lc.label_override
FROM urls u
JOIN classified_obs co        ON co.url_id = u.id
JOIN scrape_results sr        ON sr.id = co.scrape_result_id
JOIN latest_classification lc ON lc.scrape_result_id = co.scrape_result_id;
CREATE UNIQUE INDEX ON mv_latest_sentiment (url_id);

-- Partisan count per cycle-day; one sighting per (url, day), so unchanged pages count every day.
CREATE MATERIALIZED VIEW mv_partisan_over_time AS
WITH daily AS (
    SELECT DISTINCT ON (o.url_id, d.scrape_date)
        d.scrape_date, o.url_id, o.scrape_result_id
    FROM scrape_observations o
    CROSS JOIN LATERAL (
        SELECT (COALESCE(o.cycle_started_at, o.observed_at) AT TIME ZONE 'UTC')::date AS scrape_date
    ) d
    ORDER BY o.url_id, d.scrape_date, o.observed_at DESC
)
SELECT
    d.scrape_date, c.model, c.prompt_version,
    COUNT(*)                                  AS total_classified,
    COUNT(*) FILTER (WHERE c.is_partisan)     AS partisan_count,
    ROUND(100.0 * COUNT(*) FILTER (WHERE c.is_partisan) / NULLIF(COUNT(*), 0), 2) AS partisan_pct
FROM daily d
JOIN v_complete_classifications c ON c.scrape_result_id = d.scrape_result_id
GROUP BY d.scrape_date, c.model, c.prompt_version
ORDER BY d.scrape_date, c.model, c.prompt_version;
CREATE UNIQUE INDEX ON mv_partisan_over_time (scrape_date, model, prompt_version);
