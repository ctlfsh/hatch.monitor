# Status Display Fixes & Scrape Count Accuracy

## Background

After deploying the per-cycle flag architecture (bugfix-pending.md), the system status modal
revealed several inaccuracies in how scrape counts were being reported. This document covers
the diagnosis, decisions, and full implementation plan.

---

## Problems Identified

### 1. "URLs awaiting scraping" includes exhausted URLs

The `urls_awaiting` count queries:
```sql
SELECT COUNT(*) FROM urls WHERE needs_scraping = true AND active = true
```

But URLs that have hit `MAX_SCRAPE_ATTEMPTS` (default 3) still have `needs_scraping = true` —
they just can't be dispatched. The dispatch query correctly excludes them with
`AND scrape_attempts < MAX_SCRAPE_ATTEMPTS`, but the status count doesn't. Result: 509 URLs
showing as "awaiting" when the scrapers were actually done with them for this cycle.

**Fix:** Add `AND scrape_attempts < MAX_SCRAPE_ATTEMPTS` to the `urls_awaiting` query.

### 2. Scrape counts inflated by retry attempts

`scraped_by` attribution and the "Scraped today" / "All time" counts were reading from
`scrape_results` — one row per attempt. A URL that times out 3 times generates 3 rows,
inflating every count by the retry factor. On May 11, 1,523 of ~1,800 error rows were
`fetch timed out after 60s` — the same 509 URLs failing 3× each.

**Fix:** Count resolved URL-jobs, not rows. A URL is "resolved" when it either returns
data (success) or exhausts its retry attempts (failure). Each resolution counts once,
regardless of how many attempts it took.

### 3. "Scraped today" breaks at UTC midnight mid-cycle

The scheduler fires at 1300 UTC. A cycle that starts at 1300 UTC on day N and runs through
the night crosses the UTC date boundary. Scrapes after midnight UTC on day N+1 drop off
the "today" count even though they belong to the same cycle.

**Fix:** Replace "Scraped today" with "Total this run" — scoped to the current cycle, not
the UTC calendar day.

### 4. No "run started" in the status bar

The schedule bar showed "Last scrape" and "Next run" but not when the current cycle began.
This makes it hard to know how far into a cycle you are.

**Fix:** Add "Run started" to the schedule bar, derived from the `cycle_state` table.

### 5. No breakdown of good vs. failed scrapes

The count boxes showed a single number with no indication of how many sites returned
actual content vs. how many errored out. After a cycle where 509 sites timed out, there
was no way to see this in the UI without querying the DB directly.

**Fix:** Add "good" (green) and "failed" (red) sub-entries to both "Total this run" and
"All time" boxes.

---

## Definitions

### "Resolved" URL-job
A URL is resolved in a cycle when it reaches a terminal state:
- **Good:** `text_hash IS NOT NULL` — scrape returned actual page content
- **Failed:** `error IS NOT NULL` — scrape errored out (timeout, navigation error, etc.)

Note: a URL can be both — if it fails twice then succeeds on the third attempt, it has
error rows AND a success row. The success row takes precedence; the URL counts as "good."

### "Total this run"
Count of distinct URLs resolved during the current cycle (identified by `cycle_started_at`).
- **Good:** distinct url_ids with at least one row where `text_hash IS NOT NULL`
- **Failed:** distinct url_ids with NO row where `text_hash IS NOT NULL` (all attempts errored)

### "Total all time"
Count of resolved URL-jobs across all cycles — grows by ~N each cycle where N is the number
of active URLs. Not deduplicated by URL; a URL scraped successfully in 10 cycles counts 10.
- **Good:** URL-jobs where at least one attempt in that cycle had `text_hash IS NOT NULL`
- **Failed:** URL-jobs where all attempts in that cycle errored

### Per-worker "jobs completed"
Count of distinct url_ids attributed to that worker in `scrape_results.scraped_by`. Not
row count — a URL that a worker retried 3× counts as 1 job for that worker.

---

## Cycle Identity Problem

To scope counts to "this run" vs. "all time", we need to know which cycle each
`scrape_results` row belongs to. The table currently has no cycle identifier.

