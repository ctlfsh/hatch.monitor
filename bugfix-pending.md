# Bug: Pending Jobs Never Dispatched After Daily Reset

## What Happened (May 10, 2026)

The scheduler ran at 3 AM UTC, reset all completed jobs to `pending`, and the scraper workers reported "No work available" for hours. 929 jobs sat in the `pending` state indefinitely while the scrapers idled.

---

## Root Cause — A Fundamental Design Mismatch

The system has two incompatible mental models of how jobs work:

**The scheduler thinks:** "pending" means "ready to be picked up."

**The coordinator thinks:** "pending" means "this URL already has an active job, don't create another one."

These are contradictory. Here's exactly what happens:

### Step 1 — Normal daily cycle (correct)

The coordinator's `claim_job()` query selects a URL that:
- Is active
- Has no existing `pending` or `in_progress` job
- Hasn't been scraped within its interval (24h)

It then **creates a brand new `in_progress` job** and hands it to the worker. Workers never claim existing `pending` rows — they trigger creation of new `in_progress` rows.

### Step 2 — Scheduler reset (broken)

`reset_completed_jobs()` does:
```sql
UPDATE jobs SET status = 'pending', claimed_at = NULL, completed_at = NULL, claimed_by = NULL
WHERE status = 'completed'
```

This changes completed rows back to `pending`. But the dispatch query in `claim_job()` filters out any URL that has a `pending` OR `in_progress` job:

```sql
AND NOT EXISTS (
    SELECT 1 FROM jobs j
    WHERE j.url_id = u.id
      AND j.status IN ('pending', 'in_progress')
)
```

So the reset creates pending jobs, which then **block the very dispatch query** that would create new work. The coordinator sees a URL with a pending job and skips it. The workers see no eligible URLs and report "No work available." The pending jobs sit forever.

### Step 3 — The scrape_results compounding factor

Even if the pending jobs were somehow cleared, the dispatch query has a second gate:

```sql
AND (
    NOT EXISTS (SELECT 1 FROM scrape_results sr WHERE sr.url_id = u.id)
    OR (SELECT MAX(sr.scraped_at) FROM scrape_results sr WHERE sr.url_id = u.id)
       < now() - (u.scrape_interval_hours || ' hours')::interval
)
```

If `scraped_at` on the most recent scrape_result is less than 24 hours ago, the URL is ineligible regardless of job status. The scheduler resets jobs but doesn't touch `scraped_at`, so even after clearing the orphaned pending jobs, scrapers still couldn't pick anything up until the scrape_results were also aged out.

### Step 4 — The accumulated debt

The previous dedup bug (now fixed) meant each URL had ~65 job rows instead of 1. The scheduler reset ALL of them to pending — 12,603 rows — most of which were duplicates for the same URLs. Even after manually deleting duplicates down to one-per-URL, the remaining 929 pending jobs still blocked dispatch for the reasons above.

---

## The Fix — Per-Cycle Flag on `urls`

The core problem is that eligibility ("should this URL be scraped?") is entangled with the job table ("is a job currently in flight?"). These need to be separated.

### Concept

Add two columns to the `urls` table:

```sql
needs_scraping   BOOLEAN NOT NULL DEFAULT true
scrape_attempts  INTEGER NOT NULL DEFAULT 0
```

- **`needs_scraping`** is the cycle flag. The scheduler flips it to `true` for all active URLs at the start of each cycle. The scraper flips it to `false` when a job completes successfully.
- **`scrape_attempts`** is the per-cycle error counter. It increments on each failed scrape attempt. It resets to 0 when the scheduler starts a new cycle.

The dispatch query becomes simple:

```sql
WHERE u.active = true
  AND u.needs_scraping = true
  AND u.scrape_attempts < {MAX_SCRAPE_ATTEMPTS}
  AND NOT EXISTS (
      SELECT 1 FROM jobs j
      WHERE j.url_id = u.id AND j.status = 'in_progress'
  )
  AND NOT EXISTS (domain_throttle check)
```

The `scraped_at` interval check goes away entirely. Eligibility is now "has the scheduler said this URL needs scraping this cycle, and has it not exceeded the attempt limit." The job table is checked only for `in_progress` — no more `pending` blocking dispatch.

