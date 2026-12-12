-- Many .gov domains are extra addresses for one page (treasury.gov, treas.gov and ustreas.gov all
-- land on home.treasury.gov). Record where each scrape landed, and count distinct pages beside domains.
-- NULL for sightings before this migration: those can only be grouped by identical text.
ALTER TABLE scrape_observations ADD COLUMN IF NOT EXISTS final_url TEXT;

-- Comparable form of an address: no scheme, www., default port, fragment, utm_ parameters or trailing slash.
CREATE OR REPLACE FUNCTION page_key(url TEXT) RETURNS TEXT LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT rtrim(
        regexp_replace(
        regexp_replace(
        regexp_replace(
        regexp_replace(
        regexp_replace(
        regexp_replace(url, '#.*$', ''),
            '^https?://(www\.)?', '', 'i'),
            '^([^/:?]+):(80|443)(?=[/?]|$)', '\1'),
            '&utm_[^&]*', '', 'gi'),
            '\?utm_[^&]*&', '?', 'i'),
            '\?(utm_[^&]*)?$', '', 'i'),
        '/')
$$;

DROP MATERIALIZED VIEW IF EXISTS mv_latest_sentiment;
DROP MATERIALIZED VIEW IF EXISTS mv_partisan_over_time;

-- page_group names the distinct page a row belongs to: rows sharing a final address or identical text
-- get the same one. The repeated MIN passes join chains (A and B share an address, B and C share text).
CREATE MATERIALIZED VIEW mv_latest_sentiment AS
WITH classified_obs AS (
    SELECT DISTINCT ON (o.url_id)
        o.url_id, o.scrape_result_id, o.observed_at, o.final_url
    FROM scrape_observations o
    WHERE EXISTS (SELECT 1 FROM v_complete_classifications c WHERE c.scrape_result_id = o.scrape_result_id)
      AND NOT EXISTS (SELECT 1 FROM v_noncontent_scrapes n WHERE n.scrape_result_id = o.scrape_result_id)
    ORDER BY o.url_id, o.observed_at DESC
),
latest_classification AS (
    SELECT DISTINCT ON (c.scrape_result_id) c.*
    FROM v_complete_classifications c
    ORDER BY c.scrape_result_id, c.last_classified_at DESC
),
g0 AS (
    SELECT co.url_id, sr.text_hash, page_key(COALESCE(co.final_url, u.url)) AS addr
    FROM classified_obs co
    JOIN urls u            ON u.id = co.url_id
    JOIN scrape_results sr ON sr.id = co.scrape_result_id
),
g1 AS (SELECT *, MIN(addr) OVER (PARTITION BY text_hash) AS k FROM g0),
g2 AS (SELECT url_id, text_hash, addr, MIN(k) OVER (PARTITION BY addr) AS k FROM g1),
g3 AS (SELECT url_id, text_hash, addr, MIN(k) OVER (PARTITION BY text_hash) AS k FROM g2),
g4 AS (SELECT url_id, MIN(k) OVER (PARTITION BY addr) AS page_group FROM g3)
SELECT
    u.id AS url_id, u.url, u.domain, u.organization, u.domain_type,
    co.scrape_result_id,
    co.observed_at          AS scraped_at,
    sr.status_code, sr.title,
    lc.model, lc.prompt_version, lc.chunk_count,
    CASE WHEN lc.is_partisan THEN 'partisan' ELSE 'neutral' END AS label,
    lc.max_score AS score, lc.rationale, lc.partisan_quote, lc.label_override,
    COALESCE(d.site_category, 'agency') AS site_category,
    co.final_url, g4.page_group
FROM urls u
LEFT JOIN domains d           ON d.domain = u.domain
JOIN classified_obs co        ON co.url_id = u.id
JOIN g4                       ON g4.url_id = u.id
JOIN scrape_results sr        ON sr.id = co.scrape_result_id
JOIN latest_classification lc ON lc.scrape_result_id = co.scrape_result_id;
CREATE UNIQUE INDEX ON mv_latest_sentiment (url_id);

-- Agency sites only. The headline is distinct_pages / partisan_pages / partisan_pages_pct; the
-- per-domain columns say how many addresses lead to partisan content. A page is partisan if any
-- of its scrapes that day was (copies are scraped hours apart and can differ).
CREATE MATERIALIZED VIEW mv_partisan_over_time AS
WITH daily AS (
    SELECT DISTINCT ON (o.url_id, d.scrape_date)
        d.scrape_date, o.url_id, o.scrape_result_id, o.final_url
    FROM scrape_observations o
    CROSS JOIN LATERAL (
        SELECT (COALESCE(o.cycle_started_at, o.observed_at) AT TIME ZONE 'UTC')::date AS scrape_date
    ) d
    ORDER BY o.url_id, d.scrape_date, o.observed_at DESC
),
g0 AS (
    SELECT d.scrape_date, c.model, c.prompt_version, c.is_partisan, sr.text_hash,
           page_key(COALESCE(d.final_url, u.url)) AS addr
    FROM daily d
    JOIN urls u                       ON u.id = d.url_id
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