### Options considered

1. **Derive from `scraped_at` and `SCHEDULE_HOUR`** — a cycle runs from 13:00 UTC day N to
   13:00 UTC day N+1. Group scrapes by which window they fall in. Fragile if the schedule
   changes, and breaks if the coordinator restarts and recomputes the window differently.

2. **`cycle_date` column on `scrape_results`** — stamp a date on insert. Simple but loses
   sub-day precision and still requires knowing the schedule.

3. **`cycle_started_at TIMESTAMPTZ` on `scrape_results`** — stamp the exact timestamp of
   the current cycle start on every insert. Explicit, durable, survives schedule changes.
   Chosen approach.

### Why a `cycle_state` table

`cycle_started_at` needs to survive coordinator restarts mid-cycle. If stored only in
memory (`app.state`), a restart would lose it and new `scrape_results` rows would get
a different (wrong) timestamp, splitting the cycle's data across two values.

**Solution:** A single-row `cycle_state` table in Postgres. `start_cycle()` upserts into
it. On coordinator startup, `cycle_started_at` is read from `cycle_state` and stored in
`app.state`. All `complete_job()` calls use `app.state.cycle_started_at`.

---

## Summary of All Changes

### Schema (`db/init.sql` + migration)

| Change | Detail |
|---|---|
| `scrape_results` — add `cycle_started_at TIMESTAMPTZ` | Cycle identity stamp on every result row |
| New table `cycle_state` | Single-row table: `cycle_started_at`, `cycle_started_by` |

### Coordinator (`coordinator/db.py`)

| Function | Change |
|---|---|
| `start_cycle()` | Upsert into `cycle_state` with current timestamp and `started_by` arg |
| New: `get_cycle_state()` | Read `cycle_state`, return `cycle_started_at` (or None if no cycle yet) |
| `complete_job()` | Accept `cycle_started_at` arg, stamp on `scrape_results` insert |
| `get_status()` — `urls_awaiting` | Add `AND scrape_attempts < MAX_SCRAPE_ATTEMPTS` |
| `get_status()` — this run counts | Query `scrape_results WHERE cycle_started_at = $1` grouped by url_id; total/good/failed |
| `get_status()` — all time counts | Same without cycle filter; total/good/failed |
| `get_status()` — per-worker count | COUNT(DISTINCT url_id) per scraped_by, not COUNT(*) |
| `get_status()` — remove `scraped_today` | Replaced by `this_run` |

### Coordinator (`coordinator/main.py`)

| Change | Detail |
|---|---|
| On startup | Read `cycle_started_at` from `cycle_state`, store in `app.state.cycle_started_at` |
| `start_cycle` endpoint | After `db.start_cycle()`, update `app.state.cycle_started_at` |
| `post_result` | Pass `app.state.cycle_started_at` into `db.complete_job()` |
| `/public/status` response | Add `cycle_started_at` field |

### Frontend (`index.html`)

| Change | Detail |
|---|---|
| Schedule bar | Add "Run started" from `d.cycle_started_at` alongside "Last scrape" and "Next run" |
| Replace "Scraped today" box | "Total this run" with good (green) / failed (red) sub-entries |
| "All time" box | Add good (green) / failed (red) sub-entries |
| Per-worker "Jobs completed" | Now distinct url_ids — no JS change needed, server handles it |

---

## Status Box Layout (proposed)

```
[ URLs awaiting scraping ]  [ Jobs in progress ]  [ Total this run ]  [ All time ]
        885                          2                   322               2,847
                                                    good  281  ●          good 2,204 ●
                                                    failed 41  ●          failed 643 ●
```

---

## get_status() Query Design

### urls_awaiting
```sql
SELECT COUNT(*) FROM urls
WHERE needs_scraping = true AND active = true AND scrape_attempts < $MAX_SCRAPE_ATTEMPTS
```

### this_run totals
```sql
WITH resolved AS (
    SELECT
        url_id,
        bool_or(text_hash IS NOT NULL) AS has_success
    FROM scrape_results
    WHERE cycle_started_at = $cycle_started_at
    GROUP BY url_id
)
SELECT
    COUNT(*)                          AS total,
    COUNT(*) FILTER (WHERE has_success)  AS good,
    COUNT(*) FILTER (WHERE NOT has_success) AS failed
FROM resolved
```

