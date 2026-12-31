import json
import logging
import os
from collections.abc import Sequence
from datetime import datetime
from typing import Protocol

import asyncpg

log = logging.getLogger(__name__)

_pool: asyncpg.Pool | None = None


async def get_pool() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        pool = await asyncpg.create_pool(
            os.environ["DATABASE_URL"],
            min_size=2,
            max_size=10,
        )
        if pool is None:
            raise RuntimeError("asyncpg.create_pool returned no pool")
        _pool = pool
    return _pool


async def close_pool():
    global _pool
    if _pool:
        await _pool.close()
        _pool = None


# The site answered but refused us: 401/403/429 or an "access denied" page.
BLOCKED_ERROR = "(error LIKE 'blocked:%' OR error IN ('HTTP 401', 'HTTP 403', 'HTTP 429'))"

# Refused for over a week with no success since: checked weekly, so our own requests don't keep a
# block alive. 6.5 days, because a cycle reaches each URL at a different hour.
LONG_BLOCKED = f"""(
    SELECT COALESCE(
        MIN(scraped_at) FILTER (WHERE {BLOCKED_ERROR}) < now() - interval '7 days'
        AND MAX(scraped_at) > now() - interval '6 days 12 hours'
        AND (array_agg({BLOCKED_ERROR} ORDER BY scraped_at DESC))[1], false)
      FROM scrape_results
     WHERE url_id = urls.id AND text_hash IS NULL
       AND scraped_at > COALESCE((SELECT MAX(observed_at) FROM scrape_observations
                                   WHERE url_id = urls.id), '-infinity'))"""


