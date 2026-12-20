"""Against a real Postgres. Set TEST_DATABASE_URL to an empty, migrated database; CI does."""
import asyncio
import os
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

import asyncpg
import pytest

import db

URL = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL is not set")
NOW = datetime(2026, 12, 14, 13, tzinfo=timezone.utc)
TEXT = "word " * 60


def run(test: Callable[[asyncpg.Pool], Awaitable[None]]) -> None:
    async def go() -> None:
        pool = await asyncpg.create_pool(URL, min_size=1, max_size=4)
        assert pool is not None
        async with pool:
            await pool.execute("TRUNCATE domains, urls, jobs, scrape_results, scrape_observations, sentiment_runs, "
                               "sentiment_failures, content_checks, cycle_state, cycles, domain_throttle CASCADE")
            await pool.execute("INSERT INTO domains (domain) VALUES ('a.gov')")
            await pool.execute("INSERT INTO urls (domain, url) VALUES ('a.gov', 'https://a.gov')")
            await test(pool)
    asyncio.run(go())


async def scrape(pool: asyncpg.Pool, status: int, text: str = TEXT, text_hash: str = "h") -> int:
    await pool.execute("UPDATE urls SET needs_scraping = true, scrape_attempts = 0")
    await pool.execute("DELETE FROM domain_throttle")
    job = await db.claim_job(pool, "w", 3)
    assert job is not None
    return await db.complete_job(pool, job["job_id"], status, None, text, len(text.split()), text_hash, None, NOW)


def test_a_lost_result_leaves_an_error_row_and_counts_as_failed() -> None:
    async def test(pool: asyncpg.Pool) -> None:
        _, _, started = await db.start_cycle(pool)
        for _ in range(3):
            assert await db.claim_job(pool, "w", 3) is not None
            await pool.execute("UPDATE jobs SET claimed_at = now() - interval '1 hour'")
            await pool.execute("DELETE FROM domain_throttle")
            assert await db.reclaim_timed_out_jobs(pool) == 1
        assert await db.claim_job(pool, "w", 3) is None
        status = await db.get_status(pool, cycle_started_at=started)
        assert (status["this_run"]["total"], status["this_run"]["failed"], status["urls_awaiting"]) == (1, 1, 0)
    run(test)


def test_pages_that_answer_202_or_mention_a_shutdown_get_a_label() -> None:
    async def test(pool: asyncpg.Pool) -> None:
        accepted = await scrape(pool, 202)
        await scrape(pool, 200, "a short page", "short")
        notice = await scrape(pool, 200, "Closed due to a lapse in appropriations.", "notice")
        work = await db.get_unclassified_scrapes(pool, "m", "v")
        assert {w["scrape_result_id"] for w in work} == {accepted, notice}
        check = await db.get_unchecked_scrapes(pool, "m", "c")
        assert len(check) == 3
    run(test)


def test_a_limited_cycle_scrapes_only_the_urls_it_picks() -> None:
    async def test(pool: asyncpg.Pool) -> None:
        await pool.execute("INSERT INTO urls (domain, url) VALUES ('a.gov', 'https://a.gov/b')")
        count, _, _ = await db.start_cycle(pool, limit=1)
        assert (count, await pool.fetchval("SELECT count(*) FROM urls WHERE needs_scraping")) == (1, 1)
    run(test)


def test_starting_a_cycle_records_it() -> None:
    async def test(pool: asyncpg.Pool) -> None:
        _, _, started = await db.start_cycle(pool, started_by="t")
        row = await pool.fetchrow("SELECT * FROM cycles")
        assert row is not None
        assert (row["cycle_started_at"], row["started_by"], row["complete"]) == (started, "t", None)
    run(test)