### all_time totals
```sql
WITH resolved AS (
    SELECT
        cycle_started_at,
        url_id,
        bool_or(text_hash IS NOT NULL) AS has_success
    FROM scrape_results
    WHERE cycle_started_at IS NOT NULL
    GROUP BY cycle_started_at, url_id
)
SELECT
    COUNT(*)                             AS total,
    COUNT(*) FILTER (WHERE has_success)  AS good,
    COUNT(*) FILTER (WHERE NOT has_success) AS failed
FROM resolved
```

### per-worker count
```sql
SELECT scraped_by, COUNT(DISTINCT url_id) AS n
FROM scrape_results
WHERE scraped_by IS NOT NULL
GROUP BY scraped_by
```

---

## Migration SQL (for existing live database)

```sql
ALTER TABLE scrape_results ADD COLUMN cycle_started_at TIMESTAMPTZ;

CREATE TABLE cycle_state (
    id              INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    cycle_started_at TIMESTAMPTZ NOT NULL,
    cycle_started_by TEXT NOT NULL DEFAULT 'scheduler'
);
```

The `id = 1` constraint enforces the single-row invariant at the DB level.
Existing `scrape_results` rows will have `cycle_started_at = NULL` — they are treated
as pre-migration historical data and excluded from "all time" counts until a new cycle
runs and stamps them correctly.

---

## Todo

### Phase 1 — Schema
- [x] `db/init.sql` — add `cycle_started_at TIMESTAMPTZ` to `scrape_results` table
- [x] `db/init.sql` — add `cycle_state` table with single-row constraint (`id INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1)`, `cycle_started_at TIMESTAMPTZ NOT NULL`, `cycle_started_by TEXT NOT NULL DEFAULT 'scheduler'`)
- [x] Write migration SQL for live database:
  ```sql
  ALTER TABLE scrape_results ADD COLUMN cycle_started_at TIMESTAMPTZ;
  CREATE TABLE cycle_state (
      id               INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
      cycle_started_at TIMESTAMPTZ NOT NULL,
      cycle_started_by TEXT NOT NULL DEFAULT 'scheduler'
  );
  ```

### Phase 2 — `coordinator/db.py`
- [x] `start_cycle()` — add `started_by: str = "manual"` parameter; upsert into `cycle_state` with `now()` and `started_by`; return `(count, cycle_started_at)` tuple so caller can update app state
- [x] New `get_cycle_state()` — `SELECT cycle_started_at, cycle_started_by FROM cycle_state WHERE id = 1`; return dict or `None` if no row
- [x] `complete_job()` — add `cycle_started_at: datetime | None` parameter; stamp it on all `scrape_results` inserts (both success and error paths)
- [x] `get_status()` — add `cycle_started_at: datetime | None` and `max_scrape_attempts: int` parameters
- [x] `get_status()` — `urls_awaiting` query: add `AND scrape_attempts < $max_scrape_attempts`
- [x] `get_status()` — add `this_run` query: CTE grouping `scrape_results` by `url_id` WHERE `cycle_started_at = $cycle_started_at`; return `{total, good, failed}` (0s if `cycle_started_at` is None)
- [x] `get_status()` — add `all_time` query: CTE grouping `scrape_results` by `(cycle_started_at, url_id)` WHERE `cycle_started_at IS NOT NULL`; return `{total, good, failed}`
- [x] `get_status()` — per-worker query: change from `COUNT(*)` to `COUNT(DISTINCT url_id)` grouped by `scraped_by`
- [x] `get_status()` — remove `scraped_today` and `scraped_all_time` fields from return dict
- [x] `get_status()` — add `this_run` and `all_time` dicts to return value
- [x] `get_status()` — add `cycle_started_at` to return value (ISO string or None)

