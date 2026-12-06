"""Apply pending SQL migrations from db/migrations/ in order.

Usage:
  docker compose --profile tools run --rm tools python tools/migrate.py            # apply
  docker compose --profile tools run --rm tools python tools/migrate.py --status   # list only
"""
import argparse
import os
import sys
from pathlib import Path

import psycopg2
from dotenv import load_dotenv

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "db" / "migrations"


def connect():
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    url = os.environ.get("DATABASE_URL")
    if not url:
        sys.exit("ERROR: DATABASE_URL not set")
    return psycopg2.connect(url)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true", help="show applied/pending, change nothing")
    args = ap.parse_args()

    files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    if not files:
        sys.exit(f"ERROR: no migrations found in {MIGRATIONS_DIR} (is ./db mounted?)")

    conn = connect()
    with conn, conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version    TEXT PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )""")
        cur.execute("SELECT version FROM schema_migrations")
        applied = {r[0] for r in cur.fetchall()}

    pending = [f for f in files if f.stem not in applied]
    for f in files:
        print(f"  {'applied' if f.stem in applied else 'PENDING'}  {f.stem}")
    if args.status or not pending:
        print("Nothing to do." if not pending else f"{len(pending)} pending.")
        conn.close()
        return

    for f in pending:
        print(f"Applying {f.stem} ...", flush=True)
        try:
            with conn, conn.cursor() as cur:
                cur.execute(f.read_text())
                cur.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (f.stem,))
        except Exception as e:
            conn.close()
            sys.exit(f"FAILED {f.stem}: {e}\n(transaction rolled back; earlier migrations stay applied)")
        print(f"  ok {f.stem}")
    conn.close()


if __name__ == "__main__":
    main()
