-- Leave pages out of both views when their latest content check says they are not real content
-- (login, error, blocked, maintenance, ...). Pages with no check yet still count.
CREATE OR REPLACE VIEW v_noncontent_scrapes AS
SELECT lc.scrape_result_id
FROM (
    SELECT DISTINCT ON (cc.scrape_result_id) cc.scrape_result_id, cc.kind
    FROM content_checks cc
    ORDER BY cc.scrape_result_id, cc.created_at DESC, cc.id DESC
) lc
WHERE lc.kind <> 'content';

DROP MATERIALIZED VIEW IF EXISTS mv_latest_sentiment;
DROP MATERIALIZED VIEW IF EXISTS mv_partisan_over_time;

CREATE MATERIALIZED VIEW mv_latest_sentiment AS
WITH classified_obs AS (
    SELECT DISTINCT ON (o.url_id)
        o.url_id, o.scrape_result_id, o.observed_at
    FROM scrape_observations o
    WHERE EXISTS (SELECT 1 FROM v_complete_classifications c WHERE c.scrape_result_id = o.scrape_result_id)
      AND NOT EXISTS (SELECT 1 FROM v_noncontent_scrapes n WHERE n.scrape_result_id = o.scrape_result_id)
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
    lc.max_score AS score, lc.rationale, lc.partisan_quote, lc.label_override,
    COALESCE(d.site_category, 'agency') AS site_category
FROM urls u
LEFT JOIN domains d           ON d.domain = u.domain
JOIN classified_obs co        ON co.url_id = u.id
JOIN scrape_results sr        ON sr.id = co.scrape_result_id
JOIN latest_classification lc ON lc.scrape_result_id = co.scrape_result_id;
CREATE UNIQUE INDEX ON mv_latest_sentiment (url_id);

-- Agency sites only, the population the headline partisan numbers describe.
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
JOIN urls u                       ON u.id = d.url_id
LEFT JOIN domains dm              ON dm.domain = u.domain
JOIN v_complete_classifications c ON c.scrape_result_id = d.scrape_result_id
WHERE COALESCE(dm.site_category, 'agency') = 'agency'
  AND NOT EXISTS (SELECT 1 FROM v_noncontent_scrapes n WHERE n.scrape_result_id = d.scrape_result_id)
GROUP BY d.scrape_date, c.model, c.prompt_version
ORDER BY d.scrape_date, c.model, c.prompt_version;
CREATE UNIQUE INDEX ON mv_partisan_over_time (scrape_date, model, prompt_version);
