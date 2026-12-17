"""Against a real Postgres. Set TEST_DATABASE_URL to an empty, migrated database; CI does."""
import os
import sys
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg2
import psycopg2.extras
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import apply_slogans  # noqa: E402
import cycle_report  # noqa: E402
from build_site import LIVE_VERSION, ROWS, UNLABELLED  # noqa: E402

URL = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL is not set")
DAY = datetime(2026, 12, 14, 13, tzinfo=timezone.utc)
VERSION = {"model": "m", "prompt_version": "v"}


class Db:
    def __init__(self) -> None:
        self.conn = psycopg2.connect(URL)
        self.conn.autocommit = True
        self.cur = self.conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        self.cur.execute("TRUNCATE domains, urls, jobs, scrape_results, scrape_observations, sentiment_runs, "
                         "sentiment_failures, content_checks, cycle_state, cycles CASCADE")

    def one(self, sql: str, *args: object) -> int:
        self.cur.execute(sql, args)
        row = self.cur.fetchone()
        assert row is not None
        return row["id"]

    def url(self, domain: str) -> int:
        self.cur.execute("INSERT INTO domains (domain) VALUES (%s)", (domain,))
        return self.one("INSERT INTO urls (domain, url) VALUES (%s, %s) RETURNING id", domain, f"https://{domain}")

    def cycle(self, start: datetime, finished: datetime | None, complete: bool | None) -> None:
        self.cur.execute("INSERT INTO cycles VALUES (%s, 't', %s, %s)", (start, finished, complete))

    def page(self, url: int, start: datetime, text: str, landing: str | None = None) -> int:
        sid = self.one("INSERT INTO scrape_results (url_id, scraped_at, status_code, text, word_count, text_hash) "
                       "VALUES (%s, %s, 200, %s, 60, md5(%s)) RETURNING id", url, start, text, text)
        self.cur.execute("INSERT INTO scrape_observations (url_id, scrape_result_id, observed_at, cycle_started_at, "
                         "status_code, final_url) VALUES (%s, %s, %s, %s, 200, %s)", (url, sid, start, start, landing))
        return sid

    def label(self, sid: int, label: str, when: datetime) -> None:
        self.cur.execute("INSERT INTO sentiment_runs (scrape_result_id, model, prompt_version, chunk_index, chunk_count,"
                         " label, score, partisan_quote, findings, created_at) "
                         "VALUES (%s, 'm', 'v', 0, 1, %s, 1, 'q', '[]', %s)", (sid, label, when))


@pytest.fixture
def db() -> Iterator[Db]:
    d = Db()
    yield d
    d.conn.close()


def test_a_label_that_came_after_the_report_is_reported_the_next_day(db: Db) -> None:
    url, days = db.url("a.gov"), [DAY + timedelta(days=n) for n in range(3)]
    for day, text, label, late in zip(days, ("old", "new", "new2"), ("neutral", "partisan", "partisan"), (1, 5, 1)):
        db.cycle(day, day + timedelta(hours=3), True)
        db.label(db.page(url, day, text), label, day + timedelta(hours=late))
    db.cur.execute(cycle_report.ROWS, {"cycle": days[2]})
    (row,) = db.cur.fetchall()
    assert (row["partisan"], row["prev_partisan"]) == (True, False)


def test_only_complete_cycles_are_published(db: Db) -> None:
    url, next_day = db.url("a.gov"), DAY + timedelta(days=1)
    db.cycle(DAY, DAY, True)
    db.cycle(DAY + timedelta(hours=8), DAY, False)
    db.cycle(next_day, None, None)
    for start, text in ((DAY, "full"), (DAY + timedelta(hours=8), "cut short"), (next_day, "running")):
        db.label(db.page(url, start, text), "neutral", start)
    db.cur.execute(ROWS, VERSION)
    assert [r["scrape_date"] for r in db.cur.fetchall()] == [DAY.date()]