### Phase 3 — `coordinator/main.py`
- [x] Lifespan startup: call `db.get_cycle_state()` inside `try/except` — on success store `app.state.cycle_started_at`; on exception (table missing pre-migration) log warning and set `app.state.cycle_started_at = None`
- [x] `POST /admin/start-cycle` endpoint: add optional `started_by: str = "manual"` query param; pass to `db.start_cycle()`; update `app.state.cycle_started_at` from returned tuple
- [x] `tools/scheduler.py` — update `start_cycle()` call to pass `?started_by=scheduler` query param in the HTTP request
- [x] `POST /result` endpoint: pass `app.state.cycle_started_at` into `db.complete_job()` call
- [x] `GET /public/status` endpoint: pass `app.state.cycle_started_at` and `MAX_SCRAPE_ATTEMPTS` into `db.get_status()` call; add `cycle_started_at` to response dict
- [x] `GET /status` endpoint (private): pass `app.state.cycle_started_at` and `MAX_SCRAPE_ATTEMPTS` into `db.get_status()` call

### Phase 4 — `index.html`
- [x] CSS — add `.stat-sub` rule: `margin-top: 0.5rem; display: flex; flex-direction: column; gap: 0.2rem; font-size: 0.75rem;`
- [x] CSS — add `.stat-sub-good` rule: `color: #2c7a4b;`
- [x] CSS — add `.stat-sub-failed` rule: `color: #c0392b;`
- [x] Schedule bar HTML — add `<span id="stat-cyclestart">Run started: —</span>` as first item in `#status-schedule`
- [x] Replace "Scraped today" stat box HTML with "Total this run" box: `id="stat-thisrun"` for main value, plus `<div class="stat-sub"><span class="stat-sub-good" id="stat-thisrun-good"></span><span class="stat-sub-failed" id="stat-thisrun-failed"></span></div>`
- [x] "All time" stat box HTML — add `<div class="stat-sub"><span class="stat-sub-good" id="stat-alltime-good"></span><span class="stat-sub-failed" id="stat-alltime-failed"></span></div>` below existing value
- [x] `fetchStatus()` — add population of `stat-cyclestart` from `d.cycle_started_at` (format with `toLocaleString()`, show "—" if null)
- [x] `fetchStatus()` — replace `stat-scraped-today` population with `stat-thisrun` from `d.this_run.total`
- [x] `fetchStatus()` — populate `stat-thisrun-good` from `d.this_run.good` with `● good NNN` format
- [x] `fetchStatus()` — populate `stat-thisrun-failed` from `d.this_run.failed` with `● failed NNN` format
- [x] `fetchStatus()` — update `stat-scraped-alltime` to read from `d.all_time.total`
- [x] `fetchStatus()` — populate `stat-alltime-good` from `d.all_time.good` with `● good NNN` format
- [x] `fetchStatus()` — populate `stat-alltime-failed` from `d.all_time.failed` with `● failed NNN` format

### Phase 5 — Deploy
- [ ] Commit all changed files: `db/init.sql`, `coordinator/db.py`, `coordinator/main.py`, `tools/scheduler.py`, `index.html`
- [ ] Push to git remote
- [ ] On nalu01: `git pull`
- [ ] On nalu01: run migration SQL against live database: `docker compose exec postgres psql -U sentimentor -d sentimentor -c "ALTER TABLE scrape_results ADD COLUMN cycle_started_at TIMESTAMPTZ; CREATE TABLE cycle_state (id INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1), cycle_started_at TIMESTAMPTZ NOT NULL, cycle_started_by TEXT NOT NULL DEFAULT 'scheduler');"`
- [ ] On nalu01: `docker compose up -d --build --force-recreate coordinator scheduler`
- [ ] On nalu01: verify coordinator logs show no errors on startup (cycle_state read succeeds)
- [ ] On nalu01: verify next scrape result POST logs show `cycle_started_at` being stamped
- [ ] Copy updated `index.html` to epee01 at `/home/wikiwiki/wrangling/sentimentor-web/site/`
- [ ] Verify status modal shows "Run started", "Total this run" with good/failed sub-entries, "All time" with good/failed sub-entries
- [ ] Wait for scheduler to fire and call `POST /admin/start-cycle?started_by=scheduler`; verify `cycle_state` row updates and "Total this run" resets to 0

---

