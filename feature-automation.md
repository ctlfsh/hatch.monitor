# Sentimentor v2 — Daily Automation

> **Superseded in part:** `/admin/reset-completed` and `SCHEDULER_TEST_LIMIT` no longer exist. See `bugfix-pending.md` (cycles, `CYCLE_URL_LIMIT`) and bugfixes-updates-dec.md §6 (catch-up scheduler, alerts).

This document covers automating the daily scrape cycle and URL sync. Backups are handled separately — see `feature-backups.md` for that setup. Both must be in place before automation is fully operational.

---

## Overview

Three things need to happen every day, in this order:

| Time | What | How |
|------|------|-----|
| 2:00 AM | Database backup | systemd timer (see `feature-backups.md`) |
| 3:00 AM | URL sync + job reset | `scheduler` Docker container |

The backup runs first so it always captures a clean end-of-day snapshot before the new scrape round begins. The scheduler container handles the rest: it pulls a fresh copy of the CISA domain registry, adds any new URLs, flags any removed ones, then resets all completed and failed jobs to pending so the scraper workers pick them up automatically.

The scraper workers and sentiment worker are already running continuously — they do not need to be restarted. As soon as jobs are reset to pending, the workers start picking them up within seconds.

---

## How the Scheduler Works

The scheduler is a small Python script that runs inside a Docker container. It:

1. Sleeps until 3:00 AM (or fires on an interval in test mode — see Part 8)
2. Runs `sync_urls.py` — downloads the CISA CSV, upserts new domains, inserts new URLs
3. Calls the coordinator's `/admin/reset-completed` endpoint to reset all completed jobs to pending
4. Calls the coordinator's `/admin/reset-failed` endpoint to reset all failed jobs to pending
5. Goes back to sleep until the next run

It reuses the existing `tools` Docker image (same Python environment, same database access) so no new Dockerfile is needed. It is added as a new service in `docker-compose.yml` with `restart: unless-stopped` so it survives reboots.

The job reset goes through the coordinator API rather than hitting Postgres directly. This keeps all database logic in one place — if the jobs schema ever changes, the coordinator is the only thing that needs updating.

---

## Part 1: Add the Reset Endpoint to the Coordinator

The scheduler calls `/admin/reset-completed` to reset jobs. This endpoint supports an optional `?limit=N` query parameter for test mode, which resets only N randomly-selected completed jobs instead of all of them.

Add this endpoint to `coordinator/main.py` alongside the existing `/admin/reset-failed` endpoint:

```python
@app.post("/admin/reset-completed")
async def admin_reset_completed(
    limit: int | None = None,
    worker_name: str = Depends(require_api_key),
):
    count = await db.reset_completed_jobs(app.state.pool, limit=limit)
    log.info("worker=%s POST /admin/reset-completed reset_count=%d limit=%s", worker_name, count, limit)
    return {"ok": True, "reset_count": count}
```

Add the corresponding function to `coordinator/db.py`:

```python
async def reset_completed_jobs(pool: asyncpg.Pool, limit: int | None = None) -> int:
    async with pool.acquire() as conn:
        if limit is None:
            result = await conn.execute("""
                UPDATE jobs
                SET status = 'pending', claimed_at = NULL, completed_at = NULL, claimed_by = NULL
                WHERE status = 'completed'
            """)
        else:
            result = await conn.execute("""
                UPDATE jobs
                SET status = 'pending', claimed_at = NULL, completed_at = NULL, claimed_by = NULL
                WHERE id IN (
                    SELECT id FROM jobs WHERE status = 'completed' ORDER BY RANDOM() LIMIT $1
                )
            """, limit)
        return int(result.split()[-1])
```

When `limit` is set, the reset picks a random sample of completed jobs. This gives a representative mix of sites for testing rather than always picking the same N URLs. The limit is a maximum — if fewer completed jobs exist than the limit, all of them are reset.

After making these changes, rebuild and restart the coordinator:

```bash
docker compose build coordinator
docker compose up -d coordinator
```

Verify the endpoint exists:

```bash
curl -s -X POST -H "X-API-Key: <your-admin-key>" http://localhost:8000/admin/reset-completed
```