def test_a_day_without_labels_is_held_back(db: Db) -> None:
    db.cycle(DAY, DAY, True)
    for n in range(10):
        sid = db.page(db.url(f"{n}.gov"), DAY, str(n))
        if n:
            db.label(sid, "neutral", DAY)
    db.cur.execute(UNLABELLED, VERSION | {"max_share": 0.05})
    assert len(db.cur.fetchall()) == 1
    db.cur.execute(UNLABELLED, VERSION | {"max_share": 0.2})
    assert db.cur.fetchall() == []


def test_earlier_days_use_the_landing_address_recorded_later(db: Db) -> None:
    for domain in ("treasury.gov", "treas.gov"):
        url = db.url(domain)
        for n, landing in enumerate((None, "https://home.treasury.gov/")):
            day = DAY + timedelta(days=n)
            db.label(db.page(url, day, f"{domain} {n}", landing), "neutral", day)
    db.cur.execute(ROWS, VERSION)
    assert {r["addr"] for r in db.cur.fetchall()} == {"home.treasury.gov"}


def test_close_cycle_records_the_first_ending_only(db: Db, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", URL)
    db.cur.execute("INSERT INTO cycle_state (id, cycle_started_at) VALUES (1, %s)", (DAY,))
    cycle_report.close_cycle(complete=False)
    cycle_report.close_cycle(complete=True)
    db.cur.execute("SELECT complete FROM cycles")
    assert db.cur.fetchall() == [{"complete": False}]


@pytest.mark.parametrize(("quote", "reminder"), [
    ("Go vote!", True),
    ("Today is election day! If you haven’t voted yet, make a plan to get out and vote today in this midterm election.", True),
    ("Remember to vote on Tuesday, November 3rd. Polls are open until 8 pm.", True),
    ("Go vote Republican", False),
    ("Go vote! Keep the House red", False),
    ("Cast your ballot for lower taxes", False),
    ("The people voted for major reform.", False),
    (None, False),
])
def test_only_plain_reminders_to_vote_are_not_partisan(db: Db, quote: str | None, reminder: bool) -> None:
    db.cur.execute("SELECT is_voting_reminder(%s) AS r", (quote,))
    row = db.cur.fetchone()
    assert row is not None and row["r"] is reminder


def test_labels_are_copied_with_slogans_counted(db: Db):
    texts = {"a.gov": "The MAHA Report", "b.gov": "Plain news", "c.gov": "America First", "d.gov": "The MAHA Plan"}
    sids = {d: db.page(db.url(d), DAY, t) for d, t in texts.items()}
    for domain in ("a.gov", "b.gov", "d.gov"):
        db.label(sids[domain], "neutral", DAY)
    db.label(sids["c.gov"], "partisan", DAY)
    db.cur.execute("UPDATE sentiment_runs SET label_override = true WHERE scrape_result_id = %s", (sids["d.gov"],))

    assert apply_slogans.apply(db.conn, "v", dry_run=True) == (4, ["a.gov"], 0)
    db.cur.execute("SELECT count(*) AS n FROM sentiment_runs")
    assert db.cur.fetchone() == {"n": 4}

    assert apply_slogans.apply(db.conn, "v", dry_run=False) == (4, ["a.gov"], 0)
    assert apply_slogans.apply(db.conn, "v", dry_run=False) == (0, [], 0)
    db.cur.execute("SELECT u.domain, c.is_partisan, c.partisan_quote, c.last_classified_at - %s < interval '1 ms' AS kept "
                   "FROM v_complete_classifications c JOIN scrape_results sr ON sr.id = c.scrape_result_id "
                   "JOIN urls u ON u.id = sr.url_id WHERE c.prompt_version = 'v+s1' ORDER BY 1", (DAY,))
    assert [tuple(r.values()) for r in db.cur.fetchall()] == [
        ("a.gov", True, "The MAHA Report", True), ("b.gov", False, "q", True),
        ("c.gov", True, "q", True), ("d.gov", False, "q", True)]
    db.cur.execute(LIVE_VERSION)
    assert db.cur.fetchone() == {"model": "m", "prompt_version": "v+s1"}