## Questions, Concerns, and Ambiguities

### 1. `cycle_started_at` is NULL on coordinator startup before first cycle

On a fresh deploy (or after `docker compose down -v`), `cycle_state` is empty. The coordinator
reads `None` from `get_cycle_state()` and stores `None` in `app.state.cycle_started_at`.
When a scraper posts a result before the first `start_cycle` call, `complete_job()` will
stamp `NULL` into `scrape_results.cycle_started_at`.

Those rows will be excluded from "all time" counts (the query filters `WHERE cycle_started_at IS NOT NULL`)
and from "this run" counts (no matching cycle). The scrape is still stored and sentiment still
runs on it — but it won't appear in the status box counts.

**Resolution:** Acceptable as-is. The normal flow always has the scheduler call `start_cycle`
before workers start scraping. The status modal showing 0 for "Total this run" is a visible
signal if something is wrong. No code change needed.

### 2. Per-worker count uses `COUNT(DISTINCT url_id)` across all time — attribution can be split

If scraper-1 scrapes a URL on cycle 1 and scraper-2 scrapes the same URL on cycle 2, both
workers get credit in the all-time per-worker count. That's correct — each did the work in
their respective cycle.

But if scraper-1 fails twice and scraper-2 succeeds on a retry (unlikely since workers claim
independently, but possible), both get credit for the same url_id in the same cycle. The
count is slightly inflated in that rare case.

**Resolution:** Acceptable — the per-worker count is informational, not an audit trail. No
code change needed.

### 3. `get_status()` now needs `cycle_started_at` and `max_scrape_attempts` passed in

Currently `get_status()` takes only `pool`. The new signature needs two more args. This means
the call sites in `main.py` need to pass them. The `get_public_status` endpoint and the private
`get_status` endpoint both call `db.get_status()` — both need updating.

**Resolution:** Pass `app.state.cycle_started_at` and `MAX_SCRAPE_ATTEMPTS` from `main.py`
into both call sites. Straightforward — included in Phase 3 Todo.

### 4. "Total this run" will show 0 between cycles

After a cycle completes and before the next `start_cycle` fires, "Total this run" correctly
shows the completed cycle's final count (good + failed = ~total active URLs). Once `start_cycle`
fires, `app.state.cycle_started_at` updates to the new timestamp and "Total this run" drops
to 0 immediately — then climbs as scrapers work through the cycle.

**Resolution:** Correct and desirable behavior — the drop to 0 is a clear visual signal that
a new cycle has started. No action needed.

### 5. "All time" good/failed counts exclude pre-migration historical data

Existing `scrape_results` rows (from before this migration) have `cycle_started_at = NULL`
and are excluded from all time counts. This means "All time" starts from zero on the first
post-migration cycle, not from the historical total.

**Resolution:** Non-issue — `docker compose down -v` was already run, so there is no
pre-migration data on the live system. "All time" starts clean. No action needed.

### 6. The `scraped_all_time` field is being removed from `get_status()`

The old `scraped_all_time` counted all `scrape_results` rows where `scraped_by IS NOT NULL`,
including retries. The new `all_time.total` counts resolved URL-jobs. These will be different
numbers. The old field was already misleading; the new one is more meaningful.

**Resolution:** Remove it — no backward compatibility concern since the frontend is being
updated simultaneously. Included in Phase 2 Todo.

### 7. Status box layout: "Jobs in progress" box stays but becomes less interesting

With jobs deleted on completion, `in_progress` is typically 0-2 (one per active scraper).
It's still useful as a liveness check — if it's 0 and "URLs awaiting" is > 0, something
is wrong.

**Resolution:** Keep it — it's a useful health indicator. No change needed.

### 8. `scraped_by` on error rows vs. success rows for per-worker count

`scraped_by` is set on every `scrape_results` insert — both error rows and success rows.
`COUNT(DISTINCT url_id)` per worker will count a URL for whichever worker's attempt is
in the table for that url_id. If a URL has 2 error rows from scraper-1 and 1 success from
scraper-2, both workers appear for that url_id.

**Resolution:** Acceptable — informational only, not an audit trail. No code change needed.

