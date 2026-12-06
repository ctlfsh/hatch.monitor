-- Guarded: succeeds only after tools/repair_sentiment.py has backfilled or removed legacy sets.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM sentiment_runs WHERE chunk_count IS NULL) THEN
        RAISE EXCEPTION 'sentiment_runs has rows with NULL chunk_count: run tools/repair_sentiment.py first, then re-run migrate.py';
    END IF;
END $$;

ALTER TABLE sentiment_runs ALTER COLUMN chunk_count SET NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'sentiment_runs_chunk_index_check') THEN
        ALTER TABLE sentiment_runs ADD CONSTRAINT sentiment_runs_chunk_index_check
            CHECK (chunk_index >= 0 AND chunk_index < chunk_count);
    END IF;
END $$;