async def start_cycle(
    pool: asyncpg.Pool,
    limit: int | None = None,
    started_by: str = "manual",
) -> tuple[int, int, datetime]:
    """Returns (URLs activated, long-blocked URLs left out until their weekly check, cycle start)."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            paused = [r["id"] for r in await conn.fetch(
                f"SELECT id FROM urls WHERE active AND {LONG_BLOCKED}")]
            # Only the URLs picked below are scraped this cycle: new URLs and ones left over from the last
            # cycle would otherwise be scraped too, past the limit.
            await conn.execute("UPDATE urls SET needs_scraping = false WHERE needs_scraping")
            result = await conn.execute("""
                UPDATE urls
                SET needs_scraping = true, scrape_attempts = 0
                WHERE id IN (
                    SELECT id FROM urls WHERE active AND NOT (id = ANY($1::int[]))
                    ORDER BY RANDOM() LIMIT $2
                )
            """, paused, limit)

            count = int(result.split()[-1])

            row = await conn.fetchrow("""
                INSERT INTO cycle_state (id, cycle_started_at, cycle_started_by)
                VALUES (1, now(), $1)
                ON CONFLICT (id) DO UPDATE
                    SET cycle_started_at = now(), cycle_started_by = EXCLUDED.cycle_started_by
                RETURNING cycle_started_at
            """, started_by)
            await conn.execute("INSERT INTO cycles (cycle_started_at, started_by) VALUES ($1, $2)",
                               row['cycle_started_at'], started_by)

            return count, len(paused), row['cycle_started_at']


async def get_cycle_state(pool: asyncpg.Pool) -> dict | None:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT cycle_started_at, cycle_started_by FROM cycle_state WHERE id = 1"
        )
        if row is None:
            return None
        return dict(row)


async def claim_job(pool: asyncpg.Pool, worker_name: str, max_scrape_attempts: int) -> dict | None:
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow("""
                SELECT u.id AS url_id, u.url, u.domain
                FROM urls u
                WHERE u.active = true
                  AND u.needs_scraping = true
                  AND u.scrape_attempts < $1
                  AND NOT EXISTS (
                      SELECT 1 FROM jobs j
                      WHERE j.url_id = u.id
                        AND j.status = 'in_progress'
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM domain_throttle dt
                      WHERE dt.domain = u.domain
                        AND dt.last_dispatched_at > now() - interval '60 seconds'
                  )
                ORDER BY RANDOM()
                LIMIT 1
                FOR UPDATE OF u SKIP LOCKED
            """, max_scrape_attempts)

            if row is None:
                return None

            job = await conn.fetchrow("""
                INSERT INTO jobs (url_id, job_type, status, claimed_by, claimed_at)
                VALUES ($1, 'scrape', 'in_progress', $2, now())
                RETURNING id AS job_id
            """, row['url_id'], worker_name)

            await conn.execute("""
                INSERT INTO domain_throttle (domain, last_dispatched_at)
                VALUES ($1, now())
                ON CONFLICT (domain) DO UPDATE SET last_dispatched_at = now()
            """, row['domain'])

            return {'job_id': job['job_id'], 'url': row['url']}


class JobOwnershipError(Exception):
    pass


async def complete_job(
    pool: asyncpg.Pool,
    job_id: int,
    status_code: int,
    title: str | None,
    text: str | None,
    word_count: int,
    text_hash: str | None,
    error: str | None,
    scraped_at: datetime,
    worker_name: str | None = None,
    cycle_started_at: datetime | None = None,
    warning: str | None = None,
    owner: str | None = None,
    final_url: str | None = None,
) -> int:
    async with pool.acquire() as conn:
        async with conn.transaction():
            # FOR UPDATE serializes against reclaim_timed_out_jobs deleting this row concurrently.
            job = await conn.fetchrow("SELECT url_id, claimed_by FROM jobs WHERE id = $1 FOR UPDATE", job_id)
            if job is None:
                raise ValueError(f"job_id {job_id} not found")
            if owner is not None and job['claimed_by'] != owner:
                raise JobOwnershipError(f"job_id {job_id} is claimed by another worker")
            url_id = job['url_id']

            if text_hash is None:
                # Error result — always insert, no dedup. needs_scraping stays true so the URL
                # is retried up to MAX_SCRAPE_ATTEMPTS.
                scrape_result_id = await conn.fetchval("""
                    INSERT INTO scrape_results
                        (url_id, scraped_at, status_code, title, text, word_count,
                         text_hash, error, scraped_by, cycle_started_at)
                    VALUES ($1, $2, $3, $4, NULL, 0, NULL, $5, $6, $7)
                    RETURNING id
                """, url_id, scraped_at, status_code, title, error, worker_name, cycle_started_at)
                # Refused again after being refused last cycle: stop for this cycle instead of retrying.
                blocked_again = await conn.fetchval(f"""
                    WITH prev AS (
                        SELECT MAX(cycle_started_at) AS c FROM (
                            SELECT cycle_started_at FROM scrape_results WHERE url_id = $1
                            UNION ALL
                            SELECT cycle_started_at FROM scrape_observations WHERE url_id = $1
                        ) a WHERE cycle_started_at < $3
                    )
                    SELECT (SELECT {BLOCKED_ERROR} FROM scrape_results WHERE id = $2)
                       AND EXISTS (SELECT 1 FROM scrape_results, prev
                                    WHERE url_id = $1 AND cycle_started_at = prev.c AND {BLOCKED_ERROR})
                       AND NOT EXISTS (SELECT 1 FROM scrape_observations, prev
                                        WHERE url_id = $1 AND cycle_started_at >= prev.c)
                """, url_id, scrape_result_id, cycle_started_at)
                await conn.execute("""
                    UPDATE urls SET scrape_attempts = scrape_attempts + 1, updated_at = now(),
                                    needs_scraping = needs_scraping AND NOT $2
                     WHERE id = $1
                """, url_id, bool(blocked_again))
            else:
                # Content row deduped on (url_id, text_hash); scraped_at means "last seen".
                # Every sighting is recorded in scrape_observations.
                scrape_result_id = await conn.fetchval("""
                    INSERT INTO scrape_results
                        (url_id, scraped_at, status_code, title, text, word_count,
                         text_hash, error, scraped_by, cycle_started_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, NULL, $8, $9)
                    ON CONFLICT (url_id, text_hash) WHERE text_hash IS NOT NULL
                    DO UPDATE SET scraped_at = GREATEST(scrape_results.scraped_at, EXCLUDED.scraped_at)
                    RETURNING id
                """, url_id, scraped_at, status_code, title, text, word_count, text_hash,
                    worker_name, cycle_started_at)
                await conn.execute("""
                    INSERT INTO scrape_observations
                        (url_id, scrape_result_id, observed_at, cycle_started_at, scraped_by, status_code, warning,
                         final_url)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                """, url_id, scrape_result_id, scraped_at, cycle_started_at, worker_name, status_code, warning,
                    final_url)
                await conn.execute(
                    "UPDATE urls SET needs_scraping = false, not_public = NULL, updated_at = now() WHERE id = $1", url_id)

            await conn.execute("DELETE FROM jobs WHERE id = $1", job_id)
            return scrape_result_id


async def reclaim_timed_out_jobs(pool: asyncpg.Pool, timeout_seconds: int = 300) -> int:
    """Each lost job leaves an error row, so a URL whose results never arrive still counts as failed."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            lost = await conn.fetch("""
                DELETE FROM jobs
                WHERE status = 'in_progress' AND claimed_at < now() - make_interval(secs => $1)
                RETURNING url_id, claimed_by
            """, float(timeout_seconds))
            await conn.execute("""
                INSERT INTO scrape_results (url_id, scraped_at, status_code, word_count, error, scraped_by, cycle_started_at)
                SELECT t.url_id, now(), 0, 0, 'no result from the worker', t.claimed_by,
                       (SELECT cycle_started_at FROM cycle_state WHERE id = 1)
                FROM unnest($1::int[], $2::text[]) AS t(url_id, claimed_by)
            """, [r["url_id"] for r in lost], [r["claimed_by"] for r in lost])
            await conn.execute("UPDATE urls SET scrape_attempts = scrape_attempts + 1 WHERE id = ANY($1::int[])",
                               [r["url_id"] for r in lost])
            return len(lost)


CONTENT_KINDS = ("content", "blocked", "error", "maintenance", "login", "archived", "placeholder", "empty")


def latest_check_kind(scrape_result_col: str) -> str:
    return f"""(SELECT cc.kind FROM content_checks cc WHERE cc.scrape_result_id = {scrape_result_col}
                ORDER BY cc.created_at DESC, cc.id DESC LIMIT 1)"""


UNCLASSIFIED_WHERE = """
    sr.id IN (SELECT scrape_result_id FROM v_labelable_scrapes)
    AND NOT EXISTS (SELECT 1 FROM sentiment_runs sn
                    WHERE sn.scrape_result_id = sr.id AND sn.model = $1 AND sn.prompt_version = $2)
