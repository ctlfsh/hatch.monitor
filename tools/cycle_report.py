"""Notify what changed in the current scrape cycle: pages that turned partisan or stopped, new
shutdown notices, and a daily summary. Run by the scheduler once a cycle is classified.

  docker compose exec scheduler python tools/cycle_report.py --dry-run
"""
import argparse
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TypedDict

import psycopg2
import psycopg2.extras
import requests
from dotenv import load_dotenv

from notify import Priority, notify
from pages import main_domain, page_groups

ALERT_FAILED_PCT = float(os.environ.get("ALERT_FAILED_PCT", 40))
ALERT_NEW_FAILURES = int(os.environ.get("ALERT_NEW_FAILURES", 25))
ALERT_NEW_BLOCKED = int(os.environ.get("ALERT_NEW_BLOCKED", 3))
ALERT_UNCLASSIFIED = int(os.environ.get("ALERT_UNCLASSIFIED", 200))
BIG_SHIFT_PAGES = 5
SHUTDOWN_PAGES = 3
MAX_LISTED = 8
QUOTE_CHARS = 160
# The model sometimes straightens the quotation marks of what it quotes.
STRAIGHT_QUOTES = str.maketrans("‘’“”", "''\"\"")

# Narrower than SHUTDOWN_NOTICE in sentiment-worker/llm.py: a bare "government shutdown" also turns up
# in history exhibits and news, so here it must explain something or name who is blamed.
SHUTDOWN = re.compile(
    r"lapse (in|of) (federal |government )?(appropriations|funding)|funding lapse"
    r"|(due to|because of|during|result of) (the |a |this )?((current|ongoing|partial|federal) )*(government )?shutdown"
    r"|\b(schumer|democrat\w*|republican\w*|radical left)(-led)?['’]? (government )?shutdown"
    r"|shut(ting)? ?down the (federal |united states |u\.?s\.? )?government",
    re.IGNORECASE)

# Each agency URL's result in the cycle next to its last result before the cycle, same prompt version.
ROWS = """
WITH target AS (
    SELECT model, prompt_version FROM sentiment_runs ORDER BY created_at DESC, id DESC LIMIT 1
),
seen AS (
    SELECT o.url_id, o.scrape_result_id, o.observed_at, o.final_url,
           o.cycle_started_at = %(cycle)s AS is_current, c.is_partisan, c.partisan_quote, c.last_classified_at
    FROM scrape_observations o
    JOIN v_complete_classifications c ON c.scrape_result_id = o.scrape_result_id
    JOIN target t ON t.model = c.model AND t.prompt_version = c.prompt_version
    WHERE o.cycle_started_at <= %(cycle)s
      AND NOT EXISTS (SELECT 1 FROM v_noncontent_scrapes n WHERE n.scrape_result_id = o.scrape_result_id)
),
-- When the cycle before this one was reported. Without labels of this prompt version by then, nothing was.
-- MATERIALIZED: otherwise Postgres works it out again for every earlier sighting, which takes minutes.
last_report AS MATERIALIZED (
    SELECT max(finished_at) AS at FROM cycles, target t
    WHERE cycle_started_at < %(cycle)s
      AND finished_at > (SELECT min(sn.created_at) FROM sentiment_runs sn
                         WHERE sn.model = t.model AND sn.prompt_version = t.prompt_version)
),
cur AS (SELECT DISTINCT ON (url_id) * FROM seen WHERE is_current ORDER BY url_id, observed_at DESC),
-- A label that came after that report was never compared, so the one before it still counts as the last known.
prev AS (
    SELECT DISTINCT ON (url_id) seen.* FROM seen, last_report
    WHERE NOT is_current AND (last_report.at IS NULL OR last_classified_at <= last_report.at)
    ORDER BY url_id, observed_at DESC
)
SELECT u.domain, page_key(COALESCE(cur.final_url, u.url)) AS addr, sr.text_hash, sr.text,
       cur.is_partisan AS partisan, cur.partisan_quote AS quote,
       prev.is_partisan AS prev_partisan, prev.partisan_quote AS prev_quote, psr.text AS prev_text
FROM cur
JOIN urls u                    ON u.id = cur.url_id
LEFT JOIN domains d            ON d.domain = u.domain
JOIN scrape_results sr         ON sr.id = cur.scrape_result_id
LEFT JOIN prev                 ON prev.url_id = cur.url_id
LEFT JOIN scrape_results psr   ON psr.id = prev.scrape_result_id
WHERE COALESCE(d.site_category, 'agency') = 'agency'
ORDER BY u.domain
"""