### Cycle management

The scheduler calls a new `POST /admin/start-cycle` endpoint on the coordinator instead of `POST /admin/reset-completed`. The coordinator runs:

```sql
UPDATE urls
SET needs_scraping = true, scrape_attempts = 0
WHERE active = true
```

This is the only thing that starts a new cycle. All URLs get a fresh flag and a reset attempt counter simultaneously.

### Job lifecycle — simplified

- Dispatch: `claim_job()` finds a URL where `needs_scraping = true` and `scrape_attempts < MAX`, creates an `in_progress` job
- Success: `complete_job()` sets `needs_scraping = false`, updates `scraped_at`, deletes the job row
- Error: `complete_job()` increments `scrape_attempts`, leaves `needs_scraping = true`, deletes the job row
- Timeout (reclaim): job row is deleted, `scrape_attempts` is incremented on the URL, URL stays eligible until limit hit
- New cycle: scheduler calls `/admin/start-cycle`, all flags reset

Jobs are **deleted** on completion (success or error) rather than updated to `completed`. The jobs table is now a pure in-flight tracker — a row exists only while a scrape is actively running.

### Error attempt limit

`MAX_SCRAPE_ATTEMPTS` is an env var on the coordinator (default: 3). A URL that fails 3 times in a cycle gets `scrape_attempts = 3` and is skipped for the rest of the cycle. The next cycle resets it to 0 and tries again. This prevents a dead URL from tying up a worker all day while still retrying transient failures within the cycle.

### `scraped_by` on `scrape_results`

Since completed jobs are now deleted, the jobs table can no longer be used to count how many scrapes each worker has done. Add `scraped_by TEXT` to `scrape_results`, populated from the worker name in `complete_job()`. The `get_status()` query moves its per-worker count to:

```sql
SELECT scraped_by, COUNT(*) AS n
FROM scrape_results
WHERE scraped_by IS NOT NULL
GROUP BY scraped_by
```

`scrape_results` is never deleted, so this count is cumulative across all cycles.

---

## Summary of All Changes

### Schema (`db/init.sql` + migration)
| Change | Detail |
|---|---|
| `urls` — add `needs_scraping BOOLEAN DEFAULT true` | Cycle eligibility flag |
| `urls` — add `scrape_attempts INTEGER DEFAULT 0` | Per-cycle error counter |
| `scrape_results` — add `scraped_by TEXT` | Worker attribution, replaces jobs-based count |

### Coordinator (`coordinator/db.py`)
| Function | Change |
|---|---|
| `claim_job()` | Dispatch query uses `needs_scraping` + `scrape_attempts < MAX` instead of `scraped_at` interval; checks only `in_progress` jobs (not `pending`) |
| `complete_job()` — success path | Set `needs_scraping = false`, populate `scraped_by`, delete job row |
| `complete_job()` — error path | Increment `scrape_attempts`, leave `needs_scraping = true`, delete job row |
| `reclaim_timed_out_jobs()` | DELETE timed-out `in_progress` jobs, increment `scrape_attempts` on the URL |
| `reset_completed_jobs()` | Remove entirely — replaced by `start_cycle()` |
| `reset_failed_jobs()` | Remove entirely — subsumed into `start_cycle()` |
| `get_status()` | Per-worker count from `scrape_results.scraped_by`; add `urls_awaiting`, `scraped_today`, `scraped_all_time` fields; remove `completed`/`pending`/`failed` job counts |
| New: `start_cycle()` | `UPDATE urls SET needs_scraping = true, scrape_attempts = 0 WHERE active = true` |

### Coordinator (`coordinator/main.py`)
| Change | Detail |
|---|---|
| New env var `MAX_SCRAPE_ATTEMPTS` | Default 3, read at startup |
| New env var `CYCLE_URL_LIMIT` | Optional, limits URLs activated per cycle (replaces `SCHEDULER_TEST_LIMIT`) |
| New endpoint `POST /admin/start-cycle` | Calls `start_cycle()`, requires admin key |
| Remove `POST /admin/reset-completed` | Replaced by `/admin/start-cycle` |
| Remove `POST /admin/reset-failed` | Subsumed into `/admin/start-cycle` |

