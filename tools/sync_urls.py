import argparse
import csv
import io
import os
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

import psycopg2
import psycopg2.extras
import requests
from dotenv import load_dotenv

CISA_URL = "https://raw.githubusercontent.com/cisagov/dotgov-data/main/current-federal.csv"
MIN_ROW_COUNT = 1000
STALE_DAYS = 7
# A domain missing from the CISA list this many days is treated as deregistered and its URL deactivated.
DEREGISTER_AFTER_DAYS = int(os.environ.get("DEREGISTER_AFTER_DAYS", "3"))
# More than this share of domains vanishing at once looks like a CISA data problem: deactivate nothing.
MAX_DEREGISTER_SHARE = 0.02
# Category for a domain the first time it is inserted; migrations 007 and 011 set the same for existing rows.
# Only 'agency' sites count toward partisan totals. Change one later with
# UPDATE domains SET site_category = '...' WHERE domain = '...'; sync never overwrites it.
INITIAL_CATEGORIES = {
    "obamawhitehouse.gov": "archive",
    "trumpwhitehouse.gov": "archive",
    "bidenwhitehouse.gov": "archive",
    "voa.gov": "news",
}


def load_env():
    env_path = Path(__file__).parent.parent / ".env"
    load_dotenv(env_path)
    url = os.environ.get("DATABASE_URL")
    if not url:
        sys.exit("ERROR: DATABASE_URL not set — copy .env.example to .env and configure it")
    return url


def fetch_cisa_csv():
    try:
        resp = requests.get(CISA_URL, timeout=30)
    except requests.RequestException as e:
        sys.exit(f"ERROR: CISA fetch failed ({e}) — sync aborted, no DB changes made")

    if resp.status_code != 200:
        sys.exit(f"ERROR: CISA fetch failed (HTTP {resp.status_code}) — sync aborted, no DB changes made")

    last_modified = resp.headers.get("Last-Modified")
    if last_modified:
        try:
            lm_dt = datetime.strptime(last_modified, "%a, %d %b %Y %H:%M:%S %Z").replace(tzinfo=timezone.utc)
            age = datetime.now(timezone.utc) - lm_dt
            if age > timedelta(days=STALE_DAYS):
                print(f"WARNING: CISA CSV last modified {lm_dt.date()} — data may be stale", file=sys.stderr)
        except ValueError:
            pass

    rows = list(csv.DictReader(io.StringIO(resp.text)))
    if len(rows) < MIN_ROW_COUNT:
        sys.exit(f"ERROR: CISA returned only {len(rows)} rows — suspiciously low, possible data issue, sync aborted")

    return rows


def filter_rows(rows, domain_type, all_types):
    if all_types:
        return rows
    kept = [r for r in rows if r.get("Domain type", "").strip() == domain_type]
    if len(kept) < MIN_ROW_COUNT:
        sys.exit(f"ERROR: only {len(kept)} rows have the type {domain_type!r}; CISA may have renamed it. Sync aborted")
    return kept


