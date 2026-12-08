-- Every promotional or partisan phrase in a chunk, with its type: [{"quote": ..., "type": ...}].
-- NULL for prompts that don't produce findings (v1, v2).
ALTER TABLE sentiment_runs ADD COLUMN IF NOT EXISTS findings JSONB;