RATES = """
SELECT partisan_pages, distinct_pages, partisan_pages_pct, partisan_count, total_classified, partisan_pct
FROM mv_partisan_over_time
WHERE scrape_date <= (%(cycle)s AT TIME ZONE 'UTC')::date
  AND (model, prompt_version) = (SELECT model, prompt_version FROM sentiment_runs
                                 ORDER BY created_at DESC, id DESC LIMIT 1)
ORDER BY scrape_date DESC LIMIT 2
"""


class Row(TypedDict):
    domain: str
    addr: str
    text_hash: str
    text: str
    partisan: bool
    quote: str | None
    prev_partisan: bool | None
    prev_quote: str | None
    prev_text: str | None


class Rate(TypedDict):
    partisan_pages: int
    distinct_pages: int
    partisan_pages_pct: float
    partisan_count: int
    total_classified: int
    partisan_pct: float


class CycleStatus(TypedDict):
    this_run: dict[str, int]
    sentiment_runs: dict[str, int]
    sentiment_failing: int
    newly_blocked_domains: list[str]


@dataclass
class Change:
    domain: str
    others: int
    quote: str
    borderline: bool


@dataclass
class Changes:
    started: list[Change]
    stopped: list[Change]
    newly_loading: list[Change]
    shutdown: list[str]


def group_pages(rows: list[Row]) -> list[list[Row]]:
    return [[rows[i] for i in g] for g in page_groups([(r["addr"], r["text_hash"]) for r in rows])]


def contains(text: str | None, quote: str | None) -> bool:
    def norm(s: str) -> str:
        return " ".join(s.split()).casefold().translate(STRAIGHT_QUOTES)
    return bool(text and quote and norm(quote) in norm(text))


def find_changes(rows: list[Row]) -> Changes:
    changes = Changes([], [], [], [])
    for page in group_pages(rows):
        known = [r for r in page if r["prev_partisan"] is not None]
        now, before = any(r["partisan"] for r in page), any(r["prev_partisan"] for r in known)
        name = main_domain([(r["domain"], r["addr"]) for r in page])

        def change(quote: str | None, borderline: bool) -> Change:
            return Change(name, len(page) - 1, quote or "", borderline)

        if now and not before:
            quote = next((r["quote"] for r in page if r["partisan"] and r["quote"]), None)
            if known:
                changes.started.append(change(quote, any(contains(r["prev_text"], quote) for r in known)))
            else:
                changes.newly_loading.append(change(quote, False))
        elif before and not now:
            quote = next((r["prev_quote"] for r in known if r["prev_partisan"] and r["prev_quote"]), None)
            changes.stopped.append(change(quote, any(contains(r["text"], quote) for r in page)))
        if known and any(SHUTDOWN.search(r["text"]) for r in page) \
                and not any(SHUTDOWN.search(r["prev_text"] or "") for r in known):
            changes.shutdown.append(name)
    return changes


def describe(c: Change) -> str:
    quote = " ".join(c.quote.split())
    if len(quote) > QUOTE_CHARS:
        quote = quote[:QUOTE_CHARS].rstrip() + "…"
    also = f" (+{c.others} address{'es' if c.others > 1 else ''})" if c.others else ""
    note = " [borderline: this wording is in both versions]" if c.borderline else ""
    return f"• https://{c.domain}{also}" + (f": “{quote}”" if quote else "") + note


def section(heading: str, items: list[str]) -> str:
    more = [f"…and {len(items) - MAX_LISTED} more"] if len(items) > MAX_LISTED else []
    return "\n".join([heading, *items[:MAX_LISTED], *more])


def changes_message(ch: Changes) -> tuple[str, str, Priority] | None:
    parts = []
    if ch.shutdown:
        parts.append(section("New shutdown notice:", [f"• https://{d}" for d in ch.shutdown]))
    for heading, items in (("Now partisan:", ch.started), ("No longer partisan:", ch.stopped),
                           ("Partisan, and not scraped before:", ch.newly_loading)):
        if items:
            parts.append(section(heading, [describe(c) for c in sorted(items, key=lambda c: c.borderline)]))
    if not parts:
        return None
    firm = sum(not c.borderline for c in ch.started + ch.stopped)
    big = firm >= BIG_SHIFT_PAGES or len(ch.shutdown) >= SHUTDOWN_PAGES
    counts = [f"{len(ch.started)} now partisan" if ch.started else "",
              f"{len(ch.stopped)} no longer" if ch.stopped else "",
              f"{len(ch.newly_loading)} newly scraped" if ch.newly_loading else "",
              f"{len(ch.shutdown)} shutdown notice" if ch.shutdown else ""]
    title = ("Big shift: " if big else "Page changes: ") + ", ".join(c for c in counts if c)
    return title, "\n\n".join(parts), "high" if big else "default"


