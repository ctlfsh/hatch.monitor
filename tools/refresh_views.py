"""Refresh the dashboard materialized views (no read lock: both have unique indexes).

  docker compose run --rm scheduler python tools/refresh_views.py
"""
import os
import sys
import time
from pathlib import Path

import psycopg2
from dotenv import load_dotenv

VIEWS = ("mv_latest_sentiment", "mv_partisan_over_time")


def main():
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    url = os.environ.get("DATABASE_URL")
    if not url:
        sys.exit("ERROR: DATABASE_URL not set")
    conn = psycopg2.connect(url)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            for view in VIEWS:
                t0 = time.time()
                cur.execute(f"REFRESH MATERIALIZED VIEW CONCURRENTLY {view}")
                print(f"refreshed {view} in {time.time() - t0:.1f}s", flush=True)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
