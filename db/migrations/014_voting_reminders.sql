-- A reminder to vote that names no party, politician or cause is not partisan. Prompt v3 lists "urging
-- votes" as partisan, so a chunk flagged only for such a reminder is counted as neutral here. The model's
-- own label stays in sentiment_runs. Drop this rule once a prompt version makes the distinction itself.
CREATE OR REPLACE FUNCTION is_voting_reminder(quote text) RETURNS boolean
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT COALESCE(
        length(quote) <= 300
        AND quote ~* ('\m(get out and vote|get out the vote|go vote|remember to vote|don.?t forget to vote'
                      '|make (a|your) plan to (get out and )?vote|haven.?t voted|(today|tomorrow) is election day'
                      '|cast your (vote|ballot)|exercise your right to vote)\M')
        AND quote !~* ('democrat|republican|\mgop\M|radical|\m(left|right).?wing|liberal|conservative'
                       '|president|trump|biden|harris|vance|maga|america first|make america|re-?elect'
                       '|\mvote (for|against|out|them|him|her)\M|senator|congress|\m(act|bill)\M'
                       '|alien|illegal|immigra|fraud|steal|stole|rigged'),
        false)
$$;

CREATE OR REPLACE VIEW v_complete_classifications AS
SELECT
    sn.scrape_result_id,
    sn.model,
    sn.prompt_version,
    bool_or(r.counted)              AS is_partisan,
    MAX(sn.score)                   AS max_score,
    COUNT(*)                        AS chunk_count,
    (ARRAY_AGG(CASE WHEN NOT r.reminder THEN sn.partisan_quote END
               ORDER BY r.counted DESC, sn.score DESC NULLS LAST, sn.chunk_index))[1] AS partisan_quote,
    (ARRAY_AGG(sn.rationale
               ORDER BY r.counted DESC, sn.score DESC NULLS LAST, sn.chunk_index))[1] AS rationale,
    bool_or(sn.label_override)      AS label_override,
    MAX(sn.created_at)              AS last_classified_at
FROM sentiment_runs sn
CROSS JOIN LATERAL (
    SELECT sn.label = 'partisan' AND NOT m.reminder AS counted, m.reminder
    FROM (SELECT sn.label = 'partisan' AND NOT sn.label_override AND is_voting_reminder(sn.partisan_quote)
                 AND NOT EXISTS (
                     SELECT 1 FROM jsonb_array_elements(sn.findings) f
                     WHERE f->>'type' NOT IN ('praise', 'presidential_branding')
                       AND NOT is_voting_reminder(f->>'quote')) AS reminder) m
) r
GROUP BY sn.scrape_result_id, sn.model, sn.prompt_version
HAVING COUNT(*) = MAX(sn.chunk_count);

REFRESH MATERIALIZED VIEW mv_latest_sentiment;
REFRESH MATERIALIZED VIEW mv_partisan_over_time;
