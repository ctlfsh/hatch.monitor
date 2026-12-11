-- What kind of site a domain is. Only 'agency' sites count toward partisan totals:
-- 'archive' = a frozen site of a past administration, 'news' = journalism (partisan framing is
-- coverage, not agency messaging), 'alias' = a duplicate of another domain's content.
-- sync_urls never changes it after the first insert, so manual changes stick.
ALTER TABLE domains ADD COLUMN IF NOT EXISTS site_category TEXT NOT NULL DEFAULT 'agency';

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'domains_site_category_check') THEN
        ALTER TABLE domains ADD CONSTRAINT domains_site_category_check
            CHECK (site_category IN ('agency', 'archive', 'news', 'alias'));
    END IF;
END $$;

UPDATE domains SET site_category = 'archive'
 WHERE domain IN ('obamawhitehouse.gov', 'trumpwhitehouse.gov', 'bidenwhitehouse.gov') AND site_category = 'agency';
UPDATE domains SET site_category = 'news'  WHERE domain = 'voa.gov' AND site_category = 'agency';
UPDATE domains SET site_category = 'alias' WHERE domain IN ('doc.gov', 'internet4all.gov') AND site_category = 'agency';

DROP MATERIALIZED VIEW IF EXISTS mv_latest_sentiment;
DROP MATERIALIZED VIEW IF EXISTS mv_partisan_over_time;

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
GROUP BY d.scrape_date, c.model, c.prompt_version
ORDER BY d.scrape_date, c.model, c.prompt_version;
CREATE UNIQUE INDEX ON mv_partisan_over_time (scrape_date, model, prompt_version);
