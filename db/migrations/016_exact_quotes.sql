-- A few flagged quotes were not copied exactly from the page. Use the chunk's first flagged phrase that is
-- not praise: those were already checked against the text. The worker now does the same before storing.
CREATE OR REPLACE FUNCTION quote_key(s TEXT) RETURNS TEXT LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT lower(translate(btrim(regexp_replace(s, '\s+', ' ', 'g')), '‘’“”', $q$''""$q$))
$$;

UPDATE sentiment_runs sn
SET partisan_quote = (
    SELECT f.value->>'quote' FROM jsonb_array_elements(sn.findings) WITH ORDINALITY f(value, n)
    WHERE f.value->>'type' NOT IN ('praise', 'presidential_branding') ORDER BY f.n LIMIT 1)
FROM scrape_results sr
WHERE sr.id = sn.scrape_result_id AND sn.label = 'partisan'
  AND jsonb_typeof(sn.findings) = 'array'
  AND EXISTS (SELECT 1 FROM jsonb_array_elements(sn.findings) f
              WHERE f->>'type' NOT IN ('praise', 'presidential_branding'))
  AND position(quote_key(sn.partisan_quote) IN quote_key(sr.text)) = 0;

REFRESH MATERIALIZED VIEW mv_latest_sentiment;