### Scheduler (`tools/scheduler.py`)
| Change | Detail |
|---|---|
| `reset_jobs()` | Replace both reset calls with single `POST /admin/start-cycle` call |
| `SCHEDULER_TEST_LIMIT` env var | Rename to `CYCLE_URL_LIMIT`, pass as query param to `/admin/start-cycle` |

### Frontend (`index.html`)
| Change | Detail |
|---|---|
| Replace "Jobs pending" stat box | Show "URLs awaiting scraping" — count from `urls WHERE needs_scraping = true AND active = true` |
| Replace "Jobs completed" stat box | Show "Scraped today" and "All time" — both from `scrape_results` |
| "Jobs in progress" stat box | Unchanged — reads from jobs table |

---

## Why This Wasn't Caught Earlier

The bug only manifests after the first full daily cycle. During initial setup, the scheduler resets jobs for the first time, and the scrape_results are old enough (or don't exist) that the interval check passes. It looked like it was working. The second cycle hit the race between fresh `scraped_at` timestamps and the blocking pending jobs simultaneously, making it impossible to dispatch.

The dedup bug (65 jobs per URL) masked how severe the pending-blocking problem was during earlier testing — the DB was wiped and restarted multiple times before a clean daily cycle completed.

---

## Manual Recovery Steps Used (May 10)

1. Deleted duplicate job rows (kept newest per url_id): `DELETE FROM jobs WHERE id NOT IN (SELECT DISTINCT ON (url_id) id FROM jobs ORDER BY url_id, id DESC)`
2. Aged out scrape_results timestamps: `UPDATE scrape_results SET scraped_at = scraped_at - interval '25 hours'`
3. Deleted remaining orphaned pending jobs: `DELETE FROM jobs WHERE status = 'pending'`

After step 3, workers immediately started picking up new work.

---

## Resolved Concerns

### 1. Deleting completed jobs breaks the "Jobs completed" counter
**Resolution:** Add `scraped_by TEXT` to `scrape_results` and move the per-worker count query there. `scrape_results` is permanent and never deleted, so counts are cumulative across all cycles.

### 2. `fail_job()` is dead code
**Resolution:** Leave it. It's harmless and may be useful later if we want to distinguish crash/timeout from no-result-posted. No action needed now.

### 3. Reclaim loop delete has a timing edge case
**Resolution:** Acceptable. The fetch subprocess is hard-killed at 120 seconds, so a result arriving after the 5-minute reclaim timeout is impossible in practice. The 404 path already handles it gracefully.

### 4. Scheduler and scrape interval are misaligned
**Resolution:** Eliminated entirely by the per-cycle flag. Eligibility is now "has the scheduler started a new cycle for this URL" not "has it been 24 hours." The scheduler defines the cycle; the flag is the handoff.

### 5. Error handling within a cycle
**Resolution:** `scrape_attempts` counter on `urls`, incremented on each failed attempt, reset to 0 by the scheduler at cycle start. `MAX_SCRAPE_ATTEMPTS` env var (default 3) caps retries per cycle. A URL that hits the limit is skipped for the rest of the cycle and gets a fresh start next cycle.

### 6. Jobs table dual role (queue vs audit log)
**Resolution:** Jobs table becomes a pure queue — rows exist only while `in_progress`, deleted on completion. `scrape_results.scraped_by` takes over the audit/attribution role. Same implementation as concern #1.

---

## Second-Pass Questions, Concerns, and Ambiguities

### 7. `scrape_interval_hours` column becomes dead weight — does it stay?

The `urls` table has `scrape_interval_hours INTEGER NOT NULL DEFAULT 24`. The entire point of this column was the dispatch query's `scraped_at` interval check, which is being removed. With the per-cycle flag, the scheduler decides when a cycle happens — the per-URL interval is no longer consulted by anything. The column would sit there unused.

**Resolution:** Leave it in the schema as metadata — it documents intent and leaves the door open for per-URL frequency in the future. Remove it from the dispatch query only. No migration required beyond not referencing it.

### 8. `sync_urls.py` sets `scrape_interval_hours = 24` and `active = true` on insert — still correct?

New URLs inserted by `sync_urls.py` will have `needs_scraping` defaulting to whatever the column default is. `DEFAULT true` means new URLs are immediately eligible mid-cycle. `DEFAULT false` means they wait up to 24h for the next cycle start.

**Resolution:** `DEFAULT true`. New URLs are immediately eligible as soon as they're inserted. Fresh coverage is more important than cycle cleanliness.

### 9. The `SCHEDULER_TEST_LIMIT` env var no longer makes sense

`SCHEDULER_TEST_LIMIT` passed `?limit=N` to `/admin/reset-completed` to trigger only a partial re-scrape during testing. With the new design, `/admin/start-cycle` flips all active URLs atomically — no natural limit parameter.

**Resolution:** Replace `SCHEDULER_TEST_LIMIT` with `CYCLE_URL_LIMIT`. If set, `start_cycle()` uses:
```sql
UPDATE urls SET needs_scraping = true, scrape_attempts = 0
WHERE active = true
  AND id IN (SELECT id FROM urls WHERE active = true ORDER BY RANDOM() LIMIT $1)
```
Same testing capability, new implementation. Update scheduler env var name and `start_cycle()` signature accordingly.

### 10. The `idx_jobs_status` index references `pending` which will no longer be written

```sql
CREATE INDEX idx_jobs_status ON jobs(status) WHERE status IN ('pending', 'in_progress');
```

With the new design, jobs are only ever created as `in_progress` and deleted on completion. The `pending` condition never matches anything.

**Resolution:** Update to `WHERE status = 'in_progress'` in the migration. Include in implementation.

### 11. The reclaim loop needs to atomically delete jobs AND increment `scrape_attempts`

The new reclaim needs the `url_id` from each timed-out job before deleting it, in order to increment `scrape_attempts`. Use a DELETE...RETURNING CTE:

```sql
WITH timed_out AS (
    DELETE FROM jobs
    WHERE status = 'in_progress'
      AND claimed_at < now() - interval '5 minutes'
    RETURNING url_id
)
UPDATE urls SET scrape_attempts = scrape_attempts + 1
WHERE id IN (SELECT url_id FROM timed_out);
```

**Resolution:** Use this exact CTE pattern — atomic, no application loop, single round-trip to DB.

### 12. `complete_job()` transaction must be carefully ordered

The sequence inside a single transaction is: **fetch job** (get `url_id`, verify it exists) → **insert scrape_result** (dedup logic) → **update urls** (`needs_scraping`/`scrape_attempts`) → **delete job**. The job row must be fetched before deletion. Edge cases to handle carefully during implementation:

- If the job row is missing (already reclaimed/deleted by the reclaim loop), raise `ValueError` as today — do not attempt to update `urls` or insert `scrape_result`
- If the `scrape_result` insert conflicts (same content, dedup), still update `urls.needs_scraping = false` and delete the job — the URL was successfully scraped even if the content didn't change
- If `urls` update fails for any reason, the whole transaction rolls back — job row stays, will be reclaimed and retried

**Resolution:** Implement with deep attention to these edge cases. Document them in code comments since they're non-obvious.

### 13. Coordinator restart mid-cycle

With `needs_scraping` in Postgres, a coordinator restart mid-cycle is completely safe — workers resume immediately picking up URLs with `needs_scraping = true`. This is an improvement over the current design.

**Resolution:** No action needed.

### 14. Status modal stats need updating

After this change: `pending` is always 0, `completed` is always 0, `failed` is always 0. The current "Jobs pending" and "Jobs completed" stat boxes become meaningless.

**Resolution:**
- Replace "Jobs pending" stat box with **"URLs awaiting scraping"** — count of `urls WHERE needs_scraping = true AND active = true`
- Replace "Jobs completed" stat box with two values: **"Scraped today"** and **"All time"** — both read from `scrape_results` filtered by `scraped_by IS NOT NULL`, with today filtered by `DATE(scraped_at) = CURRENT_DATE`
- "Jobs in progress" stays, reading from the jobs table as-is
- `get_status()` needs to return `urls_awaiting`, `scraped_today`, `scraped_all_time` in addition to existing fields
- Frontend `index.html` stat boxes need corresponding updates

---

## Todo

### Phase 1 — Schema migration
- [x] `db/init.sql` — add `needs_scraping BOOLEAN NOT NULL DEFAULT true` to `urls` table
- [x] `db/init.sql` — add `scrape_attempts INTEGER NOT NULL DEFAULT 0` to `urls` table
- [x] `db/init.sql` — add `scraped_by TEXT` to `scrape_results` table
- [x] `db/init.sql` — update `idx_jobs_status` index from `WHERE status IN ('pending', 'in_progress')` to `WHERE status = 'in_progress'`
- [x] Write migration SQL for existing live database: `ALTER TABLE urls ADD COLUMN needs_scraping BOOLEAN NOT NULL DEFAULT true; ALTER TABLE urls ADD COLUMN scrape_attempts INTEGER NOT NULL DEFAULT 0; ALTER TABLE scrape_results ADD COLUMN scraped_by TEXT; DROP INDEX idx_jobs_status; CREATE INDEX idx_jobs_status ON jobs(status) WHERE status = 'in_progress';`

### Phase 2 — Coordinator: `db.py`
- [x] `start_cycle()` — new function: `UPDATE urls SET needs_scraping = true, scrape_attempts = 0 WHERE active = true`; if `limit` arg provided, add `AND id IN (SELECT id FROM urls WHERE active = true ORDER BY RANDOM() LIMIT $1)`; return count of rows updated
- [x] `claim_job()` — rewrite dispatch query: replace `scraped_at` interval check with `AND u.needs_scraping = true AND u.scrape_attempts < $MAX`; change jobs NOT EXISTS check to `status = 'in_progress'` only (remove `pending`)
- [x] `complete_job()` — success path: add `UPDATE urls SET needs_scraping = false WHERE id = $url_id` inside transaction; add `scraped_by` to `scrape_results` INSERT; change final job update to `DELETE FROM jobs WHERE id = $job_id`
- [x] `complete_job()` — error path (text_hash is NULL): add `UPDATE urls SET scrape_attempts = scrape_attempts + 1 WHERE id = $url_id` inside transaction; change final job update to `DELETE FROM jobs WHERE id = $job_id`
- [x] `complete_job()` — dedup conflict case: ensure `needs_scraping = false` and job deletion still happen when `ON CONFLICT DO UPDATE` fires (content unchanged but scrape succeeded)
- [x] `complete_job()` — missing job edge case: if job row not found, raise `ValueError` without touching `urls` or `scrape_results` (same as today)
- [x] `reclaim_timed_out_jobs()` — replace UPDATE with DELETE...RETURNING CTE: delete timed-out `in_progress` jobs and atomically increment `scrape_attempts` on their URLs
- [x] `get_status()` — add `urls_awaiting` query: `SELECT COUNT(*) FROM urls WHERE needs_scraping = true AND active = true`
- [x] `get_status()` — add `scraped_today` query: `SELECT COUNT(*) FROM scrape_results WHERE scraped_by IS NOT NULL AND DATE(scraped_at) = CURRENT_DATE`
- [x] `get_status()` — add `scraped_all_time` query: `SELECT COUNT(*) FROM scrape_results WHERE scraped_by IS NOT NULL`
- [x] `get_status()` — move per-worker count query from `jobs.claimed_by` to `scrape_results.scraped_by`
- [x] `get_status()` — remove `pending`, `completed`, `failed` from returned jobs dict (keep only `in_progress`)
- [x] `get_status()` — return `urls_awaiting`, `scraped_today`, `scraped_all_time` in response dict
- [x] `reset_completed_jobs()` — remove function entirely
- [x] `reset_failed_jobs()` — remove function entirely

### Phase 3 — Coordinator: `main.py`
- [x] Add `MAX_SCRAPE_ATTEMPTS = int(os.environ.get("MAX_SCRAPE_ATTEMPTS", 3))` module-level constant
- [x] Add `CYCLE_URL_LIMIT` env var: `_cycle_url_limit: int | None = int(os.environ.get("CYCLE_URL_LIMIT")) if os.environ.get("CYCLE_URL_LIMIT") else None`
- [x] Pass `MAX_SCRAPE_ATTEMPTS` into `claim_job()` call
- [x] Add `POST /admin/start-cycle` endpoint: call `db.start_cycle(pool, limit=_cycle_url_limit)`, require API key, return `{"ok": True, "urls_activated": count}`
- [x] Remove `POST /admin/reset-completed` endpoint
- [x] Remove `POST /admin/reset-failed` endpoint
- [x] Update `reclaim_loop()` log message to reflect deletion rather than reclaim (e.g. "Deleted %d timed-out job(s)")

### Phase 4 — Scheduler: `tools/scheduler.py`
- [x] Rename `SCHEDULER_TEST_LIMIT` env var to `CYCLE_URL_LIMIT` (read at top of file)
- [x] Rewrite `reset_jobs()` function (rename to `start_cycle()`): replace two reset API calls with single `POST /admin/start-cycle` call; pass `?limit=CYCLE_URL_LIMIT` if set
- [x] Update startup log message to reference `CYCLE_URL_LIMIT` instead of `SCHEDULER_TEST_LIMIT`
- [x] Update `docker-compose.yml` — rename `SCHEDULER_TEST_LIMIT` env var to `CYCLE_URL_LIMIT` in scheduler service

### Phase 5 — Coordinator: `docker-compose.yml` + `.env.example`
- [x] `docker-compose.yml` — add `MAX_SCRAPE_ATTEMPTS: ${MAX_SCRAPE_ATTEMPTS:-3}` to coordinator environment
- [x] `docker-compose.yml` — add `CYCLE_URL_LIMIT: ${CYCLE_URL_LIMIT:-}` to coordinator environment
- [x] `.env.example` — add `MAX_SCRAPE_ATTEMPTS=3` with comment
- [x] `.env.example` — add `CYCLE_URL_LIMIT=` with comment explaining it limits URLs activated per cycle (testing/dev use)
- [x] `.env.example` — remove or rename `SCHEDULER_TEST_LIMIT` (was not present in .env.example, only in docker-compose)

### Phase 6 — Frontend: `index.html`
- [x] `get_status()` response shape changes — update `fetchStatus()` to read `d.jobs.in_progress` (unchanged), `d.urls_awaiting`, `d.scraped_today`, `d.scraped_all_time`
- [x] Replace "Jobs pending" stat box HTML (`stat-pending`) with "URLs awaiting scraping" (`stat-awaiting`)
- [x] Replace "Jobs completed" stat box HTML with two boxes: "Scraped today" (`stat-scraped-today`) and "All time" (`stat-scraped-alltime`)
- [x] Update `fetchStatus()` to populate `stat-awaiting` from `d.urls_awaiting`
- [x] Update `fetchStatus()` to populate `stat-scraped-today` from `d.scraped_today`
- [x] Update `fetchStatus()` to populate `stat-scraped-alltime` from `d.scraped_all_time`
- [x] Remove population of `stat-pending` and old `stat-classified` references if they change

### Phase 7 — Deploy
- [ ] Commit all changed files: `db/init.sql`, `coordinator/db.py`, `coordinator/main.py`, `tools/scheduler.py`, `docker-compose.yml`, `.env.example`, `index.html`
- [ ] Push to git remote
- [ ] On nalu01: `git pull`
- [ ] On nalu01: run migration SQL against live database (Phase 1 migration ALTER statements)
- [ ] On nalu01: `docker compose up -d --build --force-recreate coordinator scheduler`
- [ ] On nalu01: verify coordinator logs show no errors on startup
- [ ] On nalu01: manually call `POST /admin/start-cycle` once to bootstrap the new flag on all existing URLs (since the migration adds `needs_scraping DEFAULT true`, all URLs start eligible — verify count matches active URL count)
- [ ] On nalu01: verify scraper workers start picking up jobs immediately
- [ ] On nalu01: verify coordinator logs show jobs being deleted (not updated to completed) after each result
- [ ] Copy updated `index.html` to epee01 at `/home/wikiwiki/wrangling/sentimentor-web/site/`
- [ ] Verify status modal shows "URLs awaiting scraping", "Scraped today", "All time" stat boxes
- [ ] Wait for one full cycle to complete and verify scheduler calls `/admin/start-cycle`, flags reset, workers pick up work cleanly