"""
COOLDOWN_OK = "(sf.attempts IS NULL OR sf.attempts < $3 OR sf.last_attempt_at < now() - interval '24 hours')"


async def get_unclassified_scrapes(
    pool: asyncpg.Pool,
    model: str,
    prompt_version: str,
    batch_size: int = 20,
    max_attempts: int = 5,
) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(f"""
            SELECT sr.id AS scrape_result_id, u.url, sr.title, sr.text, sr.scraped_at
            FROM scrape_results sr
            JOIN urls u ON u.id = sr.url_id
            LEFT JOIN sentiment_failures sf
                   ON sf.scrape_result_id = sr.id AND sf.model = $1 AND sf.prompt_version = $2
            WHERE {UNCLASSIFIED_WHERE}
              AND {COOLDOWN_OK}
            ORDER BY COALESCE(sf.attempts, 0), sr.scraped_at DESC
            LIMIT $4
        """, model, prompt_version, max_attempts, batch_size)
        return [dict(r) for r in rows]


async def get_unchecked_scrapes(
    pool: asyncpg.Pool,
    model: str,
    check_version: str,
    batch_size: int = 20,
) -> list[dict]:
    """Scrapes with no check of this version, except those an earlier version already judged real
    content: new check versions only ever widen what counts as content."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(f"""
            SELECT sr.id AS scrape_result_id, u.url, sr.title, sr.text, sr.scraped_at
            FROM scrape_results sr
            JOIN urls u ON u.id = sr.url_id
            WHERE sr.text_hash IS NOT NULL
              AND sr.status_code BETWEEN 200 AND 399
              AND COALESCE({latest_check_kind("sr.id")}, '') <> 'content'
              AND NOT EXISTS (SELECT 1 FROM content_checks cc
                              WHERE cc.scrape_result_id = sr.id AND cc.model = $1 AND cc.check_version = $2)
            ORDER BY sr.scraped_at DESC
            LIMIT $3
        """, model, check_version, batch_size)
        return [dict(r) for r in rows]


class CheckRow(Protocol):
    @property
    def scrape_result_id(self) -> int: ...
    @property
    def kind(self) -> str: ...
    @property
    def reason(self) -> str: ...


async def insert_content_checks(
    pool: asyncpg.Pool,
    model: str,
    check_version: str,
    checks: Sequence[CheckRow],
) -> int:
    async with pool.acquire() as conn:
        inserted = await conn.fetch("""
            INSERT INTO content_checks (scrape_result_id, model, check_version, kind, reason)
            SELECT t.scrape_result_id, $1, $2, t.kind, t.reason
            FROM unnest($3::int[], $4::text[], $5::text[]) AS t(scrape_result_id, kind, reason)
            ON CONFLICT (scrape_result_id, model, check_version) DO NOTHING
            RETURNING id
        """, model, check_version,
            [c.scrape_result_id for c in checks], [c.kind for c in checks], [c.reason for c in checks])
        return len(inserted)


class FindingRow(Protocol):
    @property
    def quote(self) -> str: ...
    @property
    def type(self) -> str: ...


class ChunkRow(Protocol):
    @property
    def chunk_index(self) -> int: ...
    @property
    def label(self) -> str: ...
    @property
    def score(self) -> float: ...
    @property
    def rationale(self) -> str: ...
    @property
    def partisan_quote(self) -> str | None: ...
    @property
    def findings(self) -> Sequence[FindingRow] | None: ...


def findings_json(findings: Sequence[FindingRow] | None) -> str | None:
    if findings is None:
        return None
    return json.dumps([{"quote": f.quote, "type": f.type} for f in findings], ensure_ascii=False)


async def insert_sentiment_batch(
    pool: asyncpg.Pool,
    scrape_result_id: int,
    model: str,
    prompt_version: str,
    chunks: Sequence[ChunkRow],
) -> int:
    n = len(chunks)
    async with pool.acquire() as conn:
        async with conn.transaction():
            # ON CONFLICT DO NOTHING keeps a duplicate POST (retry after a lost response) idempotent.
            inserted = await conn.fetch("""
                INSERT INTO sentiment_runs
                    (scrape_result_id, model, prompt_version, chunk_index, chunk_count,
                     label, score, rationale, partisan_quote, findings)
                SELECT $1, $2, $3, t.chunk_index, $4, t.label, t.score, t.rationale, t.partisan_quote,
                       t.findings::jsonb
                FROM unnest($5::int[], $6::text[], $7::float8[], $8::text[], $9::text[], $10::text[])
                     AS t(chunk_index, label, score, rationale, partisan_quote, findings)
                ON CONFLICT (scrape_result_id, model, prompt_version, chunk_index) DO NOTHING
                RETURNING id
            """, scrape_result_id, model, prompt_version, n,
                [c.chunk_index for c in chunks], [c.label for c in chunks],
                [c.score for c in chunks], [c.rationale for c in chunks],
                [c.partisan_quote for c in chunks], [findings_json(c.findings) for c in chunks])
            await conn.execute("""
                DELETE FROM sentiment_failures
                WHERE scrape_result_id = $1 AND model = $2 AND prompt_version = $3
            """, scrape_result_id, model, prompt_version)
            return len(inserted)


async def record_sentiment_failure(
    pool: asyncpg.Pool,
    scrape_result_id: int,
    model: str,
    prompt_version: str,
    error: str,
):
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO sentiment_failures
                (scrape_result_id, model, prompt_version, attempts, last_error, last_attempt_at)
            VALUES ($1, $2, $3, 1, $4, now())
            ON CONFLICT (scrape_result_id, model, prompt_version) DO UPDATE
               SET attempts = sentiment_failures.attempts + 1,
                   last_error = EXCLUDED.last_error,
                   last_attempt_at = now()
        """, scrape_result_id, model, prompt_version, error)