def sync(rows, db_url, dry_run, run_start):
    if dry_run:
        print(f"[dry-run] Would upsert {len(rows)} domains and urls")
        for r in rows:
            domain = r["Domain name"].strip().lower()
            print(f"  domain: {domain}  org: {r.get('Organization name', '').strip()}  type: {r.get('Domain type', '').strip()}")
        return

    conn = psycopg2.connect(db_url)
    try:
        with conn:
            with conn.cursor() as cur:
                domains_upserted = 0
                urls_inserted = 0
                urls_updated = 0
                urls_unchanged = 0

                for r in rows:
                    domain = r["Domain name"].strip().lower()
                    organization = r.get("Organization name", "").strip() or None
                    domain_type = r.get("Domain type", "").strip() or None
                    city = r.get("City", "").strip() or None
                    state = r.get("State", "").strip() or None
                    security_contact = r.get("Security contact email", "").strip() or None

                    cur.execute("""
                        INSERT INTO domains (domain, organization, city, state, domain_type, security_contact,
                                             site_category, first_seen_at, last_seen_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, now(), now())
                        ON CONFLICT (domain) DO UPDATE SET
                            organization     = EXCLUDED.organization,
                            city             = EXCLUDED.city,
                            state            = EXCLUDED.state,
                            domain_type      = EXCLUDED.domain_type,
                            security_contact = EXCLUDED.security_contact,
                            last_seen_at     = now()
                    """, (domain, organization, city, state, domain_type, security_contact,
                          INITIAL_CATEGORIES.get(domain, "agency")))
                    domains_upserted += 1

                    # Never touches `active`, so manual deactivations survive the daily sync.
                    cur.execute("""
                        INSERT INTO urls (domain, url, scrape_interval_hours, active, organization, domain_type)
                        VALUES (%s, %s, 24, true, %s, %s)
                        ON CONFLICT (url) DO UPDATE SET
                            organization = EXCLUDED.organization,
                            domain_type  = EXCLUDED.domain_type,
                            updated_at   = now()
                        WHERE (urls.organization, urls.domain_type)
                              IS DISTINCT FROM (EXCLUDED.organization, EXCLUDED.domain_type)
                        RETURNING (xmax = 0) AS inserted
                    """, (domain, f"https://{domain}", organization, domain_type))

                    outcome = cur.fetchone()
                    if outcome is None:
                        urls_unchanged += 1
                    elif outcome[0]:
                        urls_inserted += 1
                    else:
                        urls_updated += 1

                cur.execute("SELECT COUNT(*) FROM domains WHERE last_seen_at < %s", (run_start,))
                not_seen_row = cur.fetchone()
                not_seen = not_seen_row[0] if not_seen_row else 0

                reactivated, deactivated, skipped = apply_deregistrations(cur, run_start)

        print(f"Domains upserted:  {domains_upserted}")
        print(f"URLs inserted:     {urls_inserted}")
        print(f"URLs updated:      {urls_updated}")
        print(f"URLs unchanged:    {urls_unchanged}")
        if not_seen:
            print(f"WARNING: {not_seen} domain(s) not seen this run (last_seen_at < run start) — possible deregistrations")
        else:
            print("All known domains seen in this CISA pull.")
        for url in reactivated:
            print(f"Reactivated (back on the CISA list): {url}")
        for url in deactivated:
            print(f"Deactivated (off the CISA list for {DEREGISTER_AFTER_DAYS}+ days): {url}")
        if skipped:
            print(f"WARNING: {skipped} URL(s) look deregistered, more than {MAX_DEREGISTER_SHARE:.0%} of domains "
                  "at once — possible CISA data problem, none deactivated")
    finally:
        conn.close()


def apply_deregistrations(cur, run_start) -> tuple[list[str], list[str], int]:
    """Reactivate URLs whose domain is back on the list; deactivate those of domains missing for
    DEREGISTER_AFTER_DAYS. Hand-deactivated URLs (deactivated_reason NULL) are never touched.
    Returns (reactivated, deactivated, skipped_count)."""
    cur.execute("""
        UPDATE urls u SET active = true, deactivated_reason = NULL, updated_at = now()
          FROM domains d
         WHERE d.domain = u.domain AND d.last_seen_at >= %s AND u.deactivated_reason = 'deregistered'
        RETURNING u.url
    """, (run_start,))
    reactivated = sorted(r[0] for r in cur.fetchall())

    cur.execute("""
        SELECT u.url FROM urls u JOIN domains d ON d.domain = u.domain
         WHERE u.active AND d.last_seen_at < now() - make_interval(days => %s)
    """, (DEREGISTER_AFTER_DAYS,))
    candidates = sorted(r[0] for r in cur.fetchall())
    cur.execute("SELECT COUNT(*) FROM domains")
    total_row = cur.fetchone()
    total = total_row[0] if total_row else 0
    if len(candidates) > max(10, MAX_DEREGISTER_SHARE * total):
        return reactivated, [], len(candidates)
    if candidates:
        cur.execute("""
            UPDATE urls SET active = false, deactivated_reason = 'deregistered', updated_at = now()
             WHERE url = ANY(%s)
        """, (candidates,))
    return reactivated, candidates, 0


def main():
    parser = argparse.ArgumentParser(description="Sync CISA federal domain registry into v2 Postgres")
    parser.add_argument("--domain-type", default="Federal - Executive",
                        help='CISA domain type filter (default: "Federal - Executive") — must match exactly, case-sensitive')
    parser.add_argument("--all", dest="all_types", action="store_true",
                        help="Include all CISA domain types (overrides --domain-type)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print planned changes without writing to DB")
    args = parser.parse_args()

    db_url = load_env()
    run_start = datetime.now(timezone.utc)

    print(f"Fetching CISA CSV from {CISA_URL} ...")
    rows = fetch_cisa_csv()
    print(f"Fetched {len(rows)} total rows from CISA")

    filtered = filter_rows(rows, args.domain_type, args.all_types)
    scope = "all types" if args.all_types else f'"{args.domain_type}"'
    print(f"Filtered to {len(filtered)} rows ({scope})")

    sync(filtered, db_url, args.dry_run, run_start)


if __name__ == "__main__":
    main()