Expected response: `{"ok":true,"reset_count":0}` (0 if no completed jobs exist yet — that's fine).

---

## Part 2: Create the Scheduler Script

Create the script at `tools/scheduler.py`:

```bash
vim tools/scheduler.py
```

Paste the following:

```python
import os
import sys
import subprocess
import time
from datetime import datetime, timedelta, timezone

import requests

SCHEDULE_HOUR = int(os.environ.get("SCHEDULE_HOUR", "3"))
SCHEDULE_INTERVAL_HOURS = os.environ.get("SCHEDULE_INTERVAL_HOURS")
SCHEDULER_TEST_LIMIT = os.environ.get("SCHEDULER_TEST_LIMIT")
COORDINATOR_URL = os.environ["COORDINATOR_URL"]
ADMIN_KEY = os.environ["ADMIN_KEY"]


def log(msg):
    print(f"{datetime.now(timezone.utc).isoformat()} {msg}", flush=True)


def seconds_until_next_run():
    if SCHEDULE_INTERVAL_HOURS:
        return float(SCHEDULE_INTERVAL_HOURS) * 3600
    now = datetime.now(timezone.utc)
    target = now.replace(hour=SCHEDULE_HOUR, minute=0, second=0, microsecond=0)
    if now >= target:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def run_sync_urls():
    log("Running sync_urls.py ...")
    cmd = [sys.executable, "tools/sync_urls.py"]
    result = subprocess.run(cmd, capture_output=True, text=True)
    for line in result.stdout.splitlines():
        log(f"  [sync_urls] {line}")
    for line in result.stderr.splitlines():
        log(f"  [sync_urls] STDERR: {line}")
    if result.returncode != 0:
        log(f"  [sync_urls] FAILED (exit {result.returncode})")
        return False
    log("sync_urls.py complete.")
    return True


def reset_jobs():
    log("Resetting completed jobs to pending ...")
    url = f"{COORDINATOR_URL}/admin/reset-completed"
    if SCHEDULER_TEST_LIMIT:
        url += f"?limit={SCHEDULER_TEST_LIMIT}"
    resp = requests.post(url, headers={"X-API-Key": ADMIN_KEY}, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    log(f"Reset {data['reset_count']} completed job(s) to pending.")

    log("Resetting failed jobs to pending ...")
    resp = requests.post(
        f"{COORDINATOR_URL}/admin/reset-failed",
        headers={"X-API-Key": ADMIN_KEY},
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    log(f"Reset {data['reset_count']} failed job(s) to pending.")


def main():
    if SCHEDULE_INTERVAL_HOURS:
        log(f"Scheduler started in TEST MODE. Interval: every {SCHEDULE_INTERVAL_HOURS}h. "
            f"Job limit: {SCHEDULER_TEST_LIMIT or 'all'}.")
    else:
        log(f"Scheduler started. Will run daily at {SCHEDULE_HOUR:02d}:00 UTC.")

    while True:
        wait = seconds_until_next_run()
        log(f"Next run in {wait / 3600:.1f} hours.")
        time.sleep(wait)

        log("=== Daily run starting ===")
        try:
            run_sync_urls()
        except Exception as e:
            log(f"sync_urls.py raised an exception: {e}")

        try:
            reset_jobs()
        except Exception as e:
            log(f"reset_jobs raised an exception: {e}")

        log("=== Daily run complete ===")

        # sleep 60s before recalculating to avoid re-triggering immediately
        time.sleep(60)


if __name__ == "__main__":
    main()
```

Key behaviors:
- **Production mode** (`SCHEDULE_INTERVAL_HOURS` not set): sleeps until `SCHEDULE_HOUR` UTC each day (default 3:00 AM)
- **Test mode** (`SCHEDULE_INTERVAL_HOURS=1`): fires every N hours from startup, ignores `SCHEDULE_HOUR`; sync_urls.py still runs in test mode so the full pipeline including URL sync can be verified
- **Test limit** (`SCHEDULER_TEST_LIMIT=20`): passes a `?limit=20` query param to the reset endpoint, which resets only 20 randomly-selected completed jobs; limit is a maximum — if fewer exist, all are reset
- Failed jobs are always reset along with completed jobs, so no site silently drops out of the daily cycle

---

## Part 3: Verify the Tools Image Has requests

The scheduler uses `requests` to call the coordinator API. The tools image already installs `requests`, so no Dockerfile change is needed — verify:

```bash
grep requests tools/Dockerfile
```

Expected output:
```
RUN pip install --no-cache-dir psycopg2-binary requests python-dotenv
```

If it's missing, add `requests` to that `pip install` line.

---

## Part 4: Add the Scheduler Service to docker-compose.yml

Open `docker-compose.yml`:

```bash
vim docker-compose.yml
```

Add the following service block after the `tools` service, before the `volumes:` section:

```yaml
  scheduler:
    build: ./tools
    restart: unless-stopped
    depends_on:
      postgres:
        condition: service_healthy
      coordinator:
        condition: service_started
    environment:
      # DATABASE_URL is used by sync_urls.py (subprocess), not by scheduler.py itself
      DATABASE_URL: postgresql://sentimentor:${POSTGRES_PASSWORD}@postgres:5432/sentimentor
      COORDINATOR_URL: http://coordinator:8000
      ADMIN_KEY: ${ADMIN_KEY}
      SCHEDULE_HOUR: ${SCHEDULE_HOUR:-3}
      SCHEDULE_INTERVAL_HOURS: ${SCHEDULE_INTERVAL_HOURS:-}
      SCHEDULER_TEST_LIMIT: ${SCHEDULER_TEST_LIMIT:-}
    volumes:
      - ./tools:/app/tools
    working_dir: /app
    command: python tools/scheduler.py
```

`DATABASE_URL` is passed here because `sync_urls.py` runs as a subprocess and inherits the environment — `scheduler.py` itself connects only to the coordinator API and does not use it directly.

Save and close.

---

## Part 5: Configure .env

The scheduler needs the admin API key. Add or verify these lines in `.env`:

```
# Scheduler
ADMIN_KEY=<your-admin-key>
SCHEDULE_HOUR=3

# Test mode — uncomment to enable. Remove or comment out for production.
# SCHEDULE_INTERVAL_HOURS=1
# SCHEDULER_TEST_LIMIT=20
```

`ADMIN_KEY` is the key you generated in Step 3 of `deploy.md`. It must match a key in `coordinator/keys.json` with the name `admin`.

For production, leave `SCHEDULE_INTERVAL_HOURS` and `SCHEDULER_TEST_LIMIT` commented out or absent. The scheduler will run once daily at `SCHEDULE_HOUR` UTC.

For test mode, uncomment both. The scheduler will fire every hour, run the full sync, and reset only 20 randomly-selected jobs each time.

---

## Part 6: Build and Start the Scheduler

Build the updated images and start the scheduler:

```bash
docker compose build coordinator scheduler
docker compose up -d coordinator scheduler
```

Confirm the scheduler started:

```bash
docker compose ps scheduler
```

Expected output:
```
NAME                          COMMAND                  SERVICE     STATUS    PORTS
sentimentor-v2-scheduler-1    "python tools/schedu…"   scheduler   running
```

Check the logs to confirm it's running in the right mode:

```bash
docker compose logs scheduler
```

Production mode output (times will vary):
```
2026-05-07T04:12:33+00:00 Scheduler started. Will run daily at 03:00 UTC.
2026-05-07T04:12:33+00:00 Next run in 22.8 hours.
```

Test mode output:
```
2026-05-07T04:12:33+00:00 Scheduler started in TEST MODE. Interval: every 1.0h. Job limit: 20.
2026-05-07T04:12:33+00:00 Next run in 1.0 hours.
```

---

## Part 7: Test Mode Walkthrough

Use this to verify the full automation pipeline works before committing to a 24-hour production cycle.

### Setup

In `.env`, set:
```
SCHEDULE_INTERVAL_HOURS=1
SCHEDULER_TEST_LIMIT=20
```

**Fresh install:** if this is the first time running the system and no jobs exist yet, skip the status check below — the coordinator creates jobs on-demand when workers request work, so no reset is needed to start the first cycle. `SCHEDULER_TEST_LIMIT` only limits the reset step, not initial job creation.

**Existing data:** if jobs from a prior scrape round exist, make sure they are in `completed` state before proceeding. Check:

```bash
curl -s -H "X-API-Key: <your-admin-key>" http://localhost:8000/status | python3 -m json.tool
```

`jobs.pending` and `jobs.in_progress` should both be 0. If not, wait for the current round to finish.

### Restart the scheduler with test config

```bash
docker compose up -d scheduler
```

### Watch the first test cycle

```bash
docker compose logs -f scheduler
```

Within the first hour, you should see the scheduler fire, sync URLs, and reset up to 20 jobs (fewer if fewer completed jobs exist). Then watch the scraper workers pick them up:

```bash
docker compose logs -f scraper-worker-1
```

And the sentiment worker classify them:

```bash
docker compose logs -f sentiment-worker
```

A full test cycle (20 URLs scraped + classified) should complete within 30–60 minutes depending on site response times.

### Verify results in the database

Refresh the materialized view first, then query it:

```bash
docker exec -i sentimentor-v2-postgres-1 psql -U sentimentor -d sentimentor -c \
  "REFRESH MATERIALIZED VIEW mv_latest_sentiment;"

docker exec -i sentimentor-v2-postgres-1 psql -U sentimentor -d sentimentor -c \
  "SELECT label, COUNT(*) FROM mv_latest_sentiment GROUP BY label;"
```

You should see both `neutral` and `partisan` rows. The random sample gives a representative mix of sites.

### Switch back to production mode

Once satisfied, comment out the test variables in `.env`:

```
# SCHEDULE_INTERVAL_HOURS=1
# SCHEDULER_TEST_LIMIT=20
```

Then restart the scheduler:

```bash
docker compose up -d scheduler
```

Confirm it switched back:

```bash
docker compose logs scheduler | tail -5
```

Should show: `Scheduler started. Will run daily at 03:00 UTC.`

---

## Part 8: Verify the First Production Run

After 3:00 AM UTC on the first production night, check that the run completed:

```bash
docker compose logs scheduler
```

You should see output like:

```
2026-05-08T03:00:00+00:00 === Daily run starting ===
2026-05-08T03:00:00+00:00 Running sync_urls.py ...
2026-05-08T03:00:01+00:00   [sync_urls] Fetching CISA CSV from https://...
2026-05-08T03:00:03+00:00   [sync_urls] Fetched 1342 total rows from CISA
2026-05-08T03:00:03+00:00   [sync_urls] Filtered to 487 rows ("Federal - Executive")
2026-05-08T03:00:03+00:00   [sync_urls] Domains upserted:  487
2026-05-08T03:00:03+00:00   [sync_urls] URLs inserted:     2
2026-05-08T03:00:03+00:00   [sync_urls] URLs already exist:485
2026-05-08T03:00:03+00:00   [sync_urls] All known domains seen in this CISA pull.
2026-05-08T03:00:03+00:00 sync_urls.py complete.
2026-05-08T03:00:03+00:00 Resetting completed jobs to pending ...
2026-05-08T03:00:03+00:00 Reset 487 completed job(s) to pending.
2026-05-08T03:00:03+00:00 Resetting failed jobs to pending ...
2026-05-08T03:00:03+00:00 Reset 3 failed job(s) to pending.
2026-05-08T03:00:03+00:00 === Daily run complete ===
2026-05-08T03:00:03+00:00 Next run in 24.0 hours.
```

---

## Part 9: Confirm the Full Daily Schedule

With both the backup (from `feature-backups.md`) and the scheduler container in place, the full daily cycle is:

| Time (UTC) | Action | Mechanism |
|------------|--------|-----------|
| 2:00 AM | `pg_dump` → gzip → rsync to epee01 | systemd timer on nalu01 |
| 3:00 AM | CISA sync + job reset (completed + failed) | `scheduler` container |
| 3:00 AM+ | Scraper workers pick up ~487 pending jobs | scraper-worker-1, scraper-worker-2 (always running) |
| Throughout day | Sentiment worker classifies results as they arrive | sentiment-worker (always running) |

The backup always runs before the reset, so every backup captures the completed state of the previous day's scrape before new jobs begin.

---

## Troubleshooting

### Scheduler shows "Next run in 22.8 hours" but never fires

Check that the container stayed running overnight:

```bash
docker compose ps scheduler
```

If it shows `exited`, check why:

```bash
docker compose logs scheduler
```

Common cause: the container was stopped with `docker compose down` and not restarted. The `restart: unless-stopped` policy handles reboots but not explicit `down` commands. After a `docker compose down`, always bring the scheduler back up:

```bash
docker compose up -d scheduler
```

### sync_urls.py fails with a network error

The CISA CSV is fetched from GitHub. If nalu01 loses internet access briefly, `sync_urls.py` exits with an error — the scheduler logs it and continues to the job reset step, so scraping still resumes even if the URL sync fails. The next night it will try again.

Check the logs for the specific error:

```bash
docker compose logs scheduler | grep "STDERR\|FAILED\|ERROR"
```

### Jobs not being reset (reset count shows 0)

This means no jobs had `status = 'completed'` when the reset ran — likely the previous scrape round hadn't finished yet. This is expected if a full scrape takes longer than 24 hours (possible with many timeouts). The workers will continue until all jobs complete; the next night's reset will pick them all up.

To check current job status:

```bash
curl -H "X-API-Key: <your-admin-key>" http://localhost:8000/status
```

### New domains not appearing after sync

`sync_urls.py` inserts new URLs but does not automatically create jobs for them. Jobs are created on-demand by the coordinator's `/work` endpoint when a scraper worker asks for work — the coordinator queries for URLs that have no pending or in-progress job and haven't been scraped recently. New URLs have never been scraped, so they qualify immediately and will be picked up in the same round as the reset.

If you want to confirm a new domain was added:

```bash
docker exec -i sentimentor-v2-postgres-1 psql -U sentimentor -d sentimentor -c \
  "SELECT url, created_at FROM urls ORDER BY created_at DESC LIMIT 10;"
```

### Scheduler container restarts at 3:00 AM exactly

If the container crashes during a run and Docker restarts it, it recalculates the next 3:00 AM and sleeps again — it will not re-run until the following night. This is intentional to avoid partial double-runs. Check the logs to see what caused the crash.

### reset-completed returns 401 Unauthorized

The `ADMIN_KEY` in `.env` doesn't match any key in `coordinator/keys.json`, or the key exists but the coordinator hasn't reloaded it. Check:

```bash
docker compose logs coordinator | grep "Keys reloaded"
cat coordinator/keys.json | python3 -m json.tool
```

If the key is missing from `keys.json`, add it and reload:

```bash
docker compose exec coordinator kill -HUP 1
```

---

## Notes and Future Work

### Scrape cycle overrun alerting — deferred

If the previous day's scrape hasn't finished when the 3:00 AM reset fires, `reset_count` will be 0 — meaning nothing was reset and no new scrape round started. This is correct behavior (in-progress jobs are left alone) but currently silent. A future management/status UI should surface this condition. Consider storing a `scheduler_runs` table with each run's timestamp, reset count, and sync outcome as a foundation for that UI.

### Daily run failure alerting — deferred

If `sync_urls.py` crashes or the coordinator is unreachable at 3:00 AM, the scheduler logs the error but nothing notifies you. A future status UI or webhook integration (e.g. Healthchecks.io) should alert on missed or failed runs. The `scheduler_runs` table suggested above would serve this purpose.

### The coordinator has no role-based auth — worth knowing

`require_api_key` only checks that the key exists in `keys.json` — it does not check which worker the key belongs to. Any valid key (including scraper worker keys) can technically call `/admin/reset-completed`. In practice this doesn't matter since workers never call admin endpoints, but worth knowing if stricter access control is added later.

### `sync_urls.py` load_dotenv behavior inside Docker — no action needed

The script calls `load_dotenv()` and looks for `.env` at `../../.env` relative to the script. Inside Docker this path doesn't exist, but since `DATABASE_URL` is already set as a container environment variable, `load_dotenv()` doesn't override it. Safe as-is.

---

## Implementation To-Do List

### Phase 1: Coordinator Changes

- [x] Open `coordinator/main.py`
- [x] Add the `/admin/reset-completed` endpoint with optional `limit: int | None = None` query parameter (as shown in Part 1)
- [x] Open `coordinator/db.py`
- [x] Add the `reset_completed_jobs(pool, limit=None)` function with the conditional `LIMIT` branch (as shown in Part 1)
- [x] Rebuild and restart the coordinator: `docker compose build coordinator && docker compose up -d coordinator`
- [x] Verify the endpoint responds: `curl -s -X POST -H "X-API-Key: <admin-key>" http://localhost:8000/admin/reset-completed`
- [x] Confirm response is `{"ok":true,"reset_count":0}` (or the actual count if completed jobs exist)

### Phase 2: Scheduler Script

- [x] Create `tools/scheduler.py` with the full script from Part 2
- [x] Confirm the script handles both production mode (`SCHEDULE_HOUR`) and test mode (`SCHEDULE_INTERVAL_HOURS`) in `seconds_until_next_run()`
- [x] Confirm `reset_jobs()` calls both `/admin/reset-completed` and `/admin/reset-failed` in sequence
- [x] Confirm `SCHEDULER_TEST_LIMIT` is appended as `?limit=N` to the reset-completed URL when set

### Phase 3: Tools Image Verification

- [x] Run `grep requests tools/Dockerfile` and confirm `requests` is in the `pip install` line
- [x] If missing, add `requests` to the install line in `tools/Dockerfile` (already present, no change needed)

### Phase 4: docker-compose.yml Update

- [x] Open `docker-compose.yml`
- [x] Add the `scheduler` service block from Part 4 after the `tools` service, before `volumes:`
- [x] Confirm the block includes: `DATABASE_URL`, `COORDINATOR_URL`, `ADMIN_KEY`, `SCHEDULE_HOUR`, `SCHEDULE_INTERVAL_HOURS`, `SCHEDULER_TEST_LIMIT`
- [x] Confirm the inline comment on `DATABASE_URL` explaining it is used by `sync_urls.py` subprocess
- [x] Confirm `depends_on` includes both `postgres` (healthy) and `coordinator` (started)
- [x] Save and close

### Phase 5: .env Configuration

- [x] Open `.env`
- [x] Confirm `ADMIN_KEY` is already present (it should be from the original deploy setup)
- [x] Confirm `SCHEDULE_HOUR=3` is set (or add it)
- [x] Add the two test mode variables as commented-out lines: `# SCHEDULE_INTERVAL_HOURS=1` and `# SCHEDULER_TEST_LIMIT=20`
- [x] Save and close

### Phase 6: Build and Start

- [x] Build both updated images: `docker compose build coordinator scheduler`
- [x] Start both: `docker compose up -d coordinator scheduler`
- [x] Run `docker compose ps scheduler` and confirm status is `running`
- [x] Run `docker compose logs scheduler` and confirm the correct mode is logged (production or test)

### Phase 7: Test Mode Verification

- [x] Set `SCHEDULE_INTERVAL_HOURS=1` and `SCHEDULER_TEST_LIMIT=20` in `.env`
- [x] Restart the scheduler: `docker compose up -d scheduler`
- [x] Confirm test mode log output: `Scheduler started in TEST MODE. Interval: every 1.0h. Job limit: 20.`
- [x] Wait for the first cycle to fire (within 1 hour)
- [x] Confirm scheduler logs show sync_urls.py ran successfully (fetched 1341 rows, 2 new URLs found)
- [x] Confirm scheduler logs show completed jobs reset (5 reset) and failed jobs reset (0)
- [x] Confirm `docker compose logs scraper-worker-1` shows new jobs being picked up
- [x] Confirm `docker compose logs sentiment-worker` shows classifications happening
- [ ] Wait for the test cycle to finish (30–60 minutes)
- [ ] Refresh the materialized view and confirm both `neutral` and `partisan` results exist:
  ```bash
  docker exec -i sentimentor-v2-postgres-1 psql -U sentimentor -d sentimentor -c "REFRESH MATERIALIZED VIEW mv_latest_sentiment;"
  docker exec -i sentimentor-v2-postgres-1 psql -U sentimentor -d sentimentor -c "SELECT label, COUNT(*) FROM mv_latest_sentiment GROUP BY label;"
  ```
- [ ] Optionally run 1–2 more test cycles to confirm the scheduler repeats correctly

### Phase 8: Switch to Production Mode

- [x] Comment out `SCHEDULE_INTERVAL_HOURS` and `SCHEDULER_TEST_LIMIT` in `.env`
- [x] Restart the scheduler: `docker compose up -d scheduler`
- [x] Confirm production mode log output: `Scheduler started. Will run daily at 03:00 UTC.`
- [x] Update `deploy.md` Step 8 to include `scheduler` in the `docker compose up -d` command`

### Phase 9: First Production Run Verification (night of deployment)

- [ ] After 3:00 AM UTC, check scheduler logs: `docker compose logs scheduler`
- [ ] Confirm sync_urls.py ran and reported domain/URL counts
- [ ] Confirm completed jobs were reset
- [ ] Confirm failed jobs were reset
- [ ] Confirm scraper workers picked up new jobs within seconds of the reset
- [ ] Check `/status` endpoint to confirm `jobs.pending` is non-zero and workers are active
