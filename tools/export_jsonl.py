import argparse
import json
import os
import sys
from pathlib import Path

import psycopg2
import psycopg2.extras
from dotenv import load_dotenv

QUERY = """
SELECT
    u.url, u.domain, u.organization, u.domain_type,
    COALESCE(d.site_category, 'agency') AS site_category,
    o.observed_at  AS scraped_at,
    o.cycle_started_at,
    o.final_url,
    sr.status_code, sr.title, sr.text, sr.word_count,
    c.model, c.prompt_version, c.chunk_count,
    CASE WHEN c.is_partisan THEN 'partisan' ELSE 'neutral' END AS label,
    c.max_score AS score, c.rationale, c.partisan_quote,
    (SELECT jsonb_agg(DISTINCT f)
       FROM sentiment_runs sn, jsonb_array_elements(sn.findings) f
      WHERE sn.scrape_result_id = sr.id AND sn.model = c.model
        AND sn.prompt_version = c.prompt_version) AS findings
FROM scrape_observations o
JOIN scrape_results sr               ON sr.id = o.scrape_result_id
JOIN urls u                          ON u.id = o.url_id
LEFT JOIN domains d                  ON d.domain = u.domain
JOIN v_complete_classifications c    ON c.scrape_result_id = sr.id AND c.model = %(model)s
WHERE o.observed_at >= %(from_dt)s::date
  AND o.observed_at <  %(to_dt)s::date + 1
  AND (%(prompt_version)s::text IS NULL OR c.prompt_version = %(prompt_version)s::text)
ORDER BY u.url, o.observed_at
"""


def load_env():
    env_path = Path(__file__).parent.parent / ".env"
    load_dotenv(env_path)
    url = os.environ.get("DATABASE_URL")
    if not url:
        sys.exit("ERROR: DATABASE_URL not set — copy .env.example to .env and configure it")
    return url


def main():
    parser = argparse.ArgumentParser(description="Export scrape + sentiment data as JSONL")
    parser.add_argument("--model", required=True, help="LLM model name (e.g. google/gemma-4-31b-it)")
    parser.add_argument("--from", dest="from_dt", required=True, help="Start date inclusive (YYYY-MM-DD)")
    parser.add_argument("--to",   dest="to_dt",   required=True, help="End date inclusive (YYYY-MM-DD)")
    parser.add_argument("--prompt-version", default=None, help="Only this prompt version (default: all)")
    parser.add_argument("--out",  default="-", help="Output file path (default: stdout)")
    args = parser.parse_args()

    db_url = load_env()
    conn = psycopg2.connect(db_url)

    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(QUERY, {
                "model":          args.model,
                "from_dt":        args.from_dt,
                "to_dt":          args.to_dt,
                "prompt_version": args.prompt_version,
            })
            rows = cur.fetchall()
    finally:
        conn.close()

    out = open(args.out, "w", encoding="utf-8") if args.out != "-" else sys.stdout
    try:
        for row in rows:
            record = dict(row)
            # Convert datetime to ISO string for JSON serialisation
            for key in ("scraped_at", "cycle_started_at"):
                if record.get(key):
                    record[key] = record[key].isoformat()
            # Nest sentiment under sentiment_llm key to match v1 format
            record["sentiment_llm"] = {
                "label":          record.pop("label"),
                "score":          float(record.pop("score") or 0),
                "rationale":      record.pop("rationale"),
                "partisan_quote": record.pop("partisan_quote"),
                "model":          record.pop("model"),
                "prompt_version": record.pop("prompt_version"),
                "chunk_count":    record.pop("chunk_count"),
                "findings":       record.pop("findings"),
            }
            out.write(json.dumps(record, ensure_ascii=False) + "\n")
    finally:
        if args.out != "-":
            out.close()

    print(f"Exported {len(rows)} record(s)", file=sys.stderr)


if __name__ == "__main__":
    main()