### 9. Schedule bar has three items now — may be tight on mobile

"Run started · Last scrape · Next run" is three timestamps in a flex row. The current CSS
uses `gap: 2rem` and `font-size: 0.8rem`. On narrow screens this may wrap awkwardly.

**Resolution:** `flex-wrap: wrap` is already the default behavior — it'll wrap gracefully.
No CSS change needed; verify visually after implementation.

---

## Second-Pass Questions, Concerns, and Ambiguities

### 10. "Resolved" definition doesn't account for URLs that are mid-cycle with no results yet

The "Total this run" query counts URLs that appear in `scrape_results` with `cycle_started_at = $current`. But a URL that is currently `in_progress` (job claimed, scraper working on it) has no `scrape_results` row yet — it won't appear in the count until the result is posted. This is correct: it's not resolved yet. But it means `urls_awaiting + in_progress + this_run.total` won't always add up to the total active URL count mid-cycle, which could be confusing.

**Resolution:** Acceptable — the boxes are snapshots, not a closed accounting. "In progress" covers the gap. No action needed.

### 11. "Total this run" good+failed may not equal total during a cycle

A URL that has one error attempt but hasn't yet hit `MAX_SCRAPE_ATTEMPTS` is neither good nor failed — it still has `needs_scraping = true` and will be retried. It appears in `scrape_results` with `cycle_started_at` set, so it shows in `this_run.total` as "failed" (no `text_hash`), even though it may yet succeed on the next attempt.

This means mid-cycle, some URLs will be prematurely counted as "failed" and then flip to "good" when they succeed on retry. The numbers will move around during the cycle, not just grow.

**Resolution:** Acceptable — the numbers are live and will self-correct as retries succeed. The final state at cycle end will be accurate. Document this behavior so it's not mistaken for a bug.

### 12. `start_cycle()` upsert — what is `started_by` on manual calls?

The endpoint `POST /admin/start-cycle` can be called manually (e.g. to bootstrap after a fresh deploy). The `cycle_state.cycle_started_by` field should reflect whether the cycle was started by the scheduler or manually. The scheduler calls it via the HTTP endpoint with `ADMIN_KEY` — the same key used for manual calls. There's no way to distinguish them at the endpoint level without an explicit parameter.

**Resolution:** Add an optional `started_by` query param to `POST /admin/start-cycle`, defaulting to `"manual"`. The scheduler passes `started_by=scheduler` in its request. This makes `cycle_state.cycle_started_by` meaningful without requiring any auth changes.

### 13. `get_cycle_state()` called at startup — what if `cycle_state` table doesn't exist yet?

On a fresh deploy before migration is run, the table doesn't exist. The startup call to `get_cycle_state()` will throw a Postgres exception and crash the coordinator lifespan.

**Resolution:** Wrap the startup call in a try/except — if the table doesn't exist, log a warning and set `app.state.cycle_started_at = None`. This makes the coordinator resilient to being started before migration is applied. Include in Phase 3 implementation.

### 14. The private `GET /status` endpoint also calls `get_status()` — needs updating too

The Todo for Phase 3 mentions updating `post_result` and `/public/status`, but the private `GET /status` endpoint (auth-gated, used by workers/admin) also calls `db.get_status()`. If its call signature isn't updated to pass `cycle_started_at` and `max_scrape_attempts`, it will break at runtime.

**Resolution:** Update the private `/status` endpoint call site in Phase 3. Add it explicitly to the Todo.

### 15. CSS for good/failed sub-entries not yet defined

The Todo mentions "Add CSS for sub-entry styling" but the document doesn't specify what it should look like beyond "small green/red text below main value." The proposed layout shows:
```
322
good  281  ●
failed 41  ●
```
The colored dot (●) is a nice touch but needs to be in the CSS, not just the layout sketch.

**Resolution:** Implement sub-entries as a `<div class="stat-sub">` below the main value, with two `<span>` elements — one for good (color `#2c7a4b`) and one for failed (color `#c0392b`). Use a colored unicode bullet `●` or a small inline `<span>` with `border-radius: 50%`. Define `.stat-sub` in the CSS block. Specify this during Phase 4 implementation.
