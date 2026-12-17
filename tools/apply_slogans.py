"""Copy stored labels to the version that also counts the slogan list (slogans.py), without asking the model.

Run before and after turning SLOGANS_VERSION on, so every earlier day is counted the same way and the model does
not read those pages again. Safe to repeat: sets already copied are skipped.

  docker compose exec scheduler python tools/apply_slogans.py v3+think+x5 --dry-run
"""
import argparse
import json
import os
import sys

import psycopg2.extras

from cycle_report import connect
from repair_sentiment import chunk_text
from slogans import SUFFIX, ChunkLabel, slogan_hits, with_slogans

CHUNK_CHARS = int(os.environ.get("LLM_CHUNK_CHARS", 4000))

TODO = """
SELECT c.scrape_result_id, c.model, c.chunk_count, sr.text, u.domain
FROM v_complete_classifications c
JOIN scrape_results sr ON sr.id = c.scrape_result_id
JOIN urls u            ON u.id = sr.url_id
WHERE c.prompt_version = %(base)s
  AND NOT EXISTS (SELECT 1 FROM sentiment_runs t
                  WHERE t.scrape_result_id = c.scrape_result_id AND t.model = c.model
                    AND t.prompt_version = %(target)s)
ORDER BY c.scrape_result_id
"""

CHUNKS = """
SELECT id, label, score::float8 AS score, rationale, partisan_quote, findings, label_override
FROM sentiment_runs
WHERE scrape_result_id = %s AND model = %s AND prompt_version = %s
ORDER BY chunk_index
"""

# The time of the original label is kept, so reports still know which cycle it belongs to. The added microsecond
# makes the copy the newer of the two wherever the latest label wins.
COPY = """
INSERT INTO sentiment_runs (scrape_result_id, model, prompt_version, chunk_index, chunk_count, label, score,
                            rationale, partisan_quote, label_override, findings, created_at)
SELECT scrape_result_id, model, %(target)s, chunk_index, chunk_count, %(label)s, %(score)s,
       %(rationale)s, %(partisan_quote)s, label_override, %(findings)s::jsonb, created_at + interval '1 microsecond'
FROM sentiment_runs WHERE id = %(id)s
ON CONFLICT (scrape_result_id, model, prompt_version, chunk_index) DO NOTHING
"""


def apply(conn, base: str, dry_run: bool) -> tuple[int, list[str], int]:
    """(label sets copied, domains that became partisan, sets skipped because their chunks don't match the text)"""
    target = base + SUFFIX
    turned: set[str] = set()
    copied = skipped = 0
    with conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(TODO, {"base": base, "target": target})
        for page in cur.fetchall():
            chunks = chunk_text(page["text"] or "", CHUNK_CHARS)
            if len(chunks) != page["chunk_count"]:
                skipped += 1
                continue
            cur.execute(CHUNKS, (page["scrape_result_id"], page["model"], base))
            rows = cur.fetchall()
            before = any(r["label"] == "partisan" for r in rows)
            after = False
            for row, hits in zip(rows, slogan_hits(chunks), strict=True):
                old = ChunkLabel(label=row["label"], score=row["score"], rationale=row["rationale"] or "",
                                 partisan_quote=row["partisan_quote"], findings=row["findings"])
                new = old if row["label_override"] else with_slogans(old, hits)
                after = after or new["label"] == "partisan"
                if not dry_run:
                    findings = new["findings"]
                    cur.execute(COPY, {**new, "id": row["id"], "target": target,
                                       "findings": None if findings is None else json.dumps(findings, ensure_ascii=False)})
            copied += 1
            if after and not before:
                turned.add(page["domain"])
    return copied, sorted(turned), skipped


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("base", help="prompt version to copy from, e.g. v3+think+x5")
    parser.add_argument("--dry-run", action="store_true", help="Count what would change; write nothing")
    args = parser.parse_args()
    if args.base.endswith(SUFFIX):
        sys.exit(f"ERROR: {args.base} already counts the slogan list")

    conn = connect()
    try:
        copied, turned, skipped = apply(conn, args.base, args.dry_run)
    finally:
        conn.close()
    print(f"{'Would copy' if args.dry_run else 'Copied'} {copied} pages to {args.base + SUFFIX}; "
          f"{skipped} skipped (chunks don't match the text)")
    print(f"Partisan in some version only because of a slogan: {len(turned)} domains: {', '.join(turned)}")


if __name__ == "__main__":
    main()
