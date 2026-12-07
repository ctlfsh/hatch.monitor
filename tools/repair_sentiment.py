"""Backfill sentiment_runs.chunk_count; delete incomplete legacy classification sets.

Run once after migrations 001–003, before 004:
  docker compose --profile tools run --rm tools python tools/repair_sentiment.py --dry-run
  docker compose --profile tools run --rm tools python tools/repair_sentiment.py
"""
import argparse
import os
import sys
from pathlib import Path

import psycopg2
from dotenv import load_dotenv

CHUNK_CHARS = int(os.environ.get("LLM_CHUNK_CHARS", 4000))


# MUST stay identical to sentiment-worker/llm.py:chunk_text (enforced by sentiment-worker/tests/test_chunk_parity.py)
def chunk_text(text: str, chunk_chars: int = 4000) -> list[str]:
    """Split text into chunks of at most chunk_chars, splitting on whitespace boundaries."""
    if not text:
        return []
    chunks = []
    while len(text) > chunk_chars:
        split_at = text.rfind(" ", 0, chunk_chars)
        if split_at == -1:
            split_at = chunk_chars
        chunk = text[:split_at].strip()
        if chunk:
            chunks.append(chunk)
        text = text[split_at:].strip()
    if text:
        chunks.append(text)
    return chunks


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    url = os.environ.get("DATABASE_URL")
    if not url:
        sys.exit("ERROR: DATABASE_URL not set")
    conn = psycopg2.connect(url)

    with conn, conn.cursor() as cur:
        cur.execute("""
            SELECT sn.scrape_result_id, sn.model, sn.prompt_version,
                   array_agg(sn.chunk_index ORDER BY sn.chunk_index), sr.text
            FROM sentiment_runs sn JOIN scrape_results sr ON sr.id = sn.scrape_result_id
            WHERE sn.chunk_count IS NULL
            GROUP BY sn.scrape_result_id, sn.model, sn.prompt_version, sr.text""")
        complete: list[tuple[int, str, str, int]] = []
        incomplete: list[tuple[int, str, str, int, list[int]]] = []
        for sid, model, pv, idx, text in cur.fetchall():
            expected = len(chunk_text(text or "", CHUNK_CHARS))
            if idx == list(range(expected)):
                complete.append((sid, model, pv, expected))
            else:
                incomplete.append((sid, model, pv, expected, idx))

        print(f"chunk_chars={CHUNK_CHARS}  complete sets: {len(complete)}   "
              f"incomplete sets (to delete & reclassify): {len(incomplete)}")
        for sid, model, pv, expected, idx in incomplete[:20]:
            print(f"  scrape_result_id={sid} model={model} prompt={pv} have={idx} expected={expected}")
        if args.dry_run:
            conn.rollback()
            print("dry run: no changes")
            return

        for sid, model, pv, expected in complete:
            cur.execute("""UPDATE sentiment_runs SET chunk_count = %s
                           WHERE scrape_result_id = %s AND model = %s AND prompt_version = %s""",
                        (expected, sid, model, pv))
        for sid, model, pv, _, _ in incomplete:
            cur.execute("""DELETE FROM sentiment_runs
                           WHERE scrape_result_id = %s AND model = %s AND prompt_version = %s""",
                        (sid, model, pv))
    conn.close()
    print("done")


if __name__ == "__main__":
    main()