def summary_message(status: CycleStatus, rates: list[Rate], unfinished: bool) -> tuple[str, str, Priority]:
    t, blocked = status["this_run"], status["newly_blocked_domains"]
    unclassified = status["sentiment_runs"]["unclassified"]
    pct_failed = 100 * t["failed"] / max(t["total"], 1)
    lines = []
    if unfinished:
        lines.append("The cycle had not finished when the next one was due; these are partial results.")
    if rates:
        r = rates[0]
        was = f", was {rates[1]['partisan_pages_pct']}%" if len(rates) > 1 else ""
        lines.append(f"Partisan: {r['partisan_pages_pct']}% of pages ({r['partisan_pages']} of "
                     f"{r['distinct_pages']}{was}); {r['partisan_pct']}% of domains "
                     f"({r['partisan_count']} of {r['total_classified']})")
    lines.append(f"Scraped: {t['good']} of {t['total']}. Failed: {t['failed']} ({pct_failed:.0f}%), "
                 f"{t['newly_failed']} of them new, {t['no_website']} no website, {t['not_public']} not public, "
                 f"{t['blocked']} blocked")
    if blocked:
        more = f" and {len(blocked) - 10} more" if len(blocked) > 10 else ""
        lines.append(f"Newly blocked: {', '.join(blocked[:10])}{more}")
    if unclassified:
        lines.append(f"Not classified: {unclassified}")
    if failing := status["sentiment_failing"]:
        lines.append(f"Set aside after repeated failures: {failing}")
    warn = (unfinished or pct_failed > ALERT_FAILED_PCT or t["newly_failed"] > ALERT_NEW_FAILURES
            or len(blocked) >= ALERT_NEW_BLOCKED or unclassified > ALERT_UNCLASSIFIED)
    return "Daily summary" + (": needs a look" if warn else ""), "\n".join(lines), "high" if warn else "default"


def fetch_status() -> CycleStatus:
    resp = requests.get(f"{os.environ['COORDINATOR_URL']}/status",
                        headers={"X-API-Key": os.environ["ADMIN_KEY"]}, timeout=30)
    resp.raise_for_status()
    return resp.json()


def connect():
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    url = os.environ.get("DATABASE_URL")
    if not url:
        sys.exit("ERROR: DATABASE_URL not set")
    return psycopg2.connect(url)


def unreported_cycle() -> datetime | None:
    """Start of the current cycle, or None once its report has been sent."""
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT cycle_started_at FROM cycle_state "
                        "WHERE reported_at IS NULL OR reported_at < cycle_started_at")
            row = cur.fetchone()
            return row[0] if row else None
    finally:
        conn.close()


def close_cycle(complete: bool) -> None:
    """Record how the current cycle ended. The site shows only complete ones."""
    conn = connect()
    try:
        with conn, conn.cursor() as cur:
            cur.execute("""
                INSERT INTO cycles (cycle_started_at, started_by, finished_at, complete)
                SELECT cycle_started_at, cycle_started_by, now(), %s FROM cycle_state
                ON CONFLICT (cycle_started_at) DO UPDATE
                    SET finished_at = EXCLUDED.finished_at, complete = EXCLUDED.complete
                    WHERE cycles.finished_at IS NULL
            """, (complete,))
    finally:
        conn.close()


def last_finished() -> datetime | None:
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT max(finished_at) FROM cycles")
            row = cur.fetchone()
            return row[0] if row else None
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Print the messages; send and record nothing")
    parser.add_argument("--unfinished", action="store_true", help="The cycle was cut short: say so in the summary")
    args = parser.parse_args()

    conn = connect()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT cycle_started_at FROM cycle_state")
            state = cur.fetchone()
            if state is None:
                sys.exit("no cycle yet")
            params = {"cycle": state["cycle_started_at"]}
            cur.execute(ROWS, params)
            changes = find_changes([Row(**r) for r in cur.fetchall()])
            cur.execute(RATES, params)
            rates = [Rate(**r) for r in cur.fetchall()]
            messages = [m for m in (changes_message(changes),
                                    summary_message(fetch_status(), rates, args.unfinished)) if m]
            for title, body, priority in messages:
                if args.dry_run:
                    print(f"[{priority}] {title}\n{body}\n")
                elif not notify(title, body, priority):
                    sys.exit("the report could not be sent")
            if not args.dry_run:
                cur.execute("UPDATE cycle_state SET reported_at = now()")
                conn.commit()
    finally:
        conn.close()


if __name__ == "__main__":
    main()
