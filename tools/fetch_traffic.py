"""Store daily visits per .gov host from GSA's Digital Analytics Program (DAP) for the public site.

DAP keeps adding to a day for a few days, so a day is stored once it is SETTLE_DAYS old and looks complete.

  docker compose exec scheduler python tools/fetch_traffic.py
  ... fetch_traffic.py --import-cache dap_traffic.json    (the v1 cache: {"dates": {day: {"domains": {...}}}})
"""
import argparse
import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import psycopg2
import psycopg2.extras
import requests
from dotenv import load_dotenv

API = "https://api.gsa.gov/analytics/dap/v2.0.0/reports/site/data"
PAGE_LIMIT = 10000
SETTLE_DAYS = 3
# GSA's shared key allows 50 calls a day per address; this makes one or two.
DEFAULT_KEY = "DEMO_KEY"
OTHER = "(other)"


def fetch_day(day: date, api_key: str) -> dict[str, int]:
    """Visits per host. The API includes both the after and the before date."""
    resp = requests.get(API, params={"after": day.isoformat(), "before": day.isoformat(), "limit": PAGE_LIMIT},
                        headers={"x-api-key": api_key}, timeout=60)
    resp.raise_for_status()
    rows = resp.json()
    if len(rows) >= PAGE_LIMIT:
        raise RuntimeError(f"{day}: more than {PAGE_LIMIT} hosts, the reply was cut off")
    return {r["domain"]: int(r["visits"]) for r in rows if r["date"] == day.isoformat()}


def looks_complete(hosts: int, usual: float | None) -> bool:
    # Weekends list about 20% fewer hosts; a day still filling up lists well under half.
    return hosts > 0 and (usual is None or hosts >= 0.6 * usual)


def store(cur, day: date, visits: dict[str, int]) -> None:
    named = {h: v for h, v in visits.items() if h != OTHER}
    cur.execute("DELETE FROM dap_days WHERE visit_date = %s", (day,))
    cur.execute("INSERT INTO dap_days (visit_date, total) VALUES (%s, %s)", (day, sum(named.values())))
    psycopg2.extras.execute_values(cur, "INSERT INTO dap_visits (visit_date, host, visits) VALUES %s",
                                   [(day, h, v) for h, v in named.items()])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--import-cache", type=Path, help="Load v1's dap_traffic.json instead of calling the API")
    args = parser.parse_args()

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    url = os.environ.get("DATABASE_URL")
    if not url:
        sys.exit("ERROR: DATABASE_URL not set")
    conn = psycopg2.connect(url)
    try:
        with conn.cursor() as cur:
            if args.import_cache:
                days = json.loads(args.import_cache.read_text(encoding="utf-8"))["dates"]
                for day, data in days.items():
                    store(cur, date.fromisoformat(day), data["domains"])
                conn.commit()
                print(f"Imported {len(days)} days")
                return

            cur.execute("SELECT min((COALESCE(cycle_started_at, observed_at) AT TIME ZONE 'UTC')::date) "
                        "FROM scrape_observations")
            row = cur.fetchone()
            if row is None or row[0] is None:
                return
            cur.execute("SELECT visit_date FROM dap_days")
            stored = {r[0] for r in cur.fetchall()}
            cur.execute("SELECT avg(n) FROM (SELECT count(*) AS n FROM dap_visits GROUP BY visit_date "
                        "ORDER BY visit_date DESC LIMIT 14) t")
            avg = cur.fetchone()
            usual = float(avg[0]) if avg and avg[0] is not None else None

            day, last = row[0], datetime.now(timezone.utc).date() - timedelta(days=SETTLE_DAYS)
            while day <= last:
                if day not in stored:
                    visits = fetch_day(day, os.environ.get("DAP_API_KEY") or DEFAULT_KEY)
                    if looks_complete(len(visits), usual):
                        store(cur, day, visits)
                        conn.commit()
                        print(f"{day}: {len(visits)} hosts")
                    else:
                        print(f"{day}: {len(visits)} hosts, incomplete; will try again next run")
                    time.sleep(1)
                day += timedelta(days=1)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