# Nothing there for the public to read, so a refusal isn't a block (see migration 018).
NOT_PUBLIC = "url_id IN (SELECT id FROM urls WHERE not_public IS NOT NULL)"

ATTEMPTS_CTE = f"""
    attempts AS (
        SELECT o.cycle_started_at, o.url_id, o.scraped_by, true AS ok, false AS blocked, false AS not_public,
               false AS no_website,
               COALESCE({latest_check_kind("o.scrape_result_id")}, 'content') <> 'content' AS not_content
          FROM scrape_observations o WHERE o.cycle_started_at IS NOT NULL
        UNION ALL
        SELECT cycle_started_at, url_id, scraped_by, false AS ok,
               {BLOCKED_ERROR} AND NOT {NOT_PUBLIC} AS blocked,
               {BLOCKED_ERROR} AND {NOT_PUBLIC} AS not_public,
               error LIKE 'no website:%' AS no_website,
               false AS not_content
          FROM scrape_results WHERE text_hash IS NULL AND cycle_started_at IS NOT NULL
    )"""


async def get_status(
    pool: asyncpg.Pool,
    cycle_started_at: datetime | None = None,
    max_scrape_attempts: int = 3,
    sentiment_model: str = "google/gemma-4-31b-it",
    sentiment_prompt_version: str = "v1",
    max_sentiment_attempts: int = 5,
) -> dict:
    async with pool.acquire() as conn:
        in_progress = await conn.fetchval(
            "SELECT COUNT(*) FROM jobs WHERE status = 'in_progress'"
        )

        url_counts = await conn.fetchrow("""
            SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE active) AS active FROM urls
        """)

        urls_awaiting = await conn.fetchval("""
            SELECT COUNT(*) FROM urls
            WHERE needs_scraping = true AND active = true AND scrape_attempts < $1
        """, max_scrape_attempts)

        scrape_total = await conn.fetchval("SELECT COUNT(*) FROM scrape_results")

        # Resolved URL-jobs (success wins over error) over every attempt: successful
        # sightings from scrape_observations plus error rows from scrape_results.
        if cycle_started_at is not None:
            this_run_row = await conn.fetchrow(f"""
                WITH {ATTEMPTS_CTE},
                resolved AS (
                    SELECT url_id, bool_or(ok) AS has_success, bool_or(blocked) AS any_blocked,
                           bool_or(not_public) AS any_not_public, bool_or(no_website) AS any_no_website,
                           bool_and(not_content) FILTER (WHERE ok) AS only_not_content
                    FROM attempts WHERE cycle_started_at = $1 GROUP BY url_id
                )
                SELECT
                    COUNT(*)                                AS total,
                    COUNT(*) FILTER (WHERE has_success)     AS good,
                    COUNT(*) FILTER (WHERE NOT has_success) AS failed,
                    COUNT(*) FILTER (WHERE NOT has_success AND any_blocked) AS blocked,
                    COUNT(*) FILTER (WHERE NOT has_success AND any_not_public) AS not_public,
                    COUNT(*) FILTER (WHERE NOT has_success AND any_no_website AND NOT any_blocked AND NOT any_not_public) AS no_website,
                    COUNT(*) FILTER (WHERE has_success AND only_not_content) AS not_content
                FROM resolved
            """, cycle_started_at)
            # URLs that failed this run but worked in the run before: the ones worth an alert,
            # unlike the same dead domains failing every day.
            newly_failed_rows = await conn.fetch(f"""
                WITH {ATTEMPTS_CTE},
                prev AS (SELECT MAX(cycle_started_at) AS c FROM attempts WHERE cycle_started_at < $1),
                resolved AS (
                    SELECT cycle_started_at, url_id, bool_or(ok) AS ok, bool_or(blocked) AS blocked FROM attempts
                    WHERE cycle_started_at = $1 OR cycle_started_at = (SELECT c FROM prev)
                    GROUP BY cycle_started_at, url_id
                )
                SELECT u.domain, cur.blocked FROM resolved cur
                JOIN resolved p ON p.url_id = cur.url_id AND p.cycle_started_at = (SELECT c FROM prev)
                JOIN urls u ON u.id = cur.url_id
                WHERE cur.cycle_started_at = $1 AND NOT cur.ok AND p.ok
                ORDER BY u.domain
            """, cycle_started_at)
            newly_failed = len(newly_failed_rows)
            newly_blocked = [r['domain'] for r in newly_failed_rows if r['blocked']]
            this_run = {
                'total':  this_run_row['total'],
                'good':   this_run_row['good'],
                'failed': this_run_row['failed'],
                'blocked': this_run_row['blocked'],
                'not_public': this_run_row['not_public'],
                'no_website': this_run_row['no_website'],
                'newly_failed': newly_failed,
                'newly_blocked': len(newly_blocked),
                'not_content': this_run_row['not_content'],
            }
        else:
            this_run = {'total': 0, 'good': 0, 'failed': 0, 'blocked': 0, 'not_public': 0, 'no_website': 0, 'not_content': 0,
                        'newly_failed': 0, 'newly_blocked': 0}
            newly_blocked = []

        all_time_row = await conn.fetchrow(f"""
            WITH {ATTEMPTS_CTE},
            resolved AS (
                SELECT cycle_started_at, url_id, bool_or(ok) AS has_success,
                       bool_or(blocked) AS any_blocked,
                       bool_or(not_public) AS any_not_public, bool_or(no_website) AS any_no_website,
                       bool_and(not_content) FILTER (WHERE ok) AS only_not_content
                FROM attempts GROUP BY cycle_started_at, url_id
            )
            SELECT
                COUNT(*)                                AS total,
                COUNT(*) FILTER (WHERE has_success)     AS good,
                COUNT(*) FILTER (WHERE NOT has_success) AS failed,
                COUNT(*) FILTER (WHERE NOT has_success AND any_blocked) AS blocked,
                COUNT(*) FILTER (WHERE NOT has_success AND any_not_public) AS not_public,
                    COUNT(*) FILTER (WHERE NOT has_success AND any_no_website AND NOT any_blocked AND NOT any_not_public) AS no_website,
                COUNT(*) FILTER (WHERE has_success AND only_not_content) AS not_content
            FROM resolved
        """)
        all_time = {
            'total':  all_time_row['total'],
            'good':   all_time_row['good'],
            'failed': all_time_row['failed'],
            'blocked': all_time_row['blocked'],
            'not_public': all_time_row['not_public'],
            'no_website': all_time_row['no_website'],
            'not_content': all_time_row['not_content'],
        }

        sentiment_total = await conn.fetchval("SELECT COUNT(*) FROM sentiment_runs")

        # Same eligibility as get_unclassified_scrapes, for the configured model/prompt.
        unclassified_row = await conn.fetchrow(f"""
            SELECT COUNT(*) FILTER (WHERE {COOLDOWN_OK})     AS unclassified,
                   COUNT(*) FILTER (WHERE NOT {COOLDOWN_OK}) AS failing
            FROM scrape_results sr
            LEFT JOIN sentiment_failures sf
                   ON sf.scrape_result_id = sr.id AND sf.model = $1 AND sf.prompt_version = $2
            WHERE {UNCLASSIFIED_WHERE}
        """, sentiment_model, sentiment_prompt_version, max_sentiment_attempts)

        # Jobs completed per worker = resolved (cycle, url) pairs this worker attempted.
        by_worker_rows = await conn.fetch(f"""
            WITH {ATTEMPTS_CTE}
            SELECT scraped_by, COUNT(DISTINCT (cycle_started_at, url_id)) AS n
            FROM attempts WHERE scraped_by IS NOT NULL GROUP BY scraped_by
        """)
        by_worker = {r['scraped_by']: r['n'] for r in by_worker_rows}

        last_scrape_at = await conn.fetchval(
            "SELECT MAX(scraped_at) FROM scrape_results"
        )

        return {
            'jobs': {
                'in_progress': in_progress,
            },
            'urls': {
                'total':  url_counts['total'],
                'active': url_counts['active'],
            },
            'urls_awaiting': urls_awaiting,
            'this_run': this_run,
            'newly_blocked_domains': newly_blocked,
            'all_time': all_time,
            'scrape_results': {'total': scrape_total},
            'sentiment_runs': {
                'total':        sentiment_total,
                'unclassified': unclassified_row['unclassified'],
            },
            'sentiment_failing': unclassified_row['failing'],
            'by_worker': by_worker,
            'last_scrape_at': last_scrape_at.isoformat() if last_scrape_at else None,
        }
