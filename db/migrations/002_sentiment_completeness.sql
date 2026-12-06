-- Classification completeness: every row records how many chunks its set has, so a set
-- is complete iff COUNT(*) = chunk_count. Nullable until tools/repair_sentiment.py runs (004).
ALTER TABLE sentiment_runs ADD COLUMN IF NOT EXISTS chunk_count INTEGER;

CREATE TABLE IF NOT EXISTS sentiment_failures (
    scrape_result_id INTEGER     NOT NULL REFERENCES scrape_results(id),
    model            TEXT        NOT NULL,
    prompt_version   TEXT        NOT NULL,
    attempts         INTEGER     NOT NULL DEFAULT 0,
    last_error       TEXT,
    last_attempt_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (scrape_result_id, model, prompt_version)
);

-- 'unknown' (parse-failure) rows can never form a complete set: drop the whole set for any
-- scrape that has one, so it is reclassified from scratch.
DELETE FROM sentiment_runs sn
USING (SELECT DISTINCT scrape_result_id, model, prompt_version
         FROM sentiment_runs WHERE label NOT IN ('partisan', 'neutral') OR label IS NULL) bad
WHERE sn.scrape_result_id = bad.scrape_result_id
  AND sn.model = bad.model AND sn.prompt_version = bad.prompt_version;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'sentiment_runs_label_check') THEN
        ALTER TABLE sentiment_runs
            ADD CONSTRAINT sentiment_runs_label_check CHECK (label IN ('partisan', 'neutral'));
    END IF;
END $$;
