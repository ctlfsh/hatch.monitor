# Sentimentor v2: Bug Fixes and Updates (Dec 2026)

Implementation plan for every finding in [`research-dec.md`](research-dec.md) §6, plus one bug
found while writing this plan (Finding 2b). Each section covers:
- the problem in depth, with file and line references
- the fix design, with code
- schema migrations
- tests and verification
- the earlier markdown docs it touches or supersedes

The full checklist is at the end ([Todo](#todo)). Open decisions are in
[Questions, Concerns, and Ambiguities](#questions-concerns-and-ambiguities). Each has a
recommendation, so implementation can go ahead with the defaults.

Line numbers refer to commit `bb6d47c` (the last commit, 2026-05-13).

---

## Run scope and environment (decided 2026-12-06)

This plan is executed **on the Mac first**. The goal is the whole stack running locally under
OrbStack, with images that build and work on this machine. Deployment to nalu01 and epee01
happens afterwards as a separate troubleshooting pass.

| Decision | Detail |
|---|---|
| **Target** | This Mac (arm64, OrbStack Docker engine 29.x). Run the full stack with `docker compose` and verify each phase against it ([Phase L](#phase-l-local-stack-on-this-mac)). |
| **Deployment boxes** | Everything that needs nalu01, epee01, systemd, Cloudflare or real multi-day data is tagged **`[ops]`**. Skip `[ops]` items in the implementation run and mark them `[skipped: ops]`. They are done later on the box. |
| **Key rotation** | Not part of the run. The existing keys in the local `.env` are used. Rotate only if a key turns out not to work. |
| **Secrets housekeeping** | Done 2026-12-06. `output.txt` moved out of the repo to `~/wrangling/sentimentor-v2-output.txt`; it still contains the keys, so treat that file as a secret. `.gitignore` extended. The README LLM prompt was discarded; its content is in `bugfix-scrapes.md`. |
| **Python** | **Stay on the current versions** (Q14). Images: coordinator, sentiment and tools on `python:3.12-slim`. The scraper uses the Playwright `v1.44.0-jammy` image's system Python, **3.10**, so scraper code must stay 3.10-compatible (no `except*`, `tomllib`, or `typing.Self`). Local test venvs use the same versions through `uv` (`uv venv --python 3.12` / `--python 3.10`). The Mac's system Python 3.14 is not used. |
| **Git** | Work on branch `dec-fixes`. Commit once per phase with explicit paths, **never `git add .` or `-A`**. Do not push. First commit: add the untracked `.gitignore`, `.github/` and the existing `.md` docs, so the repo state is real before code changes. |
| **Docker CLI** | OrbStack's CLI is not on PATH in non-interactive shells. Every shell needs `export PATH="/Applications/OrbStack.app/Contents/MacOS/xbin:$PATH"`. Running `orb` once interactively can also fix PATH permanently. The `docker compose` plugin is also not registered (`~/.docker/cli-plugins` doesn't exist), so locally use the standalone **`docker-compose`** binary from the same directory. The commands are identical apart from the hyphen. |
| **Out of scope for this run** | §7.6 URL hygiene (needs 5+ real cycles). §7.7 Playwright and stealth bump. Moving docs into `docs/` (§7.8): the banners and README are in scope, the `git mv` reorganization is not, so this plan's own paths stay valid. |

---

## 0. Summary

| # | Finding | Severity | Phase | Main files |
|---|---|---|---|---|
| 7 | Plaintext OpenRouter and admin keys in untracked files | Medium (urgent) | **0** | `output.txt`, `.claude/settings.local.json`, `.gitignore` |
| 9c | No migration tooling | Ops (prerequisite) | **1** | new `tools/migrate.py`, `db/migrations/` |
| 1 | Subprocess queue hang: every page with >64 KB HTML is reported as a timeout | **Critical** | **2** | `scraper-worker/worker.py`, new `scraper-worker/proc.py` |
| 4 | Failed navigations and 4xx/5xx/empty pages stored as successful 200s | Medium | **2** | `scraper-worker/worker.py`, `coordinator/main.py` |
| 8 | User agent claims Chrome 131 while the image ships Chromium ~125 | Low | **2** | `scraper-worker/worker.py` |
| 2 | Dedup rewrites `scraped_at`, which destroys the time series and all-time stats | High | **3** | `coordinator/db.py`, `db/migrations/001`, `003`, `tools/export_jsonl.py` |
| 2b | `mv_latest_sentiment` drops a URL whenever its latest attempt was an error | High | **3** | `db/migrations/003` |
| 3 | Partial chunk classification is never finished. Parse failures become `unknown` and then read as `neutral`. Head-of-line blocking. | High | **4** | `sentiment-worker/*`, `coordinator/*`, `db/migrations/002`, `004`, new `tools/repair_sentiment.py` |
| 8 | `unclassified` count ignores model and prompt | Low | **4** | `coordinator/db.py`, `docker-compose.yml` |
| 6 | No roles on API keys | Medium | **5** | `coordinator/main.py`, `tools/generate_key.py`, `keys.json` |
| 5 | `/public/status` is expensive, uncached and unauthenticated. Heartbeats can be spoofed. | Medium | **5** | `coordinator/main.py`, `epee01/nginx.conf` |
| 8 | `SCHEDULE_HOUR` defaults disagree. No catch-up after a missed run. | Low | **6** | `tools/scheduler.py`, `docker-compose.yml` |
| 9 | No backups, no alerting, materialized views never refreshed | Ops | **6** | `feature-backups.md`, new `tools/refresh_views.py`, `tools/scheduler.py` |
| 8 | Dead code, `utcnow`, stale config text, `sync_urls` never refreshes metadata, URLs that always fail | Low | **7** | various |
| 9 | README is an LLM prompt. Docs are stale or misleading. | Ops | **7** | `README.md`, `docs/` |

### Dependency order

```
Phase 0  secrets + live-state check + manual backup     ← do first, no code changes
Phase 1  migration tooling                              ← Phases 3–4 need it
Phase 2  scraper fixes (F1, F4, UA)                     ← independent, biggest win, ship first
Phase 3  observations data model (F2, F2b)              ← needs Phase 1; ships 001 + coordinator only
Phase 4  sentiment correctness (F3)                     ← needs Phases 1 and 3; ships 002, 003 (views), 004, export (Q16)
Phase 5  auth roles + status cache (F5, F6)             ← independent
Phase 6  scheduler, backups, alerting, view refresh     ← refresh needs Phase 3/4 views
Phase 7  cleanup and docs                               ← last
Phase 8  deploy + verification runbook                  ← per phase, see each section
```

Phase 2 can ship alone as a hotfix before anything else. It fixes the largest data loss
(about 40% of URLs failing every cycle).

---

## Phase 0: Secrets and live-state check (Finding 7)

> **Status 2026-12-06:** the repo-side part is **done**. `output.txt` is moved out of the repo
> and `.gitignore` is extended. `.claude/settings.local.json` is already covered by the global
> git ignore (`~/.config/git/ignore`). Key rotation (§0.2) is **deferred**: do it only if a key
> stops working, or when convenient on the deployment box. §0.3 and §0.4 are **`[ops]`**, done
> at the start of the deployment pass, before R1 on nalu01.

### 0.1 Problem

| File | Tracked? | Contains |
|---|---|---|
| `output.txt` | untracked, **not ignored** | the OpenRouter key `sk-or-v1-ee8f…` (twice) and the coordinator **admin** key `bdd34b58…` |
| `.claude/settings.local.json` | untracked, **not ignored** | the admin key, inside two literal `curl` allow rules |

`git log --all -S` shows neither secret has ever been committed. `.gitignore` covers only
`.env`, `coordinator/keys.json`, `*.jsonl`, `__pycache__/`, `*.pyc` and `.venv/`. One
`git add .` would push both keys to `github.com/ctlfsh/hatch.monitor`.

The OpenRouter key has been sitting in a plaintext scratch file for about 7 months. The admin
key can start or reset cycles and reload keys (and with Finding 6, every key can). Rotate both.

### 0.2 Fix

**Rotate the OpenRouter key**
1. In the OpenRouter dashboard, create a new key. Optionally set a monthly credit limit on it,
   which is cheap insurance. Then revoke `sk-or-v1-ee8f…`.
2. On nalu01, update `LLM_API_KEY` in `.env` and run
   `docker compose up -d --force-recreate sentiment-worker`.
3. Update your Mac's `.env` if you run anything locally.

**Rotate the admin key**
1. `python3 tools/generate_key.py admin` (after Phase 5 this takes a role argument; see §5).
2. On nalu01, replace the old admin entry in `coordinator/keys.json` and set `ADMIN_KEY=` in `.env`.
3. `curl -X POST -H "X-API-Key: <OLD admin key>" http://100.99.91.99:8000/admin/reload-keys`.
   Use the old key, because it is still loaded until the reload finishes. Alternatively run
   `docker compose kill -s HUP coordinator`.
4. `docker compose up -d --force-recreate scheduler`. The scheduler reads `ADMIN_KEY` at startup.

**Scrub the files**
- `output.txt` is a scratch paste buffer (old prompts, curl tests, SQL). Delete it, or keep
  the SQL snippets and drop every key. Recommendation: delete it. The useful SQL is captured
  in Phase 0.3 and `deploy.md`.
- In `.claude/settings.local.json`, remove the two allow rules containing the key, and the
  `reset-completed` one (that endpoint no longer exists). Replace them with a key-free rule
  if you want, such as `"Bash(curl -s http://localhost:8000/public/status)"`, which is already
  present.

**Harden `.gitignore`**

```gitignore
.env
coordinator/keys.json
*.jsonl
__pycache__/
*.pyc
.venv/
# added Dec 2026
.DS_Store
.claude/settings.local.json
output.txt
failed_urls.txt
*.sql.gz
```

`failed_urls.txt` is data, not code. Keep it locally for the Phase 2 verification diff.

**Optional extra guard:** enable GitHub *push protection* for secret scanning on the repo
(Settings → Code security). It blocks pushes containing recognizable tokens, and OpenRouter
keys have a distinctive `sk-or-v1-` prefix.

### 0.3 Live-state check on nalu01 (do before any deploy) `[ops]`

The system has run unattended for about 7 months. Check its state before changing anything.

```bash
ssh nalu01 && cd ~/wrangling/sentimentor-v2   # adjust path
git status && git log --oneline -1             # confirm nalu01 is on bb6d47c, note any local edits
docker compose ps
df -h / && docker system df
curl -s http://100.99.91.99:8000/healthz
curl -s http://100.99.91.99:8000/public/status | python3 -m json.tool
docker compose logs --since 48h scheduler | tail -40
docker compose logs --since 24h scraper-worker-1 | grep -E 'SUBPROCESS (TIMEOUT|OK)' | awk '{print $6}' | sort | uniq -c
```

The last command tests Finding 1 on live data. If the hypothesis is right, you will see many
`SUBPROCESS TIMEOUT` lines whose preceding `GOTO OK … elapsed=4.2s` shows the page loaded
quickly. To see one job end to end:

```bash
docker compose logs --since 24h scraper-worker-1 | grep 'job_id=<N> ' 
```

DB snapshot (save the output, because it is the "before" baseline for Phase 8):

```bash
docker compose exec -T postgres psql -U sentimentor -d sentimentor <<'SQL'
SELECT pg_size_pretty(pg_database_size('sentimentor')) AS db_size;
SELECT * FROM cycle_state;
-- schema baseline check: these columns must exist (May hand-run migrations)
SELECT table_name, column_name FROM information_schema.columns
 WHERE (table_name, column_name) IN (('urls','needs_scraping'),('urls','scrape_attempts'),
       ('scrape_results','scraped_by'),('scrape_results','cycle_started_at'));
-- per-cycle results, last 10 cycles
SELECT cycle_started_at,
       COUNT(DISTINCT url_id) FILTER (WHERE text_hash IS NOT NULL) AS ok_urls,
       COUNT(*) FILTER (WHERE text_hash IS NULL)                   AS error_rows
  FROM scrape_results GROUP BY 1 ORDER BY 1 DESC NULLS LAST LIMIT 10;
-- top errors this week
SELECT left(error, 70) AS error, COUNT(*) FROM scrape_results
 WHERE text_hash IS NULL AND scraped_at > now() - interval '7 days'
 GROUP BY 1 ORDER BY 2 DESC LIMIT 15;
-- "successes" that are really failures (Finding 4)
SELECT COUNT(*) FILTER (WHERE word_count = 0)         AS zero_word_successes,
       COUNT(*) FILTER (WHERE status_code >= 400)     AS http_error_successes
  FROM scrape_results WHERE text_hash IS NOT NULL;
-- sentiment health (Finding 3)
SELECT model, prompt_version, label, COUNT(*) FROM sentiment_runs GROUP BY 1,2,3 ORDER BY 1,2,3;
SQL
```

**Decision points:**
- If the four baseline columns are missing, the May hand-run migrations were never applied
  (`bugfix-pending.md` Todo lines 365–376, `bugfix-status.md` lines 299–308). Apply those
  ALTERs first. Phase 1's migrations assume the May schema.
- If the disk is above 80% full, prune error rows first (see §7.6), because migration 001
  copies rows.
- If the scheduler has died or is stuck, note it. Phase 6 fixes that.

### 0.4 Manual backup before touching anything `[ops]`

(Locally, the same command against the local container is a useful smoke test of the dump step.)

There is no backup system (Finding 9). Take one now and copy it off the box:

```bash
docker exec sentimentor-v2-postgres-1 pg_dump --clean --if-exists -U sentimentor sentimentor \
  | gzip > ~/sentimentor-pre-dec-fixes-$(date +%F).sql.gz
scp ~/sentimentor-pre-dec-fixes-*.sql.gz <your-mac>:~/backups/   # or epee01
```

---

## Phase L: Local stack on this Mac

This phase is the run's test bed. Bring the **unchanged** stack (`bb6d47c`) up locally, reproduce
the bugs on purpose, then implement Phases 1–7 and verify each one against the same local stack.
Having legacy data from the old code is deliberate: it exercises migration backfills and the
sentiment repair against real rows, not just an empty schema.

### L.1 Environment

```bash
export PATH="/Applications/OrbStack.app/Contents/MacOS/xbin:$PATH"
docker version --format '{{.Server.Version}} {{.Server.Arch}}'   # expect 29.x arm64
cd ~/wrangling/sentimentor-v2 && git switch -c dec-fixes
```

State checked on 2026-12-06:
- There are no existing sentimentor containers, volumes or images, and ports 5432 and 8000 are free.
- The local `.env` has all the keys, and they match `coordinator/keys.json` (`admin`, `scraper-1`, `scraper-2`, `sentiment`).
- `LLM_API_KEY` is set. `CYCLE_URL_LIMIT` is empty.

### L.2 Compose change: coordinator bind address (code change, commit with Phase L)

`docker-compose.yml:41` publishes the coordinator on `"100.99.91.99:8000:8000"`, nalu01's
Tailscale IP. That address does not exist on the Mac, so `docker compose up` fails. Make it an
env var whose default is safe:

```yaml
    ports:
      - "${COORDINATOR_BIND:-127.0.0.1}:8000:8000"
```

On nalu01, add `COORDINATOR_BIND=100.99.91.99` to its `.env` (`[ops]`; note it in `deploy.md`).
Without that line nalu01 binds to localhost and epee01's proxy breaks. Defaulting to localhost
is still the safe failure mode. Add the variable to `.env.example`, commented, with that
explanation.

Local `.env` additions (the local `.env` is gitignored, so this is not a commit):

```bash
CYCLE_URL_LIMIT=40        # keep local cycles small: scrape time and LLM spend
```

### L.3 Bring-up and baseline (old code, `bb6d47c`)

```bash
docker compose up -d postgres                       # fresh volume → init.sql runs
docker compose up -d --build coordinator
curl -s localhost:8000/healthz                      # {"ok":true}
docker compose --profile tools run --rm tools python tools/sync_urls.py --dry-run | tail -3
docker compose --profile tools run --rm tools python tools/sync_urls.py      # ~1,200 URLs from CISA
docker compose up -d --build scraper-worker-1 scraper-worker-2 sentiment-worker
```

Don't start the `scheduler` locally yet: it would fire at 13:00 UTC on its own. Phase 6 tests it
on purpose.

**Targeted baseline cycle.** Use the large sites from `bugfix-scrapes.md`, some small ones, and
some dead ones taken from `failed_urls.txt`:

```bash
source .env   # for $ADMIN_KEY
curl -s -X POST -H "X-API-Key: $ADMIN_KEY" "localhost:8000/admin/start-cycle?started_by=local-baseline&limit=0"
docker compose exec -T postgres psql -U sentimentor -d sentimentor <<'SQL'
-- sync_urls inserts with the schema default needs_scraping = true, so on a fresh DB every
-- seeded URL is already eligible before any cycle. Clear them all first (found during the run).
UPDATE urls SET needs_scraping = false;
UPDATE urls SET needs_scraping = true, scrape_attempts = 0
WHERE url IN ('https://nih.gov','https://cdc.gov','https://irs.gov','https://nasa.gov','https://hud.gov',
              'https://whitehouse.gov','https://state.gov','https://treasury.gov','https://ssa.gov')
   OR id IN (SELECT id FROM urls WHERE active ORDER BY random() LIMIT 25);
SQL
```

`limit=0` starts a cycle (it stamps `cycle_state`) that activates nothing. The UPDATE then
picks the set. **Expected on old code:**
- The big sites log `GOTO OK … elapsed=3–10s`, then `SUBPROCESS TIMEOUT … elapsed=120s`. That
  reproduces Finding 1 locally and settles the nalu01 question for good.
- Some dead domains show up as fake 200 successes (Finding 4).
- The sentiment worker classifies the small successes and produces legacy rows with no
  `chunk_count`.

Before the baseline, set **`FETCH_TIMEOUT=60`** in the local `.env` (Q25) and recreate the
scrapers. That is nalu01's May value, and it still reproduces Finding 1, because the hang lasts
until the timeout however long that is. The value stays 60 permanently, since Phase 2 makes 60
the default. Wait for `urls_awaiting` to reach 0 in `curl -s localhost:8000/public/status`:
about 9 sites × 3 attempts × 60 s across 2 workers, roughly 15 minutes.

Save the baseline:
- the §0.3 SQL snapshot output, run against the local DB
- `docker compose logs scraper-worker-1 > /private/tmp/…/baseline-scraper.log`, saved in the scratchpad (not committed)

**Make a deliberate partial sentiment set** so the Phase 4 repair has something to find:

```sql
-- Preferred: drop the last chunk of a multi-chunk set (a truncated set).
DELETE FROM sentiment_runs WHERE id = (
  SELECT max(id) FROM sentiment_runs WHERE scrape_result_id = (
    SELECT scrape_result_id FROM sentiment_runs GROUP BY 1 HAVING COUNT(*) >= 2 LIMIT 1));
-- Fallback if the line above deleted 0 rows (every baseline success was single-chunk, Q24):
-- move one single-chunk row to index 7, so its set no longer equals range(expected).
UPDATE sentiment_runs SET chunk_index = 7 WHERE id = (SELECT min(id) FROM sentiment_runs);
```

Record which `scrape_result_id` was broken. The repair dry run must report exactly that one set
as incomplete.

### L.4 Per-phase local acceptance

After each phase:
- Rebuild only the affected services: `docker compose up -d --build --no-deps <svc>`. Without `--no-deps`, compose also rebuilds and recreates the service's `depends_on` services: during the run, rebuilding the scrapers silently replaced the coordinator with unmigrated new code (`/result` → 500, `relation "scrape_observations" does not exist`). **The same applies to the R1 scraper hotfix on nalu01.**
- Run the checks below.
- Commit the phase.

The `[ops]` deploy sections later in this doc (§2.4, §5.3, Phase 8) use the same commands with
`localhost:8000` in place of `100.99.91.99:8000`.

| Phase | Local acceptance |
|---|---|
| 1 | `migrate.py --status` lists the files; apply; a second run says "Nothing to do"; a deliberately broken file rolls back |
| 2 | `pytest` passes in a 3.10 venv. Re-run the targeted cycle: big sites `SUBPROCESS OK` in under 20 s with `hash≠none`; dead domains produce error rows (`NavigationError…`, `HTTP 4xx`); no fast-`GOTO OK`-then-`TIMEOUT` lines. Startup line shows `fetch_timeout=60`. |
| 3 | Migration 001 applies on the baseline DB (observation count = success-row count); rebuilt coordinator; one targeted cycle adds observations and keeps status counts sane. |
| 4 | Migrations 002–003 apply; 004 stops with the guard message (Q30). `repair_sentiment.py --dry-run` reports exactly the partial set from L.3; run it; 004 applies. Run two more targeted cycles: unchanged URLs get 2+ observations; checks in §3.5 and §4.8 pass; `mv_partisan_over_time` counts the same URLs on both days. Note: two cycles on the same day share a date bucket, so for the per-day check, start one cycle with an earlier `cycle_state.cycle_started_at` or compare by cycle. |
| 5 | Negative tests in §5.3 against `localhost:8000`. Hitting `/public/status` 20 times in a second gives a single DB query burst (coordinator log or `pg_stat_statements`-free check: time the calls; cached ones take under 5 ms). Optional local nginx check: run `nginx:alpine` with `epee01/nginx.conf` where `proxy_pass` points at `http://host.docker.internal:8000/public/status`; `X-Cache-Status` goes MISS → HIT. |
| 6 | Start `scheduler` with `SCHEDULE_HOUR` set to the current UTC hour: it catches up immediately, refreshes views, syncs, starts a cycle, and logs the `NOTIFY:` summary (webhook unset, so it only logs). Restart it: no second run. `refresh_views.py` runs cleanly. |
| 7 | `sync_urls.py` re-run reports inserted/updated/unchanged; a manually deactivated URL stays inactive afterwards. |
| Image check | `docker compose build` for all services succeeds on arm64. **amd64 smoke build** for nalu01 parity: `docker buildx build --platform linux/amd64 -t sentimentor-scraper:amd64-check ./scraper-worker` (OrbStack emulates it with Rosetta). It only has to build. Running amd64 under emulation is optional. |

---

## Phase 1: Migration tooling (Finding 9, prerequisite)

### 1.1 Problem

`db/init.sql` runs only when the Postgres volume is created (the docker-entrypoint
behavior). Every schema change since May 2 was applied by pasting `ALTER` statements from a
plan doc into `psql`:
- `bugfix-pending.md` "Phase 1 — Schema migration"
- `bugfix-status.md` "Migration SQL (for existing live database)"

There is no record of what ran on nalu01. Phases 3 and 4 add two tables, a column, and two
rebuilt materialized views, so we need a repeatable mechanism.

### 1.2 Design

- `db/init.sql` stays as the **baseline**: the schema at `bb6d47c`, which matches the live DB
  after the May ALTERs. Do not edit it for new changes.
- `db/migrations/NNN_description.sql`: forward-only, applied in lexical order, each in a
  transaction. Write them defensively (`IF NOT EXISTS`, `NOT EXISTS` guards, and for constraints
  a `DO` block that checks `pg_constraint`, since Postgres has no `ADD CONSTRAINT IF NOT EXISTS`; Q29) so a half-known
  live DB is safe.
- `tools/migrate.py`: tracks applied versions in `schema_migrations` and applies pending files.
- Fresh install: the entrypoint runs `init.sql`, then you run `migrate.py` once.
  `deploy.md` Step 5 gets one added line.

### 1.3 `tools/migrate.py`

```python
"""Apply pending SQL migrations from db/migrations/ in order.

Usage (nalu01):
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
        return

    for f in pending:
        print(f"Applying {f.stem} ...", flush=True)
        try:
            with conn, conn.cursor() as cur:          # one transaction per file
                cur.execute(f.read_text())
                cur.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (f.stem,))
        except Exception as e:
            sys.exit(f"FAILED {f.stem}: {e}\n(transaction rolled back; earlier migrations stay applied)")
        print(f"  ok {f.stem}")
    conn.close()


if __name__ == "__main__":
    main()
```

### 1.4 Compose changes

The `tools` image is built from `./tools` (`COPY . .` → `/app`), and the service mounts
`./tools:/app/tools`. `db/` is not visible inside it. Mount it read-only:

```yaml
  tools:
    build: ./tools
    profiles: ["tools"]
    environment:
      DATABASE_URL: postgresql://sentimentor:${POSTGRES_PASSWORD}@postgres:5432/sentimentor
    volumes:
      - ./tools:/app/tools
      - ./db:/app/db:ro          # NEW: migrations
    working_dir: /app
```

### 1.5 Verification
- On a scratch DB (a local `docker compose up -d postgres` on the Mac with a throwaway
  volume), run `migrate.py --status`. It should list every file as PENDING. Then run
  `migrate.py` twice: the second run prints "Nothing to do."
- Deliberately break one migration file and confirm the failure message and the rollback.

---

## Phase 2: Scraper fixes (Findings 1, 4, and 8/UA)

### 2.1 Finding 1: the subprocess queue hang (CRITICAL)

#### Problem in depth

`scraper-worker/worker.py:156–186`:

```python
q = multiprocessing.Queue()
p = multiprocessing.Process(target=_fetch_worker, args=(url, wait_ms, goto_timeout, headless, q))
p.start()
...
p.join(timeout=fetch_timeout)          # line 165: wait for the child to EXIT
elapsed = ...
if p.is_alive():                       # child still alive → assume hung
    p.kill(); p.join()
    return 0, "", f"fetch timed out after {fetch_timeout}s", parent_logs
if not q.empty():                      # line 174: only now read the result
    result = q.get()
```

What happens inside `multiprocessing.Queue`:
1. In the child, `result_queue.put({...,"html": html,...})` pickles the dict and hands it to
   a background **feeder thread**. That thread writes the bytes into an OS pipe.
2. `_fetch_worker` returns, and the child starts to exit. At exit, multiprocessing **joins
   the feeder thread** (`Queue._finalize_join`), so the process cannot terminate until every
   byte has been written into the pipe.
3. The pipe buffer is 64 KiB on Linux and on macOS. Once it is full, the feeder's `write()`
   blocks until somebody reads the other end.
4. The parent is sitting in `p.join(timeout)` and only reads the pipe **after** `join`
   returns. That is a deadlock, and it ends only when `fetch_timeout` expires. The parent then
   sees `p.is_alive()`, kills the child, and throws away a perfectly good scrape as
   `fetch timed out after Ns`.

The Python docs warn about exactly this under *"Joining processes that use queues"*: you must
make sure all items put on the queue are consumed before joining the process.

**Threshold:** the pickled payload is over about 64 KB. That is mostly `len(html)`, because
the HTML goes over the pipe, not the extracted text. Most modern homepages exceed it.

**Local reproduction** (same order of operations, 5 s timeout, macOS):

```
html_chars=  10000  ok              join_elapsed=0.0s
html_chars=  60000  ok              join_elapsed=0.0s
html_chars=  66000  HUNG -> killed  join_elapsed=5.0s
html_chars= 125000  HUNG -> killed  join_elapsed=5.0s
html_chars= 350000  HUNG -> killed  join_elapsed=5.0s
```

**How this re-explains `bugfix-scrapes.md`:**

| Observation in May | Explanation then | Actual explanation |
|---|---|---|
| 437 big sites fail with `fetch timed out after 60s` | networkidle (30 s) + domcontentloaded (30 s) = 60 s | HTML > 64 KB → child blocks at exit → killed at exactly `FETCH_TIMEOUT` |
| The failing sites are the big ones (nih 125K, irs 121K, hud 155K, cdc 66K, nasa 350K chars) | "JS-heavy sites" | They are simply the large pages |
| The Mac test shows no timeouts | "nalu01's Linux Chromium is different" | The Mac tests ran v1 (no subprocess) or a `chars=` harness calling `fetch()` directly, which never exercises the queue path |
| `FETCH_TIMEOUT=120` was "slow" | double goto took ~64 s | every large page burned the full 120 s, then failed |
| "Cause not fully understood: same network, same hardware" | — | nalu01 is fine; the bug is platform-independent |

`bugfix-scrapes.md` Questions 1 and 9 ("only verifiable on nalu01" and "only 5 sites
tested") were the right instincts. The `networkidle → load` change was harmless and is kept.
Its double-goto analysis is also correct as far as it goes. It just isn't why pages fail.

#### Fix design

1. **Read before join.** The parent polls `q.get(timeout=…)` until a result arrives, the
   child dies without a result, or the deadline passes. Only then does it join, with a short
   grace period, and kill if needed.
2. **Ship less data.** Do `extract_text()` in the child and send `title` + `text` (already
   capped at `MAX_TEXT_CHARS`) + `html_chars`, not the full HTML. This cuts the payload about
   3–10×. It is not required for correctness once (1) is in place, but it reduces pickling
   work and memory in the parent.
3. **Kill the whole process group.** If the child is truly hung inside Playwright, `p.kill()`
   (SIGKILL to the Python child only) orphans its Chromium processes. `init: true` (tini)
   reaps zombies but does **not** kill live orphans. The child calls `os.setpgrp()` first
   thing, and the parent uses `os.killpg(pid, SIGKILL)`. This is the real fix for the class of
   problem behind commit `e16d907 "updates for hanging chrome proc"`.
4. **Preserve logs on error.** `fetch()` appends to a caller-owned list, so the error path
   still ships the `GOTO …` lines. Today `_fetch_worker` puts `"logs": []` on exceptions
   (line 153), which loses exactly the logs you need.
5. Move the process plumbing into `scraper-worker/proc.py`, which has **no Playwright
   import**, so it can be unit-tested on any machine.

#### New file `scraper-worker/proc.py`

```python
"""Subprocess runner with a hard deadline.

Reads the result queue BEFORE joining. Joining first deadlocks whenever the
child's payload exceeds the OS pipe buffer (~64 KB): the child can't exit
until its queue feeder thread flushes, and nothing reads the pipe.
See bugfixes-updates-dec.md §2.1.
"""
import multiprocessing
import os
import queue
import signal
import time


def run_in_subprocess(target, args: tuple, timeout: float, grace: float = 5.0):
    """Run target(*args, result_queue) in a fresh spawned process.

    Returns (result, outcome, pid, elapsed) where outcome is one of
    "ok" | "timeout" | "no_result". result is whatever the child put on the queue.
    """
    ctx = multiprocessing.get_context("spawn")
    q = ctx.Queue()
    p = ctx.Process(target=target, args=(*args, q))
    p.start()
    pid = p.pid
    t0 = time.monotonic()
    deadline = t0 + timeout
    result, outcome = None, "timeout"

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            result = q.get(timeout=min(1.0, remaining))
            outcome = "ok"
            break
        except queue.Empty:
            if not p.is_alive():
                # Child exited. Its data may still be in flight in the pipe: one last read.
                try:
                    result = q.get(timeout=1.0)
                    outcome = "ok"
                except queue.Empty:
                    outcome = "no_result"
                break

    # On timeout the child is presumed hung: kill now. Otherwise give it a moment to exit cleanly.
    p.join(timeout=0 if outcome == "timeout" else grace)
    if p.is_alive():
        _kill_tree(p)
    q.close()
    return result, outcome, pid, round(time.monotonic() - t0, 1)


def _kill_tree(p):
    """SIGKILL the child's whole process group (Chromium included), then the child."""
    try:
        os.killpg(p.pid, signal.SIGKILL)   # child called os.setpgrp(), so pgid == pid
    except (ProcessLookupError, PermissionError):
        pass
    p.kill()
    p.join()


def classify_outcome(fetch_error: str | None, status_code: int | None,
                     word_count: int, load_timed_out: bool) -> tuple[str | None, str | None]:
    """Decide whether a fetch is a failure (error) or a success (possibly with a warning).

    Returns (error, warning). error != None → stored as an error row and retried.
    See bugfixes-updates-dec.md §2.2.
    """
    if fetch_error:
        return fetch_error, None
    if status_code is not None and status_code >= 400:
        return f"HTTP {status_code}", None
    if word_count == 0:
        return "empty page (0 words extracted)", None
    if load_timed_out:
        return None, "load event timed out; content may be partial"
    return None, None
```

#### Changes to `scraper-worker/worker.py`

Replace `_fetch_worker` (line 148) and `run_fetch_subprocess` (line 156):

```python
from proc import run_in_subprocess, classify_outcome


def _fetch_worker(url, wait_ms, goto_timeout, headless, max_chars, result_queue):
    os.setpgrp()   # own process group → parent can kill Chromium along with us
    logs: list[str] = []
    try:
        status, html, load_timed_out = fetch(url, wait_ms=wait_ms, goto_timeout=goto_timeout,
                                             headless=headless, logs=logs)
        title, text = extract_text(html)
        result_queue.put({
            "status": "ok",
            "status_code": status,              # None when unknown (load timeout)
            "title": title,
            "text": text[:max_chars],
            "truncated": len(text) > max_chars,
            "html_chars": len(html),
            "load_timed_out": load_timed_out,
            "logs": logs,
        })
    except Exception as e:
        result_queue.put({"status": "error", "error": f"{type(e).__name__}: {e}", "logs": logs})


def run_fetch_subprocess(url, wait_ms, goto_timeout, headless, fetch_timeout, max_chars, job_id=None):
    result, outcome, pid, elapsed = run_in_subprocess(
        _fetch_worker, (url, wait_ms, goto_timeout, headless, max_chars), timeout=fetch_timeout)
    logs = [f"SUBPROCESS START job_id={job_id} url={url} pid={pid}"]
    if outcome == "timeout":
        logs.append(f"SUBPROCESS TIMEOUT job_id={job_id} url={url} pid={pid} elapsed={elapsed}s fetch_timeout={fetch_timeout}s")
        return {"error": f"fetch timed out after {fetch_timeout}s"}, logs
    if outcome == "no_result":
        logs.append(f"SUBPROCESS NO RESULT job_id={job_id} url={url} pid={pid} elapsed={elapsed}s")
        return {"error": "fetch subprocess exited with no result"}, logs
    logs += result.get("logs", [])
    if result["status"] == "error":
        logs.append(f"SUBPROCESS ERROR job_id={job_id} url={url} pid={pid} elapsed={elapsed}s error={result['error']}")
        return {"error": result["error"]}, logs
    logs.append(f"SUBPROCESS OK job_id={job_id} url={url} pid={pid} elapsed={elapsed}s")
    return result, logs
```

`main()` no longer needs `multiprocessing.set_start_method("spawn", force=True)` (line 254),
because `proc.py` uses an explicit spawn context. Keeping it is harmless. The fetch block in
the main loop becomes:

```python
        res, subprocess_logs = run_fetch_subprocess(
            url, wait_ms=wait_ms, goto_timeout=goto_timeout, headless=headless,
            fetch_timeout=fetch_timeout, max_chars=max_chars, job_id=job_id)
        fetch_elapsed = round(time.time() - fetch_start, 1)
        for line in subprocess_logs:
            log.info("[subprocess] %s", line)

        fetch_error = res.get("error")
        title       = res.get("title")
        text        = res.get("text") or ""
        status_code = res.get("status_code")
        word_count  = len(text.split())
        error, warning = classify_outcome(fetch_error, status_code, word_count,
                                          res.get("load_timed_out", False))
        text_hash = compute_hash(text) if error is None else None

        log.info("DONE job_id=%d url=%s status=%s words=%d chars=%d html_chars=%s truncated=%s "
                 "hash=%s error=%s warning=%s elapsed=%.1fs",
                 job_id, url, status_code, word_count, len(text), res.get("html_chars"),
                 res.get("truncated"), text_hash or "none", error, warning, fetch_elapsed)

        payload = {
            "job_id": job_id,
            # real HTTP status when we have one (404s are useful to see); 200 for a
            # success with unknown status (load timeout); 0 for no response at all
            "status_code": status_code if status_code is not None else (200 if error is None else 0),
            "title": title,
            "text": text if error is None else None,
            "word_count": word_count if error is None else 0,
            "text_hash": text_hash,
            "scraped_at": datetime.now(timezone.utc).isoformat(),
            "error": error,
            "warning": warning,
        }
```

#### `FETCH_TIMEOUT`

Once the hang is fixed, a normal fetch takes about 5–15 s:
- `load`: 3–11 s
- `wait_ms`: about 3 s plus jitter
- scroll: about 0.5 s
- Chromium start: about 1–2 s

Set `FETCH_TIMEOUT=60` in `.env`, `.env.example`, the compose defaults **and the code default
at `worker.py:260`** (Q28), so `docker-compose.worker.yml` friend workers, which don't pass it,
also get 60. That gives the
30 s `GOTO_TIMEOUT` plus a fallback attempt plus overhead. Keep the coordinator's reclaim
window (5 minutes) well above it; see §7.3.

#### Tests: `scraper-worker/tests/test_proc.py`

```python
import time
from proc import run_in_subprocess, classify_outcome
from tests.helpers import put_payload, sleep_forever, exit_silently  # module-level for spawn pickling


def test_large_payload_does_not_hang():
    for n in (10_000, 66_000, 2_000_000):
        res, outcome, _, elapsed = run_in_subprocess(put_payload, (n,), timeout=10)
        assert outcome == "ok" and len(res["html"]) == n and elapsed < 5


def test_timeout_kills_child():
    res, outcome, _, elapsed = run_in_subprocess(sleep_forever, (), timeout=2)
    assert outcome == "timeout" and res is None and elapsed < 10


def test_no_result():
    _, outcome, _, _ = run_in_subprocess(exit_silently, (), timeout=5)
    assert outcome == "no_result"


def test_classify():
    assert classify_outcome("boom", None, 0, False) == ("boom", None)
    assert classify_outcome(None, 404, 120, False) == ("HTTP 404", None)
    assert classify_outcome(None, 200, 0, False)[0].startswith("empty page")
    assert classify_outcome(None, None, 300, True) == (None, "load event timed out; content may be partial")
    assert classify_outcome(None, 200, 300, False) == (None, None)
```

Test layout (Q26, Q27):
- `scraper-worker/tests/__init__.py` (empty) makes `tests` a package.
- pytest runs as `python -m pytest` from `scraper-worker/`, which puts that directory on
  `sys.path`. Spawned children inherit the parent's `sys.path`, so `tests.helpers` and `proc`
  import by name.
- Each service gets a `.dockerignore` (`.venv/`, `tests/`, `.pytest_cache/`, `__pycache__/`),
  so `COPY . .` never ships test venvs or tests into images.

`tests/helpers.py` holds `put_payload(n, q)`, `sleep_forever(q)` (with `os.setpgrp()`; `time.sleep(3600)`)
and `exit_silently(q)`. Run with:

```bash
cd scraper-worker && uv venv --python 3.10 .venv && uv pip install --python .venv pytest \
  && .venv/bin/python -m pytest tests -q
```

Python 3.10 matches the Playwright jammy image. Only `pytest` is needed, because `proc.py` does
not import Playwright. The other services use `--python 3.12` the same way.

**Typecheck (Q23).** The project has no type checker configured. During the run, use **pyright in
basic mode** on each changed service, run through `uvx` and pointed at that service's test venv
(after installing the service's `requirements.txt` into it):

```bash
uvx pyright --pythonpath <svc>/.venv/bin/python <svc>/
```

- Before the first change, record the error count for each service as a baseline.
- After each phase, there must be no new errors in touched files.
- No config is committed, and no `# type: ignore` or `Any` is used.
- The scraper venv also needs `playwright==1.44.0` installed as a package for pyright to resolve
  imports (`uv pip install`). This needs no browsers, since the tests don't run Playwright.

### 2.2 Finding 4: failures recorded as successful 200s

#### Problem in depth

`fetch()` (lines 101–128) has three silent paths to a fake success:

1. **Both navigations fail** (DNS NXDOMAIN, connection refused, TLS error, `net::ERR_*`).
   - `load` raises a non-timeout error and the `domcontentloaded` fallback raises too.
     Line 115 catches it and only logs.
   - `response` stays `None`, so line 128 sets `status = 200`. `page.content()` returns
     `about:blank`'s `<html><head></head><body></body></html>` or Chrome's error page.
   - `fetch_error` is `None`, so line 329 computes `text_hash = sha256("")[:16]`.
   - `complete_job` stores a **success** and sets `needs_scraping=false`. The URL is never
     retried this cycle, and the status UI counts it as "good".
2. **HTTP error pages** (403 bot blocks, 404, 5xx). `response.status` is real (say 403), but
   the worker treats any fetch without an exception as success. The row is stored with
   `status_code=403`, a hash and `needs_scraping=false`. `get_status` counts a URL as good
   whenever `text_hash IS NOT NULL`, so 403s count as good.
3. **`load` timeout** (`bugfix-scrapes.md` Q4). Partial content is stored as a 200 success.
   This one is arguably right: there is real content. But nothing records that it was
   partial.

Sentiment skips cases 1 and 2 because `get_unclassified_scrapes` requires `status_code = 200`
and `word_count >= 50`. So classification is not polluted, but:
- **Cycle stats are inflated.** `this_run.good` includes dead sites. After the Finding 1 fix,
  the remaining "failed" count will look suspiciously low.
- **Dead sites are never identified.** The "56 always-failed" from `bugfix-scrapes.md` Q5 may
  show as good, which blocks the cleanup in §7.6.
- An empty-text success **dedups forever**: `hash("")` is the same every day, so one row
  keeps moving its `scraped_at` forward.

#### Fix

1. `fetch()` raises when both navigations fail:

```python
class NavigationError(Exception):
    pass


def fetch(url, wait_ms=3000, goto_timeout=30000, headless=True, logs=None):
    """Returns (status_or_None, html, load_timed_out). Raises NavigationError if the page never loaded."""
    logs = logs if logs is not None else []
    log = logs.append
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless, args=[...])
        try:
            context = browser.new_context(user_agent=_user_agent(browser), ...)   # §2.3
            page = context.new_page()
            stealth_sync(page)

            response, load_timed_out = None, False
            t0 = time.time()
            log(f"GOTO START url={url} strategy=load")
            try:
                response = page.goto(url, wait_until="load", timeout=goto_timeout)
                log(f"GOTO OK url={url} strategy=load status={response.status if response else '?'} elapsed={time.time()-t0:.1f}s")
            except PlaywrightTimeoutError:
                load_timed_out = True
                log(f"GOTO TIMEOUT url={url} strategy=load elapsed={time.time()-t0:.1f}s — continuing with page as-is")
            except Exception as e:
                log(f"GOTO ERROR url={url} strategy=load error={e} elapsed={time.time()-t0:.1f}s — trying domcontentloaded fallback")
                t1 = time.time()
                try:
                    response = page.goto(url, wait_until="domcontentloaded", timeout=goto_timeout)
                    log(f"GOTO FALLBACK OK url={url} strategy=domcontentloaded status={response.status if response else '?'} elapsed={time.time()-t1:.1f}s")
                except Exception as e2:
                    log(f"GOTO FALLBACK FAIL url={url} strategy=domcontentloaded error={e2} elapsed={time.time()-t1:.1f}s")
                    raise NavigationError(str(e2).splitlines()[0][:300]) from e2

            page.wait_for_timeout(max(1000, wait_ms + random.randint(-500, 1000)))
            try:
                page.evaluate("window.scrollTo(0, document.body.scrollHeight / 4)")
                page.wait_for_timeout(random.randint(200, 500))
            except Exception:
                pass

            html = page.content()
            log(f"PAGE CONTENT url={url} chars={len(html)} response_set={response is not None}")
            return (response.status if response else None), html, load_timed_out
        finally:
            browser.close()      # always, including on NavigationError
```

`str(e2).splitlines()[0]` matters because Playwright error messages include a multi-line
"Call log". The first line (for example `net::ERR_NAME_NOT_RESOLVED at https://…`) is the
useful part and fits in the `error` column for grouping.

2. `classify_outcome()` (in `proc.py`, above) applies the policy:

| Case | Today | New |
|---|---|---|
| Navigation failed | success, 200, empty | **error** `NavigationError: net::ERR_…`, status 0 |
| HTTP ≥ 400 | success with that status | **error** `HTTP 403`, status 403 |
| 200 but 0 words | success | **error** `empty page (0 words extracted)` |
| 200, 1–49 words | success | success (unchanged; sentiment skips it, and low word counts are signal per `overview.md` "Known Edge Cases") |
| `load` timeout with content | success | success plus **warning** recorded on the observation (§3) |

3. Coordinator: accept `warning`. In `coordinator/main.py`, `ScrapeResult` gets
   `warning: str | None = None`. `complete_job` stores it on the observation row (Phase 3).
   Until Phase 3 ships, it is simply ignored. Pydantic ignores unknown fields by default, so
   **a Phase 2 worker is compatible with the old coordinator**. Phase 2 can deploy alone.

#### Consequences to expect
- URLs that 403 will be retried up to `MAX_SCRAPE_ATTEMPTS` (3) times per cycle instead of
  once. That is about +2 fetches × (number of blocked sites) per cycle, which is negligible.
- `this_run.failed` goes **up** in the status modal. That is correct, not a regression.
  Mention it when you look at the first post-deploy numbers.

### 2.3 Finding 8 (UA): user agent version mismatch

`worker.py:75` hardcodes `Chrome/131.0.0.0`, but the image is
`mcr.microsoft.com/playwright/python:v1.44.0-jammy`, which ships Chromium 125.x. Fingerprinting
scripts compare `navigator.userAgent` and `navigator.userAgentData` and the client hints
(`Sec-CH-UA`, which carries the real version) against each other. Derive the UA from the
actual browser:

```python
def _user_agent(browser) -> str:
    major = browser.version.split(".")[0]          # e.g. "125"
    return ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36")
```

(Real Chrome reports `MAJOR.0.0.0` because of UA reduction.) The platform still says Mac
while `navigator.platform` is Linux. `playwright-stealth` patches some of this. Keeping the
Mac UA matches v1, which worked; see [Q8](#questions-concerns-and-ambiguities). Bumping
Playwright itself is deferred to §7.7.

### 2.4 Deploy (Phase 2 alone, as a hotfix) `[ops]`

(Local equivalent: [Phase L.4](#l4-per-phase-local-acceptance), row 2.)

```bash
git pull && docker compose build scraper-worker-1 && \
docker compose up -d --no-deps --force-recreate scraper-worker-1 scraper-worker-2
docker compose logs -f scraper-worker-1   # expect: config ... fetch_timeout=60
curl -X POST -H "X-API-Key: $ADMIN_KEY" "http://100.99.91.99:8000/admin/start-cycle?started_by=manual&limit=50"
```

`build scraper-worker-1` builds the shared `./scraper-worker` context. Both services use the
same image tag, as in `bugfix-scrapes.md` Phase 7.

Verification, specific to this fix:
- No `SUBPROCESS TIMEOUT` lines on URLs whose `GOTO OK` came back fast.
- Every `DONE` line for nih.gov, cdc.gov, irs.gov, nasa.gov and hud.gov has `hash≠none`.
- After a full cycle, cross-check with `failed_urls.txt`:
  ```sql
  SELECT u.url FROM urls u WHERE u.url = ANY(%(failed_list)s)
    AND NOT EXISTS (SELECT 1 FROM scrape_results sr WHERE sr.url_id=u.id AND sr.text_hash IS NOT NULL
                    AND sr.scraped_at > now() - interval '1 day');
  ```
  (Or paste the list into a temp table.) Expect only the ~56 "always failed" plus a few others.
- The top errors query from §0.3 now shows real reasons (`HTTP 403`, `NavigationError: net::ERR_NAME_NOT_RESOLVED`, …).

**Docs:** add a banner to the top of `bugfix-scrapes.md`:
`> **Dec 2026:** root cause re-diagnosed — see bugfixes-updates-dec.md §2.1. The networkidle→load change stands; the timeout cause was the subprocess queue hang.`

---

## Phase 3: Observations data model (Findings 2 and 2b)

### 3.1 Finding 2: dedup rewrites history

#### Problem in depth

`coordinator/db.py:163–175`:

```sql
INSERT INTO scrape_results (...) VALUES (...)
ON CONFLICT (url_id, text_hash) WHERE text_hash IS NOT NULL
DO UPDATE SET scraped_at = EXCLUDED.scraped_at,
              scraped_by = EXCLUDED.scraped_by,
              cycle_started_at = EXCLUDED.cycle_started_at
```

The dedup itself is right: do not store or reclassify identical text. The `DO UPDATE` was
added (`research_9may.md`, "Why `DO UPDATE SET scraped_at`") for the **old** dispatch design,
which re-queued URLs based on `MAX(scraped_at)`. Since the May 10 redesign
(`bugfix-pending.md`), dispatch uses `urls.needs_scraping`, so that reason is gone. The side
effect remains: **a `scrape_results` row is both a content record and the only record of
when the page was seen, and each day overwrites the previous sighting.**

Take a page that is unchanged for 30 days and partisan the whole time:

| Consumer | Uses | Effect |
|---|---|---|
| `mv_partisan_over_time` (`init.sql:147–172`) | `DATE(sr.scraped_at)` | The page counts on **1** day instead of 30. Daily `total_classified` and `partisan_count` are undercounted on every day except the last. This chart is the headline output. |
| `get_status.all_time` (`db.py:314–334`) | `GROUP BY cycle_started_at, url_id` | Past cycles' successes are re-stamped into the current cycle and disappear from history, so all-time totals undercount. |
| `get_status.by_worker` (`db.py:345–351`) | `scraped_by` | Credit moves to whichever worker saw the content last. |
| `export_jsonl.py` (`WHERE sr.scraped_at BETWEEN`) | `scraped_at` | Exporting an older window silently omits pages that have not changed since. |

What the rows do keep: error rows (one per attempt), and content changes (a new hash means a
new row). Day-by-day sightings of unchanged content between the first and last are **already
lost** for everything scraped since May 2. This cannot be recovered from v2 data (see
[Q5](#questions-concerns-and-ambiguities)).

#### Fix design: separate *content* from *sightings*

- `scrape_results` stays the content table: one row per distinct `(url, text)`, plus error
  rows. Its `scraped_at` becomes "last seen" (`GREATEST`, so a late result cannot move it
  backwards). That keeps `get_unclassified_scrapes` ordering and `last_scrape_at` working.
- New **`scrape_observations`** table: one row for every successful fetch.

```sql
-- db/migrations/001_scrape_observations.sql
CREATE TABLE IF NOT EXISTS scrape_observations (
    id               BIGSERIAL PRIMARY KEY,
    url_id           INTEGER     NOT NULL REFERENCES urls(id),
    scrape_result_id INTEGER     NOT NULL REFERENCES scrape_results(id),
    observed_at      TIMESTAMPTZ NOT NULL,
    cycle_started_at TIMESTAMPTZ,
    scraped_by       TEXT,
    status_code      INTEGER,
    warning          TEXT        -- e.g. "load event timed out; content may be partial" (§2.2)
);
CREATE INDEX IF NOT EXISTS idx_obs_url_observed ON scrape_observations (url_id, observed_at DESC);
CREATE INDEX IF NOT EXISTS idx_obs_cycle        ON scrape_observations (cycle_started_at);
CREATE INDEX IF NOT EXISTS idx_obs_scrape       ON scrape_observations (scrape_result_id);

-- error rows by cycle, for the status queries (§3.3)
CREATE INDEX IF NOT EXISTS idx_scrape_results_cycle_err
    ON scrape_results (cycle_started_at) WHERE text_hash IS NULL;

-- Backfill: one observation per existing success row (the only sighting we still know about).
INSERT INTO scrape_observations (url_id, scrape_result_id, observed_at, cycle_started_at, scraped_by, status_code)
SELECT sr.url_id, sr.id, sr.scraped_at, sr.cycle_started_at, sr.scraped_by, sr.status_code
FROM scrape_results sr
WHERE sr.text_hash IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM scrape_observations o WHERE o.scrape_result_id = sr.id);
```

Size: about 1,200 rows per day × 365 is roughly 440k rows/year of about 80 bytes, around
40 MB/year. Trivial next to `scrape_results.text`.

#### `coordinator/db.py`: new `complete_job`

```python
async def complete_job(pool, job_id, status_code, title, text, word_count, text_hash,
                       error, scraped_at, worker_name=None, cycle_started_at=None,
                       warning=None) -> int:
    async with pool.acquire() as conn:
        async with conn.transaction():
            # FOR UPDATE: serializes against reclaim_timed_out_jobs deleting this row
            # concurrently (otherwise a result racing the reclaimer double-counts an attempt).
            job = await conn.fetchrow("SELECT url_id FROM jobs WHERE id = $1 FOR UPDATE", job_id)
            if job is None:
                raise ValueError(f"job_id {job_id} not found")
            url_id = job["url_id"]

            if text_hash is None:
                scrape_result_id = await conn.fetchval("""
                    INSERT INTO scrape_results
                        (url_id, scraped_at, status_code, title, text, word_count,
                         text_hash, error, scraped_by, cycle_started_at)
                    VALUES ($1, $2, $3, $4, NULL, 0, NULL, $5, $6, $7)
                    RETURNING id
                """, url_id, scraped_at, status_code, title, error, worker_name, cycle_started_at)
                await conn.execute(
                    "UPDATE urls SET scrape_attempts = scrape_attempts + 1, updated_at = now() WHERE id = $1",
                    url_id)
            else:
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
                        (url_id, scrape_result_id, observed_at, cycle_started_at, scraped_by, status_code, warning)
                    VALUES ($1, $2, $3, $4, $5, $6, $7)
                """, url_id, scrape_result_id, scraped_at, cycle_started_at, worker_name, status_code, warning)
                await conn.execute(
                    "UPDATE urls SET needs_scraping = false, updated_at = now() WHERE id = $1", url_id)

            await conn.execute("DELETE FROM jobs WHERE id = $1", job_id)
            return scrape_result_id
```

Changes compared with today:
- `scrape_results.scraped_by` and `cycle_started_at` on a content row now mean **first
  seen**, because they are no longer overwritten. Per-sighting values live on the observation.
- The unreachable `fetchval` fallback (line 182) and the impossible "arrived late" warning
  (line 140) are gone (§7.1).
- `ON CONFLICT … DO UPDATE … RETURNING` always returns the row, which is why the fallback
  was dead.
- `main.py` `post_result` passes `warning=payload.warning`.

### 3.2 Finding 2b: `mv_latest_sentiment` drops URLs whose last attempt failed

Found while designing 3.1. `init.sql:83–93`:

```sql
latest_scrape AS (
    SELECT DISTINCT ON (url_id) id AS scrape_result_id, url_id, scraped_at, status_code, title
    FROM scrape_results
    ORDER BY url_id, scraped_at DESC          -- includes ERROR rows
)
...
JOIN latest_classification lc ON lc.scrape_result_id = ls.scrape_result_id   -- inner join
```

If a URL's most recent row is an error (a timeout today, a 403 tomorrow), `latest_scrape`
picks the error row. It has no classification, so the inner join **removes the URL from the
view**. Every transient failure makes a page disappear from "latest sentiment", including a
page that was partisan yesterday. The same happens for a fresh success that is not classified
yet.

Fix: "latest" means the most recent **observation that has a complete classification**
(below). That shows the last known verdict until the new content is classified.

### 3.3 Rebuilt materialized views and status queries (migration 003)

The views also need Phase 4's completeness rule (`COUNT(*) = MAX(chunk_count)`). So migration
003 comes after 002 (Phase 4's columns), and **003 and the `export_jsonl.py` rewrite (§3.4) are
implemented and committed in Phase 4, not Phase 3** (Q16). Phase 3's commit is 001 plus the
coordinator changes, which is runnable on its own. See the ordering note in §4.6.

```sql
-- db/migrations/003_rebuild_materialized_views.sql
DROP MATERIALIZED VIEW IF EXISTS mv_latest_sentiment;
DROP MATERIALIZED VIEW IF EXISTS mv_partisan_over_time;

-- Fully classified (scrape_result, model, prompt_version) sets only (Finding 3).
CREATE OR REPLACE VIEW v_complete_classifications AS
SELECT
    sn.scrape_result_id,
    sn.model,
    sn.prompt_version,
    bool_or(sn.label = 'partisan')  AS is_partisan,
    MAX(sn.score)                   AS max_score,
    COUNT(*)                        AS chunk_count,
    (ARRAY_AGG(sn.partisan_quote ORDER BY (sn.label = 'partisan') DESC, sn.score DESC NULLS LAST, sn.chunk_index))[1] AS partisan_quote,
    (ARRAY_AGG(sn.rationale      ORDER BY (sn.label = 'partisan') DESC, sn.score DESC NULLS LAST, sn.chunk_index))[1] AS rationale,
    bool_or(sn.label_override)      AS label_override,
    MAX(sn.created_at)              AS last_classified_at
FROM sentiment_runs sn
GROUP BY sn.scrape_result_id, sn.model, sn.prompt_version
HAVING COUNT(*) = MAX(sn.chunk_count);      -- NULL chunk_count (legacy, unrepaired) → excluded

-- Latest classified sighting per URL.
CREATE MATERIALIZED VIEW mv_latest_sentiment AS
WITH classified_obs AS (
    SELECT DISTINCT ON (o.url_id)
        o.url_id, o.scrape_result_id, o.observed_at
    FROM scrape_observations o
    WHERE EXISTS (SELECT 1 FROM v_complete_classifications c WHERE c.scrape_result_id = o.scrape_result_id)
    ORDER BY o.url_id, o.observed_at DESC
),
latest_classification AS (
    SELECT DISTINCT ON (c.scrape_result_id) c.*
    FROM v_complete_classifications c
    ORDER BY c.scrape_result_id, c.last_classified_at DESC
)
SELECT
    u.id AS url_id, u.url, u.domain, u.organization, u.domain_type,
    co.scrape_result_id,
    co.observed_at          AS scraped_at,      -- name kept for data.json build compatibility
    sr.status_code, sr.title,
    lc.model, lc.prompt_version, lc.chunk_count,
    CASE WHEN lc.is_partisan THEN 'partisan' ELSE 'neutral' END AS label,
    lc.max_score AS score, lc.rationale, lc.partisan_quote, lc.label_override
FROM urls u
JOIN classified_obs co        ON co.url_id = u.id
JOIN scrape_results sr        ON sr.id = co.scrape_result_id
JOIN latest_classification lc ON lc.scrape_result_id = co.scrape_result_id;
CREATE UNIQUE INDEX ON mv_latest_sentiment (url_id);

-- Partisan count per cycle-day. One sighting per (url, day); unchanged pages count every day.
CREATE MATERIALIZED VIEW mv_partisan_over_time AS
WITH daily AS (
    SELECT DISTINCT ON (o.url_id, d.scrape_date)
        d.scrape_date, o.url_id, o.scrape_result_id
    FROM scrape_observations o
    CROSS JOIN LATERAL (
        SELECT (COALESCE(o.cycle_started_at, o.observed_at) AT TIME ZONE 'UTC')::date AS scrape_date
    ) d
    ORDER BY o.url_id, d.scrape_date, o.observed_at DESC
)
SELECT
    d.scrape_date, c.model, c.prompt_version,
    COUNT(*)                                  AS total_classified,
    COUNT(*) FILTER (WHERE c.is_partisan)     AS partisan_count,
    ROUND(100.0 * COUNT(*) FILTER (WHERE c.is_partisan) / NULLIF(COUNT(*), 0), 2) AS partisan_pct
FROM daily d
JOIN v_complete_classifications c ON c.scrape_result_id = d.scrape_result_id
GROUP BY d.scrape_date, c.model, c.prompt_version
ORDER BY d.scrape_date, c.model, c.prompt_version;
CREATE UNIQUE INDEX ON mv_partisan_over_time (scrape_date, model, prompt_version);
```

Design notes:
- **Bucketing by cycle date** (`cycle_started_at`, falling back to `observed_at`): a cycle
  starting at 13:00 UTC (3 am HST) that runs past midnight UTC still lands on one day. Retries
  late in the cycle do too. `AT TIME ZONE 'UTC'` makes the date independent of the session
  `TimeZone` (`DATE(timestamptz)` uses the session setting). See [Q4](#questions-concerns-and-ambiguities).
- `v_complete_classifications` is a plain view shared by both materialized views and by
  `export_jsonl.py`. That gives one definition of "classified".
- The `chunk_index` tie-break in `ARRAY_AGG` makes quote selection deterministic. Today, ties
  between equal-score chunks pick arbitrarily.
- The column names and types of both materialized views are unchanged, so the offline
  `data.json` build keeps working. **Check that build script** (it is not in this repo; see
  `research_9may.md` §7) for any assumption that `scraped_at` is a scrape time rather than an
  observation time.

#### `get_status` (`db.py:267`): counts from attempts = observations ∪ error rows

```python
ATTEMPTS_CTE = """
    attempts AS (
        SELECT cycle_started_at, url_id, scraped_by, true AS ok
          FROM scrape_observations WHERE cycle_started_at IS NOT NULL
        UNION ALL
        SELECT cycle_started_at, url_id, scraped_by, false AS ok
          FROM scrape_results WHERE text_hash IS NULL AND cycle_started_at IS NOT NULL
    )"""

this_run_row = await conn.fetchrow(f"""
    WITH {ATTEMPTS_CTE},
    resolved AS (SELECT url_id, bool_or(ok) AS has_success FROM attempts
                  WHERE cycle_started_at = $1 GROUP BY url_id)
    SELECT COUNT(*) AS total,
           COUNT(*) FILTER (WHERE has_success)     AS good,
           COUNT(*) FILTER (WHERE NOT has_success) AS failed
    FROM resolved""", cycle_started_at)

all_time_row = await conn.fetchrow(f"""
    WITH {ATTEMPTS_CTE},
    resolved AS (SELECT cycle_started_at, url_id, bool_or(ok) AS has_success
                   FROM attempts GROUP BY cycle_started_at, url_id)
    SELECT COUNT(*) AS total,
           COUNT(*) FILTER (WHERE has_success)     AS good,
           COUNT(*) FILTER (WHERE NOT has_success) AS failed
    FROM resolved""")

# "Jobs completed" per worker = resolved (cycle, url) pairs where this worker produced the
# resolving attempt. Changed from COUNT(DISTINCT url_id) all-time, which measured
# "distinct URLs ever touched" and stopped growing after the first few cycles.
by_worker_rows = await conn.fetch(f"""
    WITH {ATTEMPTS_CTE}
    SELECT scraped_by, COUNT(DISTINCT (cycle_started_at, url_id)) AS n
    FROM attempts WHERE scraped_by IS NOT NULL GROUP BY scraped_by""")
```

Semantics are as defined in `bugfix-status.md` "Definitions" ("resolved URL-job", "success
wins over error"), now computed over real sightings. The **all-time numbers will jump up**
after the backfill only by what can be reconstructed, which is one sighting per content row.
After that they grow correctly. The response JSON shape is unchanged, so the frontend
`index.html` on epee01 needs no changes.

### 3.4 `tools/export_jsonl.py`: export sightings (implemented in Phase 4, after 003; Q16)

Replace the `QUERY` (lines 11–50):

```sql
SELECT
    u.url, u.domain, u.organization, u.domain_type,
    o.observed_at  AS scraped_at,
    o.cycle_started_at,
    sr.status_code, sr.title, sr.text, sr.word_count,
    c.model, c.prompt_version, c.chunk_count,
    CASE WHEN c.is_partisan THEN 'partisan' ELSE 'neutral' END AS label,
    c.max_score AS score, c.rationale, c.partisan_quote
FROM scrape_observations o
JOIN scrape_results sr               ON sr.id = o.scrape_result_id
JOIN urls u                          ON u.id = o.url_id
JOIN v_complete_classifications c    ON c.scrape_result_id = sr.id AND c.model = %(model)s
WHERE o.observed_at >= %(from_dt)s::date
  AND o.observed_at <  %(to_dt)s::date + 1        -- inclusive end date, no 23:59:59 gap
ORDER BY u.url, o.observed_at
```

Pass `"to_dt": args.to_dt` (drop the `" 23:59:59"` suffix at line 78, which missed the last
second's fractional timestamps). This now emits one record per sighting, matching v1's
one-line-per-scrape `master_scrapes.jsonl`. Add `--prompt-version` (optional), because today
an export mixes prompt versions.

### 3.5 Verification
- After migrating, `SELECT COUNT(*) FROM scrape_observations` equals
  `SELECT COUNT(*) FROM scrape_results WHERE text_hash IS NOT NULL`.
- After two cycles, an unchanged URL (for example a static small agency) has 2+
  observations and 1 content row:
  ```sql
  SELECT u.url, COUNT(DISTINCT o.id) AS sightings, COUNT(DISTINCT o.scrape_result_id) AS versions
  FROM urls u JOIN scrape_observations o ON o.url_id=u.id
  GROUP BY u.url ORDER BY sightings DESC LIMIT 10;
  ```
- `REFRESH MATERIALIZED VIEW mv_partisan_over_time`: `total_classified` for the last two days
  should be about equal (about all classified URLs each day). Before the fix, the older day
  shrank.
- Kill a scrape (`docker compose stop scraper-worker-1` mid-cycle, or block a domain), then
  confirm the URL is **still** in `mv_latest_sentiment` (2b).

---

## Phase 4: Sentiment correctness (Finding 3, plus 8/unclassified)

### 4.1 Problem in depth

#### (a) Partial classifications are never finished

`sentiment-worker/worker.py:155–189`:

```python
for chunk_index, chunk in enumerate(chunks):
    try:
        result = llm.classify(chunk)
    except Exception as e:
        log.error("LLM classify failed … — skipping, will retry next poll: %s", …)
        break                                            # chunks 0..k-1 already POSTed
    ...
    try:
        resp = post_sentiment_result(payload)            # one POST per chunk
    except Exception as e:
        log.error("POST /sentiment-result failed … — skipping")   # chunk lost
```

`coordinator/db.py:231–236` decides what still needs work:

```sql
AND NOT EXISTS (SELECT 1 FROM sentiment_runs sn
                WHERE sn.scrape_result_id = sr.id AND sn.model = $1 AND sn.prompt_version = $2)
```

So once **any** chunk row exists, the scrape is "classified" and is never served again.
Example: a 20k-char page has 5 chunks; chunk 3 hits a timeout. Chunks 0–2 are stored and 3–4
never are. "Will retry next poll" is false. The views then aggregate 3 of 5 chunks and report
a final label. A partisan sentence in chunk 3 or 4 is **silently missed**, and nothing records
that the classification is incomplete.

The schema cannot detect this today. `sentiment_runs` has `chunk_index` but no expected total.
A missing **trailing** chunk is indistinguishable from a shorter page.

#### (b) Parse failures become `unknown`, which reads as neutral

`llm.py:174–179`: when the model's reply is not parseable JSON, `_parse` returns
`label="unknown"`, and that row is POSTed and stored. Both views use
`CASE WHEN is_partisan THEN 'partisan' ELSE 'neutral'`, so **`unknown` counts as neutral**.
`output.txt` shows these being cleaned by hand (`DELETE FROM sentiment_runs WHERE label = 'unknown'`).
After that delete, the scrape has a gap, which is case (a) again.

A likely contributor: `max_tokens: 256` (`llm.py:137`). The reply must hold a rationale plus
a `partisan_quote` of up to about 500 chars (the parser truncates it to 500, so the model is
allowed to emit more). That can exceed 256 tokens on partisan chunks, which are exactly the
ones that matter. The JSON is then cut mid-string, fails to parse, becomes "unknown", and is
read as neutral. **Partisan chunks are the most likely to be truncated into neutral.** Some
OpenRouter models also spend output tokens on reasoning.

Also, `_parse` computes `score` from the model's reply and then overwrites it (line 188). That
is harmless dead code, but it hides the fact that the stored `score` is just the label as 0/1.

#### (c) Head-of-line blocking

`get_unclassified_scrapes` returns the 20 oldest unclassified scrapes. A scrape that fails on
chunk 0 every time (a context-length 400, a model refusal, consistently bad JSON) writes
nothing, so it comes back first in the next batch, forever. Each poll spends LLM calls on it
first. With 20 such scrapes, the worker makes **no progress at all**, and the only symptom is
a slowly growing `unclassified` count.

#### (d) `unclassified` ignores the model (Finding 8)

`db.py:338–343` counts scrapes with no `sentiment_runs` for **any** model. After switching
`LLM_MODEL` (for example from gemma `:free` to paid, or to Haiku), the worker has a backlog of
the whole corpus, but the status shows `unclassified: 0`.

### 4.2 Fix design

1. **All-or-nothing per scrape.** The worker classifies every chunk first, then sends one
   `POST /sentiment-result-batch` with all chunks. The coordinator inserts them in one
   transaction, stamping `chunk_count` = the number of chunks on every row. A scrape has
   either zero rows or a complete set.
2. **`chunk_count` column.** Completeness is verifiable (`COUNT(*) = MAX(chunk_count)`) and is
   enforced in `v_complete_classifications` (§3.3).
3. **No `unknown` rows.** A parse failure becomes an exception. The request is retried once
   (OpenRouter backends are not perfectly deterministic even at temperature 0), then fails the
   scrape. Raise `max_tokens` to 512.
4. **Classify errors as systemic or item-specific:**
   - *Systemic* (network down, 5xx, 401/402/403 for a bad key or no credits, 429 still
     failing after retries): abandon the batch and back off. Do **not** blame the item.
   - *Item-specific* (400, unparseable or invalid reply): record a failure against that scrape
     and move on.
5. **Failure tracking with cooldown.** A new `sentiment_failures` table. Scrapes with
   ≥ `MAX_SENTIMENT_ATTEMPTS` (5) failures are skipped until 24 h after their last attempt.
   Ordering puts never-failed items first. This ends head-of-line blocking without permanently
   abandoning anything.
6. **Model-aware `unclassified`.** The coordinator learns the configured model and prompt from
   env.

### 4.3 Migrations

```sql
-- db/migrations/002_sentiment_completeness.sql
ALTER TABLE sentiment_runs ADD COLUMN IF NOT EXISTS chunk_count INTEGER;   -- nullable until repaired

CREATE TABLE IF NOT EXISTS sentiment_failures (
    scrape_result_id INTEGER     NOT NULL REFERENCES scrape_results(id),
    model            TEXT        NOT NULL,
    prompt_version   TEXT        NOT NULL,
    attempts         INTEGER     NOT NULL DEFAULT 0,
    last_error       TEXT,
    last_attempt_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (scrape_result_id, model, prompt_version)
);

-- 'unknown' rows are never complete-able: drop the whole set for any scrape that has one,
-- so it is reclassified from scratch.
DELETE FROM sentiment_runs sn
USING (SELECT DISTINCT scrape_result_id, model, prompt_version
         FROM sentiment_runs WHERE label NOT IN ('partisan', 'neutral') OR label IS NULL) bad
WHERE sn.scrape_result_id = bad.scrape_result_id
  AND sn.model = bad.model AND sn.prompt_version = bad.prompt_version;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'sentiment_runs_label_check') THEN
        ALTER TABLE sentiment_runs
            ADD CONSTRAINT sentiment_runs_label_check CHECK (label IN ('partisan', 'neutral'));
    END IF;
END $$;
```

`004` is guarded. It only succeeds after `tools/repair_sentiment.py` (§4.5) has run:

```sql
-- db/migrations/004_sentiment_chunk_count_not_null.sql
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM sentiment_runs WHERE chunk_count IS NULL) THEN
        RAISE EXCEPTION 'sentiment_runs has rows with NULL chunk_count: run tools/repair_sentiment.py first, then re-run migrate.py';
    END IF;
END $$;
ALTER TABLE sentiment_runs ALTER COLUMN chunk_count SET NOT NULL;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'sentiment_runs_chunk_index_check') THEN
        ALTER TABLE sentiment_runs ADD CONSTRAINT sentiment_runs_chunk_index_check
            CHECK (chunk_index >= 0 AND chunk_index < chunk_count);
    END IF;
END $$;
```

### 4.4 Code

#### `sentiment-worker/llm.py`

```python
class LLMSystemError(Exception):
    """Provider/network/auth problem. Not the item's fault: back off, don't record a failure."""

class LLMContentError(Exception):
    """This chunk can't be classified (400, unparseable/invalid reply). Record against the item."""

NO_RETRY_SYSTEM = {401, 402, 403}      # bad key / no credits / forbidden: retrying won't help


class LLMClient:
    ...
    def classify(self, chunk: str) -> ClassificationResult:
        sanitized = sanitize_text(chunk, max_chars=len(chunk))
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": "Reply with JSON only. No prose, no code fences, no extra tokens."},
                {"role": "user", "content": PROMPT_TEMPLATE.format(text=sanitized)},
            ],
            "temperature": 0.0, "top_p": 1.0,
            "max_tokens": 512,              # was 256: partisan replies (quote + rationale) were truncated
        }
        backoff, last_err, parse_failures = 5, None, 0
        for attempt in range(self.max_retries + 1):
            try:
                resp = requests.post(f"{self.base_url}/chat/completions", json=payload,
                                     headers=self._headers(), timeout=self.timeout)
            except requests.RequestException as e:            # network / timeout
                last_err = e
            else:
                if resp.status_code in NO_RETRY_SYSTEM:
                    raise LLMSystemError(f"HTTP {resp.status_code}: {resp.text[:200]}")
                if resp.status_code == 400:
                    raise LLMContentError(f"HTTP 400: {resp.text[:200]}")
                if resp.status_code == 429:
                    retry_after = _retry_after_seconds(resp, backoff)
                    log.warning("429 rate limited — retrying in %ds", retry_after)
                    time.sleep(retry_after)
                    backoff = min(backoff * 2, 60)
                    last_err = RuntimeError("429 rate limited")
                    continue
                if resp.status_code >= 500:
                    last_err = RuntimeError(f"HTTP {resp.status_code}")
                else:
                    raw = _reply_text(resp)          # None → malformed envelope (provider-side, transient)
                    if raw is None:
                        last_err = RuntimeError(f"malformed provider reply: {resp.text[:200]}")
                    else:
                        try:
                            return self._parse(raw)
                        except LLMContentError:
                            parse_failures += 1
                            if parse_failures >= 2:
                                raise
                            log.warning("unparseable reply, retrying once: %r", raw[:200])
                            continue
            log.warning("LLM error (attempt %d/%d): %s", attempt + 1, self.max_retries + 1, last_err)
            if attempt < self.max_retries:
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)
        raise LLMSystemError(f"LLM failed after {self.max_retries + 1} attempts: {last_err}")

    def _parse(self, raw: str) -> ClassificationResult:
        try:
            data = extract_json_object(raw)
        except Exception as e:
            raise LLMContentError(f"unparseable reply: {raw[:200]!r}") from e
        lbl = str(data.get("label", "")).strip().lower()
        if lbl not in {"partisan", "neutral"}:
            raise LLMContentError(f"invalid label {lbl!r}")
        quote = data.get("partisan_quote") or None
        return ClassificationResult(
            label=lbl,
            score=1.0 if lbl == "partisan" else 0.0,   # score is the label; model's score ignored by design
            rationale=str(data.get("rationale", ""))[:400],
            partisan_quote=str(quote)[:500] if quote else None,
        )


def _reply_text(resp: requests.Response) -> str | None:
    """Extract choices[0].message.content; None for non-JSON bodies, error objects
    (OpenRouter can return 200 with {"error": ...}), empty choices, or a missing message."""
    try:
        body = resp.json()
        content = body["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        return None
    return content if isinstance(content, str) else ""


def _retry_after_seconds(resp, default: int) -> int:
    try:
        return max(1, min(int(resp.headers.get("Retry-After", default)), 120))
    except ValueError:              # HTTP-date form
        return default
```

#### `sentiment-worker/worker.py`: the item loop

```python
        for item in batch:
            scrape_result_id = item["scrape_result_id"]
            url  = item.get("url", "")
            text = item.get("text") or ""
            post_heartbeat(worker_id, url, "analyzing")

            chunks = chunk_text(text, chunk_chars=chunk_chars)
            if not chunks:
                report_failure(scrape_result_id, model, prompt_version, "empty text")
                continue
            log.info("scrape_result_id=%d url=%s chunks=%d", scrape_result_id, url, len(chunks))

            try:
                results = [llm.classify(c) for c in chunks]
            except LLMContentError as e:
                log.warning("scrape_result_id=%d unclassifiable: %s", scrape_result_id, e)
                report_failure(scrape_result_id, model, prompt_version, str(e))
                continue
            except Exception as e:          # LLMSystemError or anything unexpected: never blame the item
                log.error("LLM unavailable (%s: %s) — abandoning batch, backing off", type(e).__name__, e)
                error_backoff.wait()
                break                       # nothing written: whole batch re-served next poll

            payload = {
                "scrape_result_id": scrape_result_id, "model": model, "prompt_version": prompt_version,
                "chunks": [{"chunk_index": i, "label": r.label, "score": r.score,
                            "rationale": r.rationale, "partisan_quote": r.partisan_quote}
                           for i, r in enumerate(results)],
            }
            try:
                resp = post_sentiment_batch(payload)
                log.info("scrape_result_id=%d labels=%s inserted=%s", scrape_result_id,
                         "".join("P" if r.label == "partisan" else "." for r in results), resp.get("inserted"))
            except Exception as e:
                # Nothing was written (single transaction), so the scrape is re-served next poll. Correct.
                log.error("POST /sentiment-result-batch failed scrape_result_id=%d: %s", scrape_result_id, e)
```

`report_failure` POSTs to `/sentiment-failure` on a best-effort basis (wrapped in try/except, like
`post_heartbeat`). The cost trade-off: a content failure on chunk 4 of 5 wastes 4 calls. That
is acceptable, because the alternative is silently incomplete data.

#### Coordinator endpoints (`coordinator/main.py`)

```python
from typing import Literal
from pydantic import BaseModel, Field

class ChunkResult(BaseModel):
    chunk_index: int = Field(ge=0)
    label: Literal["partisan", "neutral"]
    score: float
    rationale: str
    partisan_quote: str | None = None

class SentimentBatch(BaseModel):
    scrape_result_id: int
    model: str
    prompt_version: str
    chunks: list[ChunkResult] = Field(min_length=1)

class SentimentFailure(BaseModel):
    scrape_result_id: int
    model: str
    prompt_version: str
    error: str = Field(max_length=1000)


@app.post("/sentiment-result-batch")
async def post_sentiment_batch(payload: SentimentBatch, worker_name: str = Depends(require_api_key)):
    idx = sorted(c.chunk_index for c in payload.chunks)
    if idx != list(range(len(payload.chunks))):
        raise HTTPException(422, "chunk_index values must be exactly 0..n-1")
    inserted = await db.insert_sentiment_batch(app.state.pool, payload)
    log.info("worker=%s POST /sentiment-result-batch scrape_result_id=%d chunks=%d inserted=%d",
             worker_name, payload.scrape_result_id, len(payload.chunks), inserted)
    return {"ok": True, "inserted": inserted}


@app.post("/sentiment-failure")
async def post_sentiment_failure(payload: SentimentFailure, worker_name: str = Depends(require_api_key)):
    await db.record_sentiment_failure(app.state.pool, payload)
    return {"ok": True}
```

Phase 4 uses the existing `require_api_key` dependency. Phase 5 switches every endpoint,
these two included, to `require_role` (Q21). Remove `POST /sentiment-result` and `SentimentResult`. The only sentiment worker runs on
nalu01 and deploys together with the coordinator, and no external sentiment workers exist.

#### `coordinator/db.py`

```python
async def insert_sentiment_batch(pool, b) -> int:
    n = len(b.chunks)
    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = [(b.scrape_result_id, b.model, b.prompt_version, c.chunk_index, n,
                     c.label, c.score, c.rationale, c.partisan_quote) for c in b.chunks]
            # ON CONFLICT DO NOTHING keeps a duplicate POST (retry after a lost response) idempotent.
            result = await conn.fetch("""
                INSERT INTO sentiment_runs
                    (scrape_result_id, model, prompt_version, chunk_index, chunk_count,
                     label, score, rationale, partisan_quote)
                SELECT * FROM unnest($1::int[], $2::text[], $3::text[], $4::int[], $5::int[],
                                     $6::text[], $7::float8[], $8::text[], $9::text[])
                ON CONFLICT (scrape_result_id, model, prompt_version, chunk_index) DO NOTHING
                RETURNING id
            """, *map(list, zip(*rows)))
            await conn.execute("""
                DELETE FROM sentiment_failures
                WHERE scrape_result_id = $1 AND model = $2 AND prompt_version = $3
            """, b.scrape_result_id, b.model, b.prompt_version)
            return len(result)


async def record_sentiment_failure(pool, f):
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO sentiment_failures (scrape_result_id, model, prompt_version, attempts, last_error, last_attempt_at)
            VALUES ($1, $2, $3, 1, $4, now())
            ON CONFLICT (scrape_result_id, model, prompt_version) DO UPDATE
               SET attempts = sentiment_failures.attempts + 1,
                   last_error = EXCLUDED.last_error,
                   last_attempt_at = now()
        """, f.scrape_result_id, f.model, f.prompt_version, f.error)


async def get_unclassified_scrapes(pool, model, prompt_version, batch_size=20, max_attempts=5):
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT sr.id AS scrape_result_id, u.url, sr.title, sr.text, sr.scraped_at
            FROM scrape_results sr
            JOIN urls u ON u.id = sr.url_id
            LEFT JOIN sentiment_failures sf
                   ON sf.scrape_result_id = sr.id AND sf.model = $1 AND sf.prompt_version = $2
            WHERE sr.text_hash IS NOT NULL
              AND sr.status_code = 200
              AND sr.word_count >= 50
              AND NOT EXISTS (SELECT 1 FROM sentiment_runs sn
                              WHERE sn.scrape_result_id = sr.id AND sn.model = $1 AND sn.prompt_version = $2)
              AND (sf.attempts IS NULL OR sf.attempts < $4
                   OR sf.last_attempt_at < now() - interval '24 hours')
            ORDER BY COALESCE(sf.attempts, 0), sr.scraped_at DESC     -- see Q3
            LIMIT $3
        """, model, prompt_version, batch_size, max_attempts)
        return [dict(r) for r in rows]
```

Scores are sent as `float8[]` (Q18): asyncpg encodes Python floats natively for `float8`,
and Postgres applies the float8→numeric assignment cast on insert. The column stays `NUMERIC`.
The `NOT EXISTS` check is correct again, because writes are all-or-nothing. `unnest` sends one
round trip for all chunks. `asyncpg` maps Python lists to Postgres arrays, and the
`zip(*rows)` transposes rows into column arrays.

#### Model-aware `unclassified` (Finding 8)

```yaml
  coordinator:
    environment:
      ...
      SENTIMENT_MODEL: ${LLM_MODEL:-google/gemma-4-31b-it}     # same default as sentiment-worker (Q20)
      SENTIMENT_PROMPT_VERSION: ${PROMPT_VERSION:-v1}
      MAX_SENTIMENT_ATTEMPTS: ${MAX_SENTIMENT_ATTEMPTS:-5}
```

Pass these into `get_status` and reuse the eligibility predicate from
`get_unclassified_scrapes`, but count instead of limit. Add `"sentiment_failing": <count with attempts ≥ max>`
to the status JSON. That is a new key, so it is backwards compatible.

Also make **`google/gemma-4-31b-it`** the single default (Q20) in all of these places:
- the worker code default (`worker.py:96`). Today it is `anthropic/claude-haiku-4-5`, which is
  not even a valid OpenRouter id; the valid one is `anthropic/claude-haiku-4.5`.
- the compose default
- the `.env.example` value. Today both of those use `:free`.
- the coordinator's `SENTIMENT_MODEL` default.

That is the model the live `.env` actually runs, so a missing env var can never silently trigger
a full-corpus reclassification on a different model.

### 4.5 Repair existing data: `tools/repair_sentiment.py`

Legacy sets (`chunk_count IS NULL`) may be complete or truncated. The only way to know the
expected chunk count is to re-chunk the stored text with the same algorithm.

```python
"""Backfill sentiment_runs.chunk_count; delete incomplete legacy classification sets.

Run once after migrations 001–003, before 004:
  docker compose --profile tools run --rm tools python tools/repair_sentiment.py --dry-run
  docker compose --profile tools run --rm tools python tools/repair_sentiment.py
"""
import argparse, os, sys
from collections import defaultdict
import psycopg2

CHUNK_CHARS = int(os.environ.get("LLM_CHUNK_CHARS", 4000))


def chunk_text(text: str, chunk_chars: int = 4000) -> list[str]:
    # MUST stay identical to sentiment-worker/llm.py:chunk_text
    if not text:
        return []
    chunks = []
    while len(text) > chunk_chars:
        split_at = text.rfind(" ", 0, chunk_chars)
        if split_at == -1:
            split_at = chunk_chars
        chunk = text[:split_at].strip()
        if chunk:
            chunks.append(chunk)
        text = text[split_at:].strip()
    if text:
        chunks.append(text)
    return chunks


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    conn = psycopg2.connect(os.environ["DATABASE_URL"])
    with conn, conn.cursor() as cur:
        cur.execute("""
            SELECT sn.scrape_result_id, sn.model, sn.prompt_version,
                   array_agg(sn.chunk_index ORDER BY sn.chunk_index), sr.text
            FROM sentiment_runs sn JOIN scrape_results sr ON sr.id = sn.scrape_result_id
            WHERE sn.chunk_count IS NULL
            GROUP BY sn.scrape_result_id, sn.model, sn.prompt_version, sr.text""")
        complete, incomplete = [], []
        for sid, model, pv, idx, text in cur.fetchall():
            expected = len(chunk_text(text or "", CHUNK_CHARS))
            (complete if idx == list(range(expected)) else incomplete).append((sid, model, pv, expected, idx))

        print(f"complete sets: {len(complete)}   incomplete sets (to delete & reclassify): {len(incomplete)}")
        for sid, model, pv, expected, idx in incomplete[:20]:
            print(f"  scrape_result_id={sid} model={model} have={len(idx)} expected={expected}")
        if args.dry_run:
            conn.rollback(); return

        for sid, model, pv, expected, _ in complete:
            cur.execute("""UPDATE sentiment_runs SET chunk_count = %s
                           WHERE scrape_result_id=%s AND model=%s AND prompt_version=%s""",
                        (expected, sid, model, pv))
        for sid, model, pv, _, _ in incomplete:
            cur.execute("""DELETE FROM sentiment_runs
                           WHERE scrape_result_id=%s AND model=%s AND prompt_version=%s""", (sid, model, pv))
    print("done")


if __name__ == "__main__":
    main()
```

Caveats:
- This assumes `LLM_CHUNK_CHARS` was always 4000. It has been the default in `.env`,
  `.env.example` and compose since `07feba1`. If it ever changed, the dry run shows a
  suspiciously large "incomplete" count. Stop and investigate if it is more than a few percent.
- Pass `LLM_CHUNK_CHARS` to the `tools` service env, or rely on the default.
- The deleted sets are reclassified automatically by the worker. Cost is about
  (incomplete sets × average chunks) LLM calls.
- Add a unit test in `sentiment-worker/tests/` that imports both `chunk_text` copies and
  asserts identical output on a corpus of strings, so they cannot drift. The test can read
  `tools/repair_sentiment.py` by path.

### 4.6 Migration ordering (Phases 3 and 4 deploy together)

```
001_scrape_observations        (Phase 3)
002_sentiment_completeness     (Phase 4: chunk_count column, failures table, purge 'unknown')
003_rebuild_materialized_views (Phase 3+4: needs 001 and 002)
        → run tools/repair_sentiment.py
004_sentiment_chunk_count_not_null (guarded; fails with a clear message until repair has run)
```

On nalu01 (R2, Phases 3 and 4 deployed together), the first `migrate.py` run applies 001–003 and stops at 004 with the guard message. Locally, Phase 3 has already applied 001, so the Phase 4 run applies 002–003 and stops (Q30). Run the
repair, then run `migrate.py` again. The views exclude unrepaired sets in the meantime. Deploy
the new coordinator and sentiment worker **after** 002, because they write `chunk_count`.

### 4.7 Tests (`sentiment-worker/tests/`)
- `test_parse.py`: a valid reply returns the right label. A truncated JSON string raises
  `LLMContentError`. `"label": "Partisan "` normalizes. A code-fenced reply parses (existing
  `extract_json_object` behavior).
- `test_classify_errors.py`: monkeypatch `requests.post` to return 402, 400, 500×4, and
  200-with-error-body, and assert which exception type is raised and how many calls were made.
- `test_chunk_parity.py`: the two `chunk_text` copies are identical.
- Worker loop: a fake `LLMClient` that raises `LLMContentError` on chunk 2 → assert no batch
  POST and one failure POST. One that raises `LLMSystemError` → assert the batch is abandoned.

### 4.8 Verification
```sql
-- no partial sets remain
SELECT COUNT(*) FROM (SELECT 1 FROM sentiment_runs GROUP BY scrape_result_id, model, prompt_version
                      HAVING COUNT(*) <> MAX(chunk_count)) x;                         -- expect 0
SELECT COUNT(*) FROM sentiment_runs WHERE label NOT IN ('partisan','neutral');        -- expect 0
SELECT attempts, COUNT(*), left(max(last_error),80) FROM sentiment_failures GROUP BY 1 ORDER BY 1;
```
In `/status`, `unclassified` should fall to about 0 within a day. `sentiment_failing` should
be small. Investigate its `last_error` values: content-length 400s may need a smaller
`LLM_CHUNK_CHARS`.

---

## Phase 5: API security and public status (Findings 5, 6)

### 5.1 Finding 6: no roles on API keys

#### Problem
`require_api_key` (`main.py:82–87`) answers only "is this a known key". Every key can do
everything:
- `POST /admin/start-cycle` **resets every URL's attempts and flags mid-cycle**.
- `POST /admin/reload-keys`.
- `POST /result` for any `job_id`, which can delete another worker's job.
- `POST /sentiment-result*`, which can write arbitrary labels that end up on the public site.

This is noted as deferred in `feature-automation.md` ("The coordinator has no role-based auth")
and `external-api.md` Todo ("Add role-based key checks"). It must be done before any key leaves
your machines (FRIEND_SETUP).

#### Design: roles in `keys.json`, backwards compatible

```json
{
  "<admin-key>":     {"name": "admin",       "role": "admin"},
  "<scraper-key-1>": {"name": "scraper-1",   "role": "scraper"},
  "<scraper-key-2>": {"name": "scraper-2",   "role": "scraper"},
  "<sentiment-key>": {"name": "sentiment-1", "role": "sentiment"}
}
```

The old format (`"<key>": "name"`) still loads, with an inferred role and a warning, so the
coordinator never locks everyone out during the transition. Note the **rename
`sentiment` → `sentiment-1`**: the name now doubles as the heartbeat identity (§5.2) and
must match `WORKER_LOCATIONS` and the frontend's `w.id.includes('sentiment')` check. That is
safe because the sentiment worker never writes `scraped_by`.

| Endpoint | Roles allowed (admin always allowed) |
|---|---|
| `GET /work`, `POST /result` | scraper |
| `GET /sentiment-work`, `POST /sentiment-result-batch`, `POST /sentiment-failure` | sentiment |
| `POST /heartbeat`, `GET /status` | scraper, sentiment |
| `POST /admin/*` | admin only |
| `GET /healthz`, `GET /public/status` | public |

```python
from dataclasses import dataclass

VALID_ROLES = {"admin", "scraper", "sentiment"}


@dataclass(frozen=True)
class Caller:
    name: str
    role: str

api_keys: dict[str, dict] = {}     # key -> {"name": ..., "role": ...}


def _normalize_entry(value) -> dict | None:
    if isinstance(value, str):                       # legacy {"key": "name"}
        role = "admin" if value == "admin" else "sentiment" if value.startswith("sentiment") else "scraper"
        log.warning("keys.json legacy entry for %r — inferred role=%s; migrate to {name, role}", value, role)
        return {"name": value, "role": role}
    if isinstance(value, dict) and value.get("role") in VALID_ROLES and value.get("name"):
        return {"name": value["name"], "role": value["role"]}
    log.error("keys.json: invalid entry %r — skipped", value)
    return None


def reload_keys(*_):
    global api_keys
    raw = json.loads(KEYS_FILE.read_text()) if KEYS_FILE.exists() else {}
    api_keys = {k: e for k, v in raw.items() if (e := _normalize_entry(v))}
    log.info("Keys reloaded: %d key(s) %s", len(api_keys),
             sorted(f"{e['name']}:{e['role']}" for e in api_keys.values()))


def require_role(*roles: str):
    async def dep(request: Request) -> Caller:
        entry = api_keys.get(request.headers.get("X-API-Key", ""))
        if not entry:
            raise HTTPException(401, "Invalid or missing API key")
        if entry["role"] != "admin" and entry["role"] not in roles:
            raise HTTPException(403, f"role '{entry['role']}' may not call this endpoint")
        return Caller(name=entry["name"], role=entry["role"])
    return dep
```

Usage: `caller: Caller = Depends(require_role("scraper"))`, then `caller.name` wherever
`worker_name` was used; `Depends(require_role())` for admin-only endpoints. `require_api_key` is
deleted. The workers already treat any non-2xx as an error with backoff, so a
mis-roled key shows up as a clear log line, not a crash.

Also, `POST /result` checks that the job belongs to the caller (Q22). That stops one scraper
from completing or deleting another's job.
- `complete_job` gains `owner: str | None`. `main.py` passes `None` for admin callers and
  `caller.name` otherwise.
- The job select becomes `SELECT url_id, claimed_by FROM jobs WHERE id = $1 FOR UPDATE`.
- If `owner is not None and job["claimed_by"] != owner`, it raises `JobOwnershipError` (a new
  exception class in `db.py`). `post_result` maps that to **403**, alongside the existing
  `ValueError` → 404.

`tools/generate_key.py`:

```python
import json, secrets, sys
ROLES = ("admin", "scraper", "sentiment")
name = sys.argv[1] if len(sys.argv) > 1 else input("Name (e.g. scraper-3): ")
role = sys.argv[2] if len(sys.argv) > 2 else input(f"Role {ROLES}: ")
if role not in ROLES:
    sys.exit(f"role must be one of {ROLES}")
key = secrets.token_hex(32)
print(f"\nKey for '{name}' ({role}):\n{key}\n")
print("Add to coordinator/keys.json:")
print(f'  "{key}": {json.dumps({"name": name, "role": role})}')
```

### 5.2 Finding 5: `/public/status` cost, caching and heartbeat spoofing

#### Problem in depth
- **Cost.** `get_status` (`db.py:267–375`) runs 9 queries per call. `all_time` and
  `by_worker` aggregate **all** of `scrape_results`, and `unclassified` anti-joins all of
  `scrape_results` against `sentiment_runs`. These grow without limit. After Phase 3, the
  `attempts` CTE also scans observations, which grow by about 1,200 rows/day.
- **Fan-out.** Every open browser tab on hatch.watch polls every 15 s (`index.html`
  `setInterval(fetchStatus, 15000)`, `research_9may.md` §7). With N visitors that is N/15
  status calls per second, each a full table aggregate, with no caching anywhere. nginx just
  proxies (`epee01/nginx.conf`). Cloudflare does not cache it: it is not a static extension and
  has no cache headers. A modest traffic spike, or one script polling hard, puts load on the
  same Postgres the pipeline uses.
- **Spoofing.** `POST /heartbeat` (`main.py:187–198`) trusts `payload.worker_id` and
  `payload.url`. Any key holder can make any name appear on the public map with any "URL"
  string, and can grow `_worker_state` without limit with random IDs. The frontend escapes the
  output (`escHtml`), so this is content injection, not XSS. It still puts attacker-chosen text
  on your public page.
- `datetime.utcnow()` (lines 159, 195) is deprecated in 3.12. It also yields naive datetimes;
  fix both together.

#### Fix

**(a) In-process cache** in `main.py`, so repeated public calls collapse to one DB hit per TTL:

```python
import time
STATUS_CACHE_SECONDS = float(os.environ.get("STATUS_CACHE_SECONDS", 10))
_status_cache: dict = {"at": 0.0, "data": None}
_status_lock = asyncio.Lock()


async def cached_status() -> dict:
    fresh = lambda: _status_cache["data"] is not None and time.monotonic() - _status_cache["at"] < STATUS_CACHE_SECONDS
    if fresh():
        return _status_cache["data"]
    async with _status_lock:            # one refresher; concurrent callers wait, then hit the cache
        if fresh():
            return _status_cache["data"]
        data = await db.get_status(app.state.pool, cycle_started_at=app.state.cycle_started_at,
                                   max_scrape_attempts=MAX_SCRAPE_ATTEMPTS, ...)
        _status_cache.update(at=time.monotonic(), data=data)
        return data


def invalidate_status_cache():
    _status_cache["at"] = 0.0
```

- `/public/status` and `/status` both use `cached_status()`.
- `admin_start_cycle` calls `invalidate_status_cache()`, so a new cycle shows immediately.
- `/public/status` returns `Cache-Control: public, max-age=10`, via `Response` headers or
  FastAPI's `response: Response` parameter.

**(b) nginx micro-cache on epee01** (`epee01/nginx.conf`), so even the Tailscale hop is
collapsed. `conf.d/*.conf` is included inside `http {}` in the `nginx:alpine` image, so
`proxy_cache_path` is valid at the top of `default.conf`:

```nginx
proxy_cache_path /var/cache/nginx/status levels=1 keys_zone=status_cache:1m max_size=5m inactive=60s;

server {
    listen 80;

    location = /api/status {
        proxy_pass http://100.99.91.99:8000/public/status;
        proxy_set_header Host $host;
        proxy_cache status_cache;
        proxy_cache_valid 200 10s;
        proxy_cache_lock on;                                  # one upstream fetch per expiry
        proxy_cache_use_stale error timeout updating http_500 http_502 http_503;
        add_header X-Cache-Status $upstream_cache_status;
        proxy_connect_timeout 3s;
        proxy_read_timeout 10s;
    }

    location / {
        root /usr/share/nginx/html;
        index index.html;
        try_files $uri $uri/ =404;
    }
}
```

`proxy_cache_use_stale error timeout` means the status modal keeps showing the last good data
for a while if nalu01 is down, instead of an error. If you would rather fail fast, the
frontend's graceful-degradation path already exists (`feature-status.md` Phase 4). See
[Q9](#questions-concerns-and-ambiguities). Per-IP rate limiting (`limit_req`) is **not** useful
here: behind Cloudflare and the tunnel, `$remote_addr` is Cloudflare or localhost. Caching is
the right tool.

Deploy on epee01:
```bash
docker compose -f epee01/docker-compose.yml up -d --force-recreate
curl -sI localhost:8080/api/status | grep X-Cache
```
Run the `curl` twice: the first shows `MISS`, then `HIT`.

**(c) Heartbeat identity comes from the key:**

```python
from pydantic import field_validator

class HeartbeatPayload(BaseModel):
    worker_id: str | None = None                                  # ignored, kept for old workers
    url: str | None = Field(default=None, max_length=500)
    action: Literal["scraping", "analyzing", "waiting"]

    @field_validator("url")
    @classmethod
    def http_only(cls, v):
        if v is not None and not v.startswith(("http://", "https://")):
            raise ValueError("url must be http(s)")
        return v


@app.post("/heartbeat")
async def post_heartbeat(payload: HeartbeatPayload,
                         worker_name: str = Depends(require_role("scraper", "sentiment"))):
    _worker_state[worker_name] = {          # identity = key name; bounded by number of keys
        "url": payload.url, "action": payload.action,
        "updated_at": datetime.now(timezone.utc),
    }
    return {"ok": True}
```

In `get_public_status`: `age = (datetime.now(timezone.utc) - state["updated_at"]).total_seconds()`.
The workers keep sending `worker_id`, which is harmless. The `WORKER_ID` env var becomes a
log label only.

### 5.3 Deploy order for Phase 5

The negative tests (step 4) run locally against `localhost:8000`. Steps 1–3 on nalu01 are
`[ops]`, but the local `coordinator/keys.json` gets the same format conversion during the run.
It is gitignored and local only, so convert it in place and keep a `.bak` copy.
1. Write the new-format `keys.json` on nalu01, including the `sentiment` → `sentiment-1`
   rename. Add `sentiment-1` to `WORKER_LOCATIONS` in `.env` if you want it on the map
   (that was an open item in `feature-morestatus.md` line 360).
2. Deploy the coordinator. It reads `keys.json` at startup (`lifespan`).
3. Check the coordinator log line `Keys reloaded: 4 key(s) ['admin:admin', 'scraper-1:scraper', …]`.
4. Negative tests:
   - `curl -X POST -H "X-API-Key: $SCRAPER_KEY_1" …/admin/start-cycle` → 403.
   - A scraper key calling `GET /sentiment-work` → 403.
   - A heartbeat with `url: "javascript:…"` → 422.

---

## Phase 6: Scheduler and ops (Findings 8, 9)

### 6.1 Scheduler: consistent schedule hour, catch-up after downtime

#### Problems
- `tools/scheduler.py:9` defaults `SCHEDULE_HOUR` to `3` and `docker-compose.yml:148` passes
  `${SCHEDULE_HOUR:-3}`. The coordinator (`main.py:12`, `docker-compose.yml:35`) defaults to
  `13`. Today they agree only because `.env` sets `SCHEDULE_HOUR=13`. If that line is lost,
  the scheduler fires at 5 pm HST while the status UI's `next_run_at` says 3 am.
  `research_9may.md` ("Why SCHEDULE_HOUR is inconsistent") claims compose now passes 13 to
  both. It does not.
- `main()` computes `wait` once and does `time.sleep(wait)` for up to 24 h (lines 69–71). Any
  outage, reboot or container restart **over** the scheduled minute skips that day entirely.
  This is how the May power outage cost a cycle (README). After a restart at 13:05 the scheduler
  waits about 24 h. Long sleeps are also fragile across host suspend and clock jumps.

#### Fix
- Change the default to `13` in `scheduler.py` and in the compose `scheduler` service.
- **Catch-up logic:** the scheduler wakes every few minutes and asks "has a cycle started since
  the most recent scheduled time?" The source of truth is `cycle_started_at` from
  `/public/status` (the `cycle_state` table), so manual cycles count too and there is no
  double-run.

```python
CHECK_EVERY_SECONDS = 300


def most_recent_target(now):
    t = now.replace(hour=SCHEDULE_HOUR, minute=0, second=0, microsecond=0)
    return t if now >= t else t - timedelta(days=1)


def last_cycle_started():
    r = requests.get(f"{COORDINATOR_URL}/public/status", timeout=15)
    r.raise_for_status()
    v = r.json().get("cycle_started_at")
    return datetime.fromisoformat(v) if v else None


def main():
    ...
    if SCHEDULE_INTERVAL_HOURS:           # test mode: unchanged behaviour
        ...
    while True:
        now = datetime.now(timezone.utc)
        target = most_recent_target(now)
        try:
            last = last_cycle_started()
        except Exception as e:
            log(f"coordinator unreachable ({e}); retrying in {CHECK_EVERY_SECONDS}s")
            time.sleep(CHECK_EVERY_SECONDS)
            continue
        if last is None or last < target:
            late = (now - target).total_seconds() / 60
            log(f"=== Daily run starting (scheduled {target.isoformat()}, {late:.0f} min late) ===")
            daily_run()                   # refresh_views → sync_urls → start_cycle → report (§6.3, §6.4)
        time.sleep(CHECK_EVERY_SECONDS)
```

Edge case: you start a manual cycle at 12:50 UTC. At 13:00 the target is today 13:00 and
`last` (12:50) is earlier, so it runs again. That is acceptable and matches current behavior.
To skip, start manual cycles after 13:00 or accept the double. See
[Q10](#questions-concerns-and-ambiguities).

### 6.2 Materialized view refresh (Finding 9)

Nothing refreshes `mv_latest_sentiment` and `mv_partisan_over_time`. `research_9may.md`
("Why materialized views") says the offline `data.json` pipeline refreshes them; `output.txt`
shows it being done by hand. Add `tools/refresh_views.py`:

```python
import os, time, psycopg2
VIEWS = ("mv_latest_sentiment", "mv_partisan_over_time")
conn = psycopg2.connect(os.environ["DATABASE_URL"])
conn.autocommit = True                 # run each REFRESH outside an explicit transaction block
with conn.cursor() as cur:
    for v in VIEWS:
        t0 = time.time()
        cur.execute(f"REFRESH MATERIALIZED VIEW CONCURRENTLY {v}")   # unique indexes exist → no read lock
        print(f"refreshed {v} in {time.time()-t0:.1f}s", flush=True)
conn.close()
```

The scheduler runs it at the start of each daily run, which captures the previous cycle's
completed classifications. The offline `data.json` build can keep refreshing too. Also add the
manual command to `deploy.md`:
`docker compose run --rm scheduler python tools/refresh_views.py`.

### 6.3 Backups: implement `feature-backups.md`, with its open concerns resolved

**Split for this run.** Write the script and units **into the repo**, as `ops/backup/sentimentor-backup.sh`,
`ops/backup/sentimentor-backup.service`, `ops/backup/sentimentor-backup.timer` and
`ops/backup/sentimentor-alert@.service`. Today they would only exist as copy-paste blocks on a
host. Make the container name, remote host, paths and webhook overridable through an
`EnvironmentFile`. Test locally with `REMOTE_HOST` unset, which skips the rsync: the dump, trap,
`gzip -t` and size check run against the local container. Installing on nalu01 and the epee01
side are `[ops]`.

`feature-backups.md` is a complete, good plan: pg_dump → gzip → rsync to epee01 → a systemd
timer at 02:00 with `Persistent=true`. None of it was implemented (no checkboxes, no
artifacts). Implement it as written, with these amendments (numbering follows its
"Notes, Questions, and Concerns"):

| # | Concern | Resolution |
|---|---|---|
| 1 | A failed dump leaves a partial `.gz` | Add `trap 'rm -f "${FILEPATH}"' ERR` before the dump. Also verify the result: `gzip -t "${FILEPATH}"` and fail if it is under 1 MB (`[ $(stat -c%s "$FILEPATH") -gt 1000000 ]`). |
| 2 | SSH key path under sudo/systemd | Use an absolute path, e.g. `/root/.ssh/sentimentor_backup` (key generated as root). The service runs as root, so keep everything root-owned and simple. |
| 3 | `rsync --delete` mirrors deletions to epee01 | **Remove `--delete`.** epee01 is the independent copy. Add a separate prune on epee01 (`find … -mtime +30 -name 'sentimentor-2*' -delete`, daily only, never monthly) via its own timer, or just prune from the script over ssh. |
| 4 | No alert on failure | `OnFailure=sentimentor-alert@%n.service` in the service unit. The alert unit runs `curl -fsS -d "backup failed on nalu01" "$ALERT_WEBHOOK_URL"` (same webhook as §6.4). |
| 5 | `init.sql` vs restore conflicts | Dump with `pg_dump --clean --if-exists`. Restore into a fresh volume works whether or not `init.sql` ran. Also restore `schema_migrations` (it is in the dump), so `migrate.py` knows the state. |
| 6 | `epee01` hostname resolution | Use the Tailscale MagicDNS name (`epee01`, or `epee01.<tailnet>.ts.net`), and verify with `ping` from nalu01 as root. |
| 7 | epee01 disk | Covered by the prune in row 3. |
| — | `StrictHostKeyChecking=no` in the script | Change to `accept-new`, which pins on first use. `no` accepts a changed host key silently. |
| — | Never tested | Add a **quarterly restore drill**: `feature-backups.md` Part 3 "Restore: Test" into a scratch container, then check row counts against production. Put it on the calendar. |

Size check: the §0.3 snapshot gives the DB size. Gzip of mostly-text data is about 4–6×, so
seven dailies plus monthlies stay small.

### 6.4 Alerting and a daily summary (Finding 9)

Everything is silent today. Seven months could have passed with the scheduler dead and nothing
would have said so. Add two optional env vars to the scheduler. Both are no-ops when unset.

- `ALERT_WEBHOOK_URL`: plain-text POST on problems and a daily summary. This works directly
  with ntfy (`https://ntfy.sh/<random-topic>` or a self-hosted ntfy). Slack and Discord need a
  JSON body; add a tiny adapter if you pick one of those. See [Q7](#questions-concerns-and-ambiguities).
- `HEALTHCHECK_PING_URL`: a dead-man's switch (healthchecks.io or a self-hosted equivalent).
  The scheduler GETs it after each successful daily run. The service alerts **you** when the
  ping stops, which catches a dead scheduler, a dead coordinator, or nalu01 being down. It is
  the only kind of alert that works when the thing that should send the alert is itself broken.

```python
def notify(msg: str):
    log(f"NOTIFY: {msg}")
    if ALERT_WEBHOOK_URL:
        try:
            requests.post(ALERT_WEBHOOK_URL, data=msg.encode(), timeout=10)
        except Exception as e:
            log(f"notify failed: {e}")


def daily_run():
    ok = True
    ok &= run_step("refresh_views", [sys.executable, "tools/refresh_views.py"])
    prev = previous_cycle_summary()          # GET /status with ADMIN_KEY before resetting
    ok &= run_step("sync_urls", [sys.executable, "tools/sync_urls.py"])
    try:
        start_cycle()
    except Exception as e:
        ok = False; notify(f"sentimentor: start_cycle failed: {e}")
    if prev:
        t, s = prev["this_run"], prev["sentiment_runs"]
        pct_failed = 100 * t["failed"] / max(t["total"], 1)
        msg = (f"sentimentor daily: last cycle {t['good']}/{t['total']} ok, {t['failed']} failed "
               f"({pct_failed:.0f}%), unclassified={s['unclassified']}")
        if pct_failed > ALERT_FAILED_PCT or s["unclassified"] > ALERT_UNCLASSIFIED:
            msg = "⚠ " + msg
        notify(msg)
    if ok and HEALTHCHECK_PING_URL:
        requests.get(HEALTHCHECK_PING_URL, timeout=10)
```

`run_step` is the existing `run_sync_urls` (lines 30–42) generalized. It returns `False` and
calls `notify(...)` on a non-zero exit. Defaults: `ALERT_FAILED_PCT=15`, `ALERT_UNCLASSIFIED=200`.
Only counts are sent to the external service, never URLs or content.

### 6.5 Compose changes (scheduler)

```yaml
  scheduler:
    ...
    environment:
      DATABASE_URL: postgresql://sentimentor:${POSTGRES_PASSWORD}@postgres:5432/sentimentor
      COORDINATOR_URL: http://coordinator:8000
      ADMIN_KEY: ${ADMIN_KEY}
      SCHEDULE_HOUR: ${SCHEDULE_HOUR:-13}              # was :-3
      SCHEDULE_INTERVAL_HOURS: ${SCHEDULE_INTERVAL_HOURS:-}
      CYCLE_URL_LIMIT: ${CYCLE_URL_LIMIT:-}
      ALERT_WEBHOOK_URL: ${ALERT_WEBHOOK_URL:-}
      HEALTHCHECK_PING_URL: ${HEALTHCHECK_PING_URL:-}
      ALERT_FAILED_PCT: ${ALERT_FAILED_PCT:-15}
      ALERT_UNCLASSIFIED: ${ALERT_UNCLASSIFIED:-200}
```

---

## Phase 7: Cleanup (Findings 8, 9)

### 7.1 Dead code in `coordinator/db.py`
| Location | What | Action |
|---|---|---|
| `fail_job` (193–198) | Never called. If it were, it would leave a `status='failed'` row that `reclaim_timed_out_jobs` (which only deletes `in_progress`) never removes. That row would not block re-dispatch (`claim_job` only checks `in_progress`), but it leaks. | Delete. |
| `complete_job` 140–141 | "arrived late" warning: jobs only ever hold `in_progress`; a reclaimed job is deleted, so you get `None` → 404. | Removed in §3.1. |
| `complete_job` 182–185 | `fetchval` fallback: `ON CONFLICT DO UPDATE … RETURNING` always returns a row. | Removed in §3.1. |
| `jobs.status`, `jobs.error`, `jobs.completed_at`, `jobs.job_type` | Always `in_progress` / NULL / NULL / `scrape`. | Leave them (harmless). Note this in the README schema section. |
| `urls.scrape_interval_hours` | Dead since cycles replaced per-URL intervals (`bugfix-pending.md` Q7). | Leave. A drop is optional in a later migration. |
| `sentiment_runs.label_override` | Nothing sets it. | Leave. It is reserved for manual review, and the views already carry it. |

### 7.2 `datetime.utcnow()`
Covered by §5.2 (`main.py:159, 195`). Grep for any other occurrences after the edits:
`grep -rn utcnow --include=*.py .`

### 7.3 Configurable reclaim window
`db.py:208` hardcodes `interval '5 minutes'`. Make it `JOB_TIMEOUT_SECONDS` (default 300) and
log a warning at startup if it is below `FETCH_TIMEOUT + 60`, when the coordinator can see
that value. Otherwise just document the invariant. A reclaim racing a slow but legitimate
fetch is what produces the 404 "result lost" path. The `FOR UPDATE` in §3.1 makes the race
safe, but the invariant keeps it rare.

### 7.4 Stale config text
- `.env.example` line 20: `# GOTO_TIMEOUT: ms to wait for page load (tries networkidle, falls back to domcontentloaded)`
  → `(waits for the load event; on non-timeout errors retries with domcontentloaded)`.
- `.env.example`: `FETCH_TIMEOUT=60` (§2.1). Add `SENTIMENT_*`, `ALERT_*`, `HEALTHCHECK_PING_URL`,
  `STATUS_CACHE_SECONDS`, `JOB_TIMEOUT_SECONDS` and `MAX_SENTIMENT_ATTEMPTS` with comments.
  Replace `:free` in `LLM_MODEL` with the model actually used.
- `.env` (nalu01 and Mac): delete the dead `SCHEDULER_TEST_LIMIT` comment lines. They were
  replaced by `CYCLE_URL_LIMIT` (`bugfix-pending.md` Q9).

### 7.5 `tools/sync_urls.py`: refresh metadata
`sync_urls.py:84–98`:
- The `domains` upsert updates `organization`, `domain_type` and `last_seen_at`, but not
  `city`, `state` or `security_contact`.
- The `urls` insert is `ON CONFLICT (url) DO NOTHING`, so `urls.organization` and
  `urls.domain_type` keep whatever CISA said on first insert. Those denormalized copies are
  what `mv_latest_sentiment` and the export publish.

```sql
INSERT INTO domains (domain, organization, city, state, domain_type, security_contact, first_seen_at, last_seen_at)
VALUES (%s, %s, %s, %s, %s, %s, now(), now())
ON CONFLICT (domain) DO UPDATE SET
    organization     = EXCLUDED.organization,
    city             = EXCLUDED.city,
    state            = EXCLUDED.state,
    domain_type      = EXCLUDED.domain_type,
    security_contact = EXCLUDED.security_contact,
    last_seen_at     = now();

INSERT INTO urls (domain, url, scrape_interval_hours, active, organization, domain_type)
VALUES (%s, %s, 24, true, %s, %s)
ON CONFLICT (url) DO UPDATE SET
    organization = EXCLUDED.organization,
    domain_type  = EXCLUDED.domain_type,
    updated_at   = now()
WHERE (urls.organization, urls.domain_type) IS DISTINCT FROM (EXCLUDED.organization, EXCLUDED.domain_type)
RETURNING (xmax = 0) AS inserted;
```

**It must not touch `active`**, so manual deactivations (§7.6) survive the daily sync. The
`RETURNING (xmax = 0)` trick distinguishes insert (true) from update (false). With the `WHERE`
clause, an unchanged row returns no row, which you can count as "existing". Update the
counters at lines 100–103 for three outcomes: inserted, updated, unchanged.

`domains.agency` stays unpopulated (`init.sql:8`). The CISA CSV has no agency column. Its header
on 2026-12-06 was `Domain name,Domain type,Organization name,Suborganization name,City,State,Security contact email`,
and `Organization name` (already stored as `organization`) is the agency (Q19). Mapping
`Suborganization name` would be new scope, so it is left for later.

### 7.6 URL list hygiene: the URLs that always fail, and the priority domains `[ops]` (needs 5+ real cycles; not in this run)

After Phases 2 and 3 have run for **at least 5 cycles**, failure reasons are real:

```sql
SELECT u.id, u.url,
       COUNT(DISTINCT sr.cycle_started_at)                     AS failed_cycles,
       string_agg(DISTINCT left(sr.error, 60), ' | ')          AS errors
FROM urls u
JOIN scrape_results sr ON sr.url_id = u.id AND sr.text_hash IS NULL
WHERE u.active
  AND NOT EXISTS (SELECT 1 FROM scrape_observations o
                  WHERE o.url_id = u.id AND o.observed_at > now() - interval '14 days')
GROUP BY u.id, u.url
HAVING COUNT(DISTINCT sr.cycle_started_at) >= 5
ORDER BY failed_cycles DESC;
```

Review by hand. Per `overview.md`, there is no auto-deactivation by design. Typical outcomes:
- `ERR_NAME_NOT_RESOLVED`: the domain is registered but has no website. Deactivate.
- `HTTP 403`: bot-blocked. Keep it (the signal matters), or try the `www.` variant.
- Redirect-only domains: point `url` at the canonical host.

```sql
UPDATE urls SET active = false, notes = 'Dec 2026: NXDOMAIN 5+ cycles', updated_at = now() WHERE id = ANY(%s);
```

Also close out `plan-current-urls.md` Phase 5 (5a–5d): run `gap_report.py` and decide on the
35 priority domains it lists.

Optional storage hygiene: error rows accumulate (one per attempt). Most are from the Finding 1
era and are meaningless. Prune error rows older than 90 days, which keeps status history for
recent cycles:
`DELETE FROM scrape_results WHERE text_hash IS NULL AND scraped_at < now() - interval '90 days';`
No foreign keys point at error rows (observations and sentiment only reference success rows).
Take a backup first.

### 7.7 Playwright / stealth bump (separate, after everything is stable). Not in this run.

`playwright==1.44.0` with image `v1.44.0-jammy` and `playwright-stealth==1.0.6` date from
spring 2024. Newer Chromium matters for site compatibility and fingerprint plausibility.
- Bump the pip version and the Dockerfile tag **in lockstep**. The image tag must equal the pip
  version, or the browser binaries won't match.
- `playwright-stealth` 2.x changed its API (`Stealth().apply_stealth_sync(page)` instead of
  `stealth_sync(page)`). **Verify against its README before upgrading.** This is the riskiest
  dependency change, so do it alone and compare a full cycle's success rate and word counts
  against the previous cycle.
- Run it as a separate deploy. Do not bundle it with the correctness fixes, or a regression
  can't be attributed.

### 7.8 Docs and README

In this run: the README, banners and `deploy.md` updates. **Not** in this run: the `git mv` into
`docs/`, which waits until after this plan is complete so its paths stay valid.

- **README.md**: currently an LLM help prompt (uncommitted change). Replace it with:
  - a one-paragraph description and an architecture diagram (from `research-dec.md` §2)
  - a quickstart pointing at `deploy.md`
  - common operations (start cycle, status, migrate, refresh views, logs)
  - a links table to the docs

  Move the current text to `docs/archive/2026-05-scraper-discrepancy-prompt.md`, or delete it.
- **Reorganize**:
  - Plan and feature docs move to `docs/plans/` (`phase0.md` … `feature-*.md`,
    `bugfix-*.md`, this file).
  - Research docs move to `docs/research/`.
  - `deploy.md`, `external-api.md` and `FRIEND_SETUP.md` move to `docs/`.
  - Use `git mv` so history follows.
- **Banners** (one line at the top of each):
  - `bugfix-scrapes.md`: root cause superseded (§2.1).
  - `research_9may.md`: two factual errors.
    - "keys are SHA-256 hashes": wrong. `keys.json` stores raw tokens. Treat the file as a
      secret.
    - "compose passes 13 to both": wrong (fixed in §6.1).
  - `feature-automation.md`: describes the removed `/admin/reset-completed` and
    `SCHEDULER_TEST_LIMIT`. Superseded by `bugfix-pending.md`.
  - `deploy.md`:
    - Replace the `reset-completed` / `jobs.pending` instructions with `start-cycle` and
      `urls_awaiting`.
    - Add the `migrate.py` step to Step 5.
    - Add `refresh_views` and the `repair_sentiment` note.
- `FRIEND_SETUP.md`: stays as is until `external-api.md` is done. Add a note that it is
  blocked on Phase 5 roles.

---

## Phase 8: Deploy and verification runbook `[ops]`

Everything in this phase happens on the deployment boxes, after the local run.
[Phase L](#phase-l-local-stack-on-this-mac) is the local counterpart. Moving to nalu01 brings
four differences:
- `COORDINATOR_BIND=100.99.91.99` in nalu01's `.env` (§L.2).
- The images are built natively on amd64. The local amd64 smoke build has already proven they build.
- `keys.json` and `WORKER_LOCATIONS` are converted on the box (§5.3).
- Migrations run against the real DB after the §0.4 backup, and §0.3 confirms the May baseline first.

Recommended release grouping. Each release is independently verifiable.

| Release | Contents | Risk | Rollback |
|---|---|---|---|
| **R0** | Phase 0 (secrets, snapshot, manual backup) | none | n/a |
| **R1** | Phase 2 scraper hotfix (`FETCH_TIMEOUT=60`) | low: worker only, API-compatible | redeploy the previous image (`git checkout bb6d47c -- scraper-worker && docker compose build …`) |
| **R2** | Phases 1+3+4: migrate.py, migrations 001–004, repair script, coordinator + sentiment worker | **medium: schema** | restore the §0.4 / §6.3 backup. Migrations are forward-only. |
| **R3** | Phase 5: roles, keys.json format, status cache, heartbeat; epee01 nginx | low | old `keys.json` format still loads; revert coordinator |
| **R4** | Phase 6: scheduler, refresh_views, backups timer, alerting | low | revert the scheduler container |
| **R5** | Phase 7: cleanup, sync_urls, docs, URL hygiene (after 5+ cycles) | low | — |
| **R6** | §7.7 Playwright bump (optional) | medium | pin back |

**R2 procedure (nalu01):**
```bash
# 0. backup (Phase 0.4 command), then:
git pull
docker compose stop sentiment-worker                       # avoid writes during migration
docker compose --profile tools build tools
docker compose --profile tools run --rm tools python tools/migrate.py --status
docker compose --profile tools run --rm tools python tools/migrate.py           # 001–003 apply, 004 stops with guard msg
docker compose --profile tools run --rm tools python tools/repair_sentiment.py --dry-run
docker compose --profile tools run --rm tools python tools/repair_sentiment.py
docker compose --profile tools run --rm tools python tools/migrate.py           # 004 applies
docker compose up -d --build --no-deps --force-recreate coordinator sentiment-worker
docker compose logs -f coordinator sentiment-worker
```

**Post-release checks (all releases):** re-run the §0.3 SQL snapshot and compare. Release-specific
checks are in §2.4, §3.5, §4.8 and §5.3.

**Success criteria after R1+R2, measured over 3 full cycles:**
- `this_run.failed` / `this_run.total` is under 10%. The remainder should be mostly real
  failures (NXDOMAIN, 403).
- No `SUBPROCESS TIMEOUT` lines with a fast preceding `GOTO OK`.
- `unclassified` falls to about 0 within each day. No partial sets. No non-partisan/neutral labels.
- `mv_partisan_over_time.total_classified` is stable day to day (± URL count changes).
- Every URL in `mv_latest_sentiment` has a scrape that succeeded at some point (2b).

---

## Questions, Concerns, and Ambiguities

Each item has a recommendation. Implementation proceeds with the recommendation unless you
say otherwise.

1. **Should HTTP ≥ 400 count as a failed scrape?** (§2.2) It gets retried 3× per cycle and
   counts as "failed" in stats. *Recommend yes.* A 403 page's text is a block page, not
   content, and the stats should be honest. The alternative is to store it as a success with a
   warning, which keeps today's single attempt.
2. **Zero-word pages as failures, and 1–49 words as success?** (§2.2) *Recommend yes,* per
   `overview.md` ("low word count history is itself useful signal"). Zero words is the
   navigation-failure fingerprint.
3. **Sentiment queue order: newest-first?** (§4.4) Today it is oldest-first (`scraped_at ASC`).
   After a model change or a backlog, newest-first classifies current content first, which is
   what the live views show. *Recommend DESC.* With ASC, a big backlog delays today's verdicts
   by days.
4. **Time-series buckets: cycle date vs observation date?** (§3.3) *Recommend cycle date,* the
   UTC date of the cycle start. Cycles start at 13:00 UTC (3 am HST), so it equals the Hawaii
   calendar date of the run. Observation date would split one cycle across two days whenever it
   runs past midnight UTC.
5. **History already lost.** Day-by-day sightings of unchanged content between May 2 and the R2
   deploy cannot be reconstructed. The backfill gives one sighting per content row. For a
   continuous series across that gap, the v1 archive (`master_scrapes.jsonl`) covers earlier
   periods; for May–Dec, the chart will show sparse coverage. *Recommend:* annotate the chart's
   date range, or start the v2 series at the R2 deploy date.
6. **Backups: remove `rsync --delete`?** (§6.3, `feature-backups.md` concern 3.) *Recommend
   removing it,* so epee01 is an independent copy with its own prune.
7. **External alerting service.** `ALERT_WEBHOOK_URL` and `HEALTHCHECK_PING_URL` send counts
   (no content, no URLs) to a third party you choose. Options: ntfy.sh (no account; use a random
   topic name), self-hosted ntfy on epee01, healthchecks.io (free tier), or none. *Recommend*
   healthchecks.io for the dead-man's switch plus ntfy for messages, or self-host both if you
   want nothing leaving the tailnet. Your call. The code is a no-op without them.
8. **User agent platform (Mac UA on Linux).** (§2.3) *Recommend* keeping the Mac UA with the
   corrected version for now. Revisit only if 403 rates are high after R1.
9. **nginx stale-on-error for the status endpoint.** (§5.2) Serving stale status when nalu01 is
   down hides an outage from the public modal. That is good for visitors and bad as a monitor.
   Since §6.4 adds real alerting, *recommend* `use_stale updating` only (not `error`/`timeout`),
   so the red light stays honest.
10. **Manual cycle before the scheduled hour causes a second run.** (§6.1) *Recommend*
    accepting it. Alternatively, treat any cycle started within 2 h before the target as
    satisfying it.
11. **The `data.json` build pipeline is not in this repo.** The view columns are kept
    compatible, but `scraped_at` in `mv_latest_sentiment` now means "last classified sighting".
    Confirm the build script does not depend on it being the last attempt. *Recommend* bringing
    that script into this repo (`tools/build_site_data.py`) in a later change.
12. **Late scrape results are still discarded** (404 after reclaim). With `FETCH_TIMEOUT=60`
    and a 5-minute reclaim window, this should essentially never happen, so it stays as is.
    The `POST /result failed … result lost` log line would show it.
13. **Unverifiable from here:** the live state of nalu01 and epee01 (Phase 0.3), whether the
    May hand-migrations ran, and the frontend code. Everything above that depends on these is
    flagged in context.

---
14. **Python version: stay or move to 3.14?** *Decided: stay* (3.12 for coordinator, sentiment
    and tools; the Playwright image's 3.10 for the scraper). Moving now would force a dependency
    upgrade in the same change as the bug fixes:
    - `asyncpg 0.29` and `pydantic 2.7` (pydantic-core) predate 3.13/3.14 and have no wheels for them.
    - The scraper's Python comes from the Playwright base image, not from us.

    That means two kinds of change landing together, so any regression couldn't be attributed.
    Do the runtime bump later as its own small change, alongside the Playwright bump (§7.7).
15. **The coordinator bind address default changes to `127.0.0.1`** (§L.2). nalu01 must set
    `COORDINATOR_BIND=100.99.91.99`, or epee01's status proxy breaks. This is recorded in
    `deploy.md` and the Phase 8 notes.

## Todo

Legend: items tagged **`[ops]`** need nalu01, epee01, external accounts, or multi-day real data.
Skip them in the local run and mark them `[skipped: ops]`. Everything else is done and verified
on this Mac.

### Phase 0: Secrets and live state
- [x] Move `output.txt` out of the repo (now `~/wrangling/sentimentor-v2-output.txt`)
- [x] Extend `.gitignore` (`.DS_Store`, `.claude/settings.local.json`, `output.txt`, `failed_urls.txt`, `*.sql.gz`, `.pytest_cache/`, `docker-compose.override.yml`)
- [x] Discard the uncommitted README LLM prompt (content preserved in `bugfix-scrapes.md`)
- [x] `.claude/settings.local.json` already ignored (global git ignore)
- [ ] `[ops]` Rotate the OpenRouter and admin keys. Deferred: only if a key stops working, or during the deployment pass — [skipped: ops]
- [ ] `[ops]` (Optional) Enable GitHub secret scanning push protection — [skipped: ops]
- [ ] `[ops]` nalu01 live-state checks (§0.3): git state, `compose ps`, disk, healthz, public status, scheduler logs, `SUBPROCESS TIMEOUT` grep — [skipped: ops]
- [ ] `[ops]` nalu01 SQL snapshot; confirm the May hand-migration columns exist — [skipped: ops]
- [ ] `[ops]` nalu01 manual `pg_dump --clean --if-exists` backup, copied off the box — [skipped: ops]

### Phase L: Local stack (this Mac)
- [x] `export PATH="/Applications/OrbStack.app/Contents/MacOS/xbin:$PATH"`; confirm the engine is arm64 29.x
- [x] `git switch -c dec-fixes`; first commit: `.gitignore`, `.github/`, and the existing `.md` docs (explicit paths, no `git add .`)
- [x] `docker-compose.yml`: coordinator port → `${COORDINATOR_BIND:-127.0.0.1}:8000:8000`; document `COORDINATOR_BIND` in `.env.example`
- [x] Local `.env`: `CYCLE_URL_LIMIT=40` (local file, not committed)
- [x] Record the pyright baseline error count for each service before any code change (Q23)
  - Baseline (pyright basic, run from inside each service dir): scraper-worker 1, sentiment-worker 0, coordinator 3, tools 1.
- [x] Bring up postgres and the coordinator; `healthz` OK; `sync_urls.py` seeds about 1,200 URLs
- [x] Bring up both scrapers and the sentiment worker on the **old** code
- [x] Confirm the scraper image's Python: `docker compose run --rm --entrypoint python3 scraper-worker-1 --version` (expected 3.10.x; if different, use that version for the scraper test venv)
- [x] Baseline targeted cycle (§L.3); confirm Finding 1 reproduces locally (fast `GOTO OK` → `SUBPROCESS TIMEOUT`); confirm Finding 4 fake successes; save the snapshot and logs in the scratchpad
- [x] Wait for sentiment to classify the baseline successes; create the deliberate partial set (§L.3)
- [x] Commit Phase L (compose and `.env.example` only)

### Phase 1: Migration tooling
- [x] Create `db/migrations/` (with a `README` line: forward-only, idempotent, `NNN_name.sql`)
- [x] Write `tools/migrate.py` (`--status`, a transaction per file, `schema_migrations`)
- [x] Mount `./db:/app/db:ro` in the `tools` compose service; rebuild the tools image
- [x] Local: `--status` → apply → "Nothing to do"; a broken file rolls back (then remove the broken file)
- [x] Add the `migrate.py` step to `deploy.md` Step 5
- [x] Commit Phase 1

### Phase 2: Scraper (Findings 1, 4, UA)
- [x] Create `scraper-worker/proc.py` (`run_in_subprocess` with read-before-join and process-group kill; `classify_outcome`)
- [x] Rewrite `_fetch_worker` (`os.setpgrp`, text extraction in the child, logs kept on error) and `run_fetch_subprocess`
- [x] Change `fetch()`: `logs` parameter, `NavigationError`, `status=None` when unknown, `load_timed_out`, `browser.close()` in `finally`
- [x] Main loop: `classify_outcome`, real status code, `warning` in the payload, extended DONE line; keep all code 3.10-compatible
- [x] Derive the UA Chrome major version from `browser.version`
- [x] `coordinator/main.py`: `warning: str | None = None` on `ScrapeResult`
- [x] `FETCH_TIMEOUT=60` in `.env.example`, both compose scraper services, and the local `.env`
- [x] `.dockerignore` in `scraper-worker/`, `sentiment-worker/`, `coordinator/` and `tools/` (`.venv/`, `tests/`, `.pytest_cache/`, `__pycache__/`) (Q26)
- [x] `scraper-worker/tests/` (`__init__.py`, `helpers.py`, `test_proc.py`); run as `.venv/bin/python -m pytest tests -q` from `scraper-worker/` (Q27); passes in a uv 3.10 venv
- [x] Code default `FETCH_TIMEOUT` → 60 in `worker.py` (Q28)
- [x] Rebuild the scrapers; re-run the targeted cycle; L.4 row 2 passes
- [x] Add the superseded banner to `bugfix-scrapes.md`
- [x] Commit Phase 2
- [ ] `[ops]` R1 on nalu01: deploy, check `fetch_timeout=60`, `limit=50` cycle, full cycle vs `failed_urls.txt` — [skipped: ops]

### Phase 3: Observations (Findings 2, 2b)
- [x] `db/migrations/001_scrape_observations.sql` (table, indexes, partial error index, backfill)
- [x] Rewrite `complete_job` (`FOR UPDATE`, `GREATEST`, observation insert, dead branches removed); pass `warning` through
- [x] Rewrite the `get_status` `this_run` / `all_time` / `by_worker` queries on the attempts CTE
- [x] Local: `migrate.py` applies 001 (backfill count = success-row count); rebuild the coordinator; one targeted cycle; observations appear and the status counts look sane (Q16)
- [x] Commit Phase 3 (001 plus coordinator code; runnable on its own)
  - Deviation: `coordinator/main.py` and `db.py` hold Phase 3, 4 and 5 changes, so Phases 3–5 went in one commit (7030a93). Phase 3 was still checked on its own at the SQL level: 001 applied alone, 13 observations = 13 success rows.

### Phase 4: Sentiment (Finding 3, unclassified)
- [x] `db/migrations/002_sentiment_completeness.sql` (constraint added via a `pg_constraint`-guarded `DO` block, Q29)
- [x] `db/migrations/003_rebuild_materialized_views.sql` (`v_complete_classifications` and both materialized views); moved here from Phase 3 because it needs 002's `chunk_count` (Q16)
- [x] `db/migrations/004_sentiment_chunk_count_not_null.sql` (guarded; constraint via a guarded `DO` block, Q29)
- [x] Rewrite `export_jsonl.py` (observations, `v_complete_classifications`, exclusive end date, `--prompt-version`); moved here from Phase 3 because it needs 003 (Q16). Run it locally and inspect the output.
- [ ] `[ops]` Check the offline `data.json` build script against the new view semantics (Q11; the script is not in this repo) — [skipped: ops]
- [x] `tools/repair_sentiment.py` (`--dry-run`, backfill, delete incomplete); pass `LLM_CHUNK_CHARS` to the tools service
- [x] `llm.py`: error classes, `max_tokens` 512, 200-with-error-body, parse retry once, `_parse` raises, `_retry_after_seconds`
- [x] `worker.py`: all chunks, then a batch POST; `report_failure`; abandon the batch on system errors; align the default `LLM_MODEL`
- [x] Coordinator: batch and failure models and endpoints; remove `/sentiment-result`
- [x] `db.py`: `insert_sentiment_batch`, `record_sentiment_failure`, new `get_unclassified_scrapes` (cooldown, newest first)
- [x] Model-aware `unclassified` plus `sentiment_failing`; `SENTIMENT_MODEL` / `SENTIMENT_PROMPT_VERSION` / `MAX_SENTIMENT_ATTEMPTS` in compose
- [x] `sentiment-worker/tests/` (`__init__.py`, parse, error classification incl. malformed 200 bodies (Q17), chunk parity, worker loop); run with `python -m pytest` from `sentiment-worker/`; passes in a uv 3.12 venv
- [x] Local migration sequence: migrate (002–003 apply, 004 guard stops) → repair dry run finds the L.3 partial set → repair → migrate (004)
- [x] Rebuild the coordinator and sentiment worker; two more targeted cycles; §3.5 and §4.8 checks pass locally
- [x] Commit Phase 4
- [ ] `[ops]` R2 on nalu01 per the Phase 8 procedure (after the §0.4 backup) — [skipped: ops]

### Phase 5: Security and status (Findings 5, 6)
- [x] `main.py`: `_normalize_entry`, `reload_keys`, `require_role`; roles per the endpoint table; `claimed_by` check in `complete_job`
- [x] Update `tools/generate_key.py` (`name role`, JSON output)
- [x] Convert the **local** `coordinator/keys.json` to the `{name, role}` format (keep a `.bak`; rename `sentiment` → `sentiment-1`)
- [x] Status TTL cache, invalidated on start-cycle; `Cache-Control` on `/public/status`
- [x] Heartbeat: key identity, `Literal` action, URL validation, timezone-aware datetimes
- [x] `epee01/nginx.conf`: micro-cache (`use_stale updating` only, per Q9); optional local nginx check (L.4 row 5)
- [x] Local negative tests (403 / 403 / 422) and cache timing check
- [x] Mark the `external-api.md` "role-based key checks" todo done; commit Phase 5
- [ ] `[ops]` Convert nalu01 `keys.json` and `WORKER_LOCATIONS`; redeploy epee01 nginx; check `X-Cache-Status` — [skipped: ops]

### Phase 6: Scheduler and ops
- [x] `SCHEDULE_HOUR` default 13 in `scheduler.py` and the compose `scheduler` service
- [x] Scheduler catch-up loop (every 5 minutes against `cycle_started_at`); test-interval mode kept
- [x] `tools/refresh_views.py`; called at the start of each daily run; manual command in `deploy.md`
- [x] Scheduler: `notify()`, `daily_run()` with the previous-cycle summary and thresholds, `HEALTHCHECK_PING_URL` ping (no-ops when unset)
- [x] Alert env vars in compose and `.env.example`
- [x] Local: start the scheduler with `SCHEDULE_HOUR` = the current UTC hour → catch-up run and `NOTIFY:` summary in the logs; restart → no second run
- [x] `ops/backup/` script and units with the §6.3 amendments; local dump test with `REMOTE_HOST` unset
- [x] Commit Phase 6
- [ ] `[ops]` Choose alert services (Q7) and set them on nalu01 — [skipped: ops]
- [ ] `[ops]` Install the backup units on nalu01, configure epee01, run it once, test a restore, schedule the quarterly drill — [skipped: ops]

### Phase 7: Cleanup
- [x] Delete `db.fail_job`; `grep -rn utcnow` → none
- [x] Configurable reclaim window (`JOB_TIMEOUT_SECONDS`); document the `FETCH_TIMEOUT` invariant
- [x] `.env.example` comments and defaults; remove the `SCHEDULER_TEST_LIMIT` lines from the local `.env`
- [x] `sync_urls.py`: full `domains` upsert (city/state/security_contact; no agency, Q19), metadata-only `urls` upsert (never `active`), three-way counters; local re-run check
- [x] Replace `README.md` (description, architecture, local quickstart with the OrbStack PATH note, operations, doc links)
- [x] Banners: `bugfix-scrapes.md` (if not done in Phase 2), `research_9may.md`, `feature-automation.md`; update `deploy.md` (start-cycle, `urls_awaiting`, migrate, refresh_views, `COORDINATOR_BIND`)
- [x] Note in `FRIEND_SETUP.md` that external workers are blocked until Phase 5 plus `external-api.md`
- [x] Commit Phase 7
- [ ] `[ops]` §7.6 always-failing URL review after 5+ real cycles; `plan-current-urls.md` 5a–5d — [skipped: ops]
- [ ] `[ops]` (Optional) Prune error rows older than 90 days after a backup — [skipped: ops]
- [ ] Later (not in this run): `git mv` docs into `docs/`; §7.7 Playwright and stealth bump; Python runtime bump (Q14) — [skipped: out of scope for this run]

### Final local acceptance
- [x] `docker compose build` succeeds for every service on arm64
- [x] amd64 smoke build of the scraper image (`docker buildx build --platform linux/amd64 …`)
- [x] Clean-slate test: `docker compose down -v` (local only), bring everything up from scratch, `init.sql` → `migrate.py` → `sync_urls` → a targeted cycle → sentiment → `refresh_views`; every L.4 check passes on a fresh DB, not just the migrated one
- [x] All `pytest` suites pass
- [x] Final pyright pass on every service: no new errors against the Q23 baselines
  - Result: 0 errors in every service (baseline was 1 / 0 / 3 / 1); the five pre-existing errors were fixed along the way.
- [x] Summary written at the end of this doc: what changed, what was verified locally, and the `[ops]` items left for the deployment pass — [skipped: ops]

### Phase 8: Releases `[ops]`
- [ ] R0: §0.3 and §0.4 on nalu01 — [skipped: ops]
- [ ] R1: scraper hotfix deployed and verified over 1 full cycle — [skipped: ops]
- [ ] R2: schema, coordinator and sentiment deployed; repair run; verified — [skipped: ops]
- [ ] R3: roles, status cache, nginx deployed and verified — [skipped: ops]
- [ ] R4: scheduler, refresh, backups, alerting deployed; first daily summary received — [skipped: ops]
- [ ] Success criteria met over 3 consecutive cycles (Phase 8 list) — [skipped: ops]

## Dev questions

### Q16. Migration 003 depends on Phase 4's migration 002, but Phase 3 is committed first
- **Type:** concern
- **Where:** §3.3, §4.6, Todo Phase 3/4
- **Status:** answered
- `003_rebuild_materialized_views.sql` uses `sn.chunk_count` (in `v_complete_classifications`), which only exists after `002_sentiment_completeness.sql`. The Todo commits Phase 3 (001 + 003) before Phase 4 writes 002, so `migrate.py` on the Phase 3 commit fails. Which migrations belong to which commit, and is the Phase 3 commit allowed to be non-runnable?
- **Answer:** Split the commits so each one runs. **Phase 3 = migration 001 plus the coordinator changes** (`complete_job`, `get_status`). They only need `scrape_observations`. **Phase 4 = migrations 002, 003 and 004, plus the `export_jsonl.py` rewrite**, because 003's `v_complete_classifications` needs `chunk_count` (002) and the export needs 003. File numbering stays the same, and `migrate.py` applies 002→003→004 in order in the Phase 4 run. Updated §3.3, §3.4, the dependency diagram, and Todo Phases 3 and 4.

### Q17. `LLMClient.classify` lets JSON/shape errors escape as untyped exceptions
- **Type:** concern
- **Where:** §4.4 `llm.py` snippet; `sentiment-worker/worker.py` item loop
- **Status:** answered
- `resp.json()` and `body["choices"][0]["message"]["content"]` sit in the `else:` branch, outside the `try`. A non-JSON 200 (`requests.JSONDecodeError`), an empty `choices` list (`IndexError`), or a missing `message` (`KeyError`) propagate as generic exceptions. The new worker loop only catches `LLMContentError`/`LLMSystemError`, so one malformed provider reply crashes the worker process (Docker restarts it; it re-serves the same item; crash loop).
- **Answer:** Confirmed: `requests.exceptions.JSONDecodeError` subclasses `RequestException` (checked with requests 2.31.0), but in the snippet it is raised in the `else:` branch, outside the `try`. `IndexError` and `KeyError` likewise escape. Fix: a `_reply_text(resp)` helper catches `ValueError`/`KeyError`/`IndexError`/`TypeError` and returns `None`. A malformed envelope is treated as a transient provider error (retried, then `LLMSystemError`); the content itself is not to blame. The worker's second handler also becomes `except Exception`, so nothing unexpected can crash the loop or blame an item. Tests add malformed-200 cases. §4.4 updated.

### Q18. `insert_sentiment_batch` passes Python floats as `$7::numeric[]`
- **Type:** concern
- **Where:** §4.4 `db.py` `insert_sentiment_batch`
- **Status:** answered
- Today scalar floats go into a `NUMERIC` column. Whether asyncpg's array encoder accepts Python floats for `numeric[]` is unverified. A wrong guess surfaces only at runtime on the first batch.
- **Answer:** Avoid the uncertainty: send `$7::float8[]`. asyncpg encodes Python `float` natively for `float8`, and Postgres has an assignment cast float8→numeric, so the INSERT into the `NUMERIC` column converts implicitly. Today's scalar path (float → NUMERIC param) is unchanged elsewhere. §4.4 snippet and prose updated.

### Q19. CISA CSV has no "Agency" column
- **Type:** comment
- **Where:** §7.5 last paragraph; `tools/sync_urls.py:76–98`
- **Status:** answered
- The current header is `Domain name,Domain type,Organization name,Suborganization name,City,State,Security contact email` (fetched 2026-12-06). §7.5 says "CISA's CSV has an 'Agency' column; map it". There is none. What, if anything, should populate `domains.agency`?
- **Answer:** Fetched the live CSV (2026-12-06). There is no agency column, and `Organization name` is the agency, already stored in `organization`. Answer: leave `domains.agency` NULL and drop the 'map agency' instruction. Mapping `Suborganization name` somewhere would be new scope, not called for by any finding. §7.5 and Todo Phase 7 updated.

### Q20. The sentiment worker's built-in default model is not a valid OpenRouter id
- **Type:** concern
- **Where:** `sentiment-worker/worker.py:96`; §4.4 "align the worker's code default"; `.env.example:30`
- **Status:** answered
- The code default is `anthropic/claude-haiku-4-5`. OpenRouter's `/models` list has `anthropic/claude-haiku-4.5`, not `-4-5`. `.env.example` and the compose default use `google/gemma-4-31b-it:free`, while the live `.env` uses the paid `google/gemma-4-31b-it`. Which exact value becomes the single default everywhere?
- **Answer:** `google/gemma-4-31b-it` becomes the single default (worker code, compose, `.env.example`, coordinator `SENTIMENT_MODEL`). The evidence is that the live `.env` runs it, and it is listed on OpenRouter `/models` (checked 2026-12-06), as is `:free`. The current code default `anthropic/claude-haiku-4-5` is invalid (OpenRouter's id is `anthropic/claude-haiku-4.5`). Since a model change triggers full reclassification, the default must equal what production runs. §4.4 updated.

### Q21. Phase 4 snippets use `require_role`, which Phase 5 introduces
- **Type:** concern
- **Where:** §4.4 coordinator endpoints (`Depends(require_role("sentiment"))`); §5.1
- **Status:** answered
- Implementing in plan order, the Phase 4 coordinator code references an undefined function. What should Phase 4 use?
- **Answer:** Phase 4 uses the existing `require_api_key` dependency (`coordinator/main.py:82`). Phase 5's role work already rewrites every endpoint's dependency, so it switches these two as well. §4.4 snippets and prose updated.

### Q22. `claimed_by` ownership check: how does the DB layer know about the admin exception?
- **Type:** ambiguity
- **Where:** §5.1 ("check that the job belongs to the caller … admin excepted"); `coordinator/db.py:118` `complete_job`
- **Status:** answered
- `complete_job` gets only `worker_name`; roles live in `main.py`. The snippet in §3.1 selects only `url_id`. Where does the check live, and what HTTP status does a mismatch return?
- **Answer:** `require_role` returns a typed `Caller(name, role)` dataclass instead of a bare name, and `require_api_key` is deleted in Phase 5. `complete_job(…, owner: str | None)`: `main.py` passes `None` for admin and `caller.name` otherwise. The DB selects `claimed_by` with `FOR UPDATE` and raises a new `JobOwnershipError` when they differ, and `post_result` maps that to 403 (`ValueError` → 404 stays). The check lives in the same transaction as the job lock, so it can't race. §5.1 updated.

### Q23. No typecheck command exists; `implement-plan` requires continuous typechecking
- **Type:** question
- **Where:** repo-wide (no `pyproject.toml`, `mypy.ini` or `pyrightconfig.json`)
- **Status:** answered
- What counts as the typecheck for this Python project, and should any config be committed?
- **Answer:** No type checker is configured (no pyproject, mypy or pyright config). Per the implement-plan rule ('otherwise … mypy/pyright'), use pyright in basic mode via `uvx` against each service's venv. Record per-service baseline error counts before the first change, then require no new errors in touched files after each phase. Nothing is committed and there is no `# type: ignore`. The scraper venv installs the `playwright==1.44.0` package (no browsers) so imports resolve. §2.1 tests block updated.

### Q24. The baseline partial-set step can find nothing to break
- **Type:** concern
- **Where:** §L.3 "Make a deliberate partial sentiment set"
- **Status:** answered
- The SQL needs a scrape with at least 2 chunks (text over 4,000 chars). On old code the large sites fail (Finding 1), so baseline successes are small pages and may all be single-chunk. Then the subquery returns NULL, nothing is deleted, and the repair test in L.4 row 3+4 proves nothing.
- **Answer:** Real risk: on old code the >64 KB pages fail, so successes skew small. A homepage's *text* still often exceeds 4,000 chars even when its HTML is under 64 KB, but that isn't guaranteed. Added a fallback: if the delete removes 0 rows, move one row's `chunk_index` to 7, which makes its set ≠ `range(expected)`. The repair script flags either case. The dry run must report exactly the recorded broken set. §L.3 updated.

### Q25. Baseline `FETCH_TIMEOUT` is ambiguous
- **Type:** ambiguity
- **Where:** §L.3 ("lower `FETCH_TIMEOUT` locally to speed this up")
- **Status:** answered
- The local `.env` has `FETCH_TIMEOUT=120`. Nine big sites × 3 attempts × 120 s across 2 workers is about 27 minutes of pure waiting. "Lower it" doesn't say to what, or whether it must be restored.
- **Answer:** Set `FETCH_TIMEOUT=60` in the local `.env` before the baseline. That is nalu01's May value, still reproduces the hang (the hang lasts until any timeout), and is the permanent value from Phase 2 on, so nothing needs restoring. That's about 15 minutes of wait. §L.3 updated.

### Q26. Test venvs inside service dirs would be copied into images
- **Type:** concern
- **Where:** §2.1 tests (`uv venv … .venv` in `scraper-worker/`); all Dockerfiles `COPY . .`; no `.dockerignore` exists
- **Status:** answered
- A `.venv` in `scraper-worker/` (arm64 binaries, hundreds of MB), plus `tests/` and `.pytest_cache/`, would enter the build context and the image through `COPY . .`.
- **Answer:** Confirmed: no `.dockerignore` exists anywhere, and every Dockerfile does `COPY . .` from its service dir. Add a `.dockerignore` per service (`.venv/`, `tests/`, `.pytest_cache/`, `__pycache__/`). Root `.gitignore` already has `.venv/` and (as of today) `.pytest_cache/`. Todo Phase 2 updated (covers all four service dirs).

### Q27. pytest import paths for spawned children are unspecified
- **Type:** ambiguity
- **Where:** §2.1 `test_proc.py` (`from tests.helpers import …`)
- **Status:** answered
- Spawned children must be able to import `tests.helpers` and `proc` by module name. With no `tests/__init__.py` or pytest config, this depends on how pytest is invoked.
- **Answer:** Add `tests/__init__.py`, and run pytest as `python -m pytest tests` from the service directory. `python -m` puts the cwd on `sys.path`, and spawn children receive the parent's `sys.path` in their preparation data, so `tests.helpers` and `proc` resolve in the child. No pytest config file is needed. §2.1 and the Todos updated.

### Q28. The scraper's code default `FETCH_TIMEOUT` stays 120
- **Type:** comment
- **Where:** `scraper-worker/worker.py:260`; §2.1 "`FETCH_TIMEOUT`"
- **Status:** answered
- The plan changes `.env.example` and compose to 60, but the code fallback `int(os.environ.get("FETCH_TIMEOUT", 120))` is untouched. Friend workers using `docker-compose.worker.yml` (which doesn't pass `FETCH_TIMEOUT`) would still get 120.
- **Answer:** Change the code default at `scraper-worker/worker.py:260` to 60 as well. `docker-compose.worker.yml` doesn't pass `FETCH_TIMEOUT`, so external workers rely on the code default. §2.1 and Todo Phase 2 updated.

### Q29. Migrations are called "idempotent" but `ADD CONSTRAINT` isn't
- **Type:** comment
- **Where:** §1.2 ("Write them defensively"); 002 and 004 `ALTER TABLE … ADD CONSTRAINT`
- **Status:** answered
- Postgres has no `ADD CONSTRAINT IF NOT EXISTS`. `migrate.py` version tracking prevents re-runs, but the doc's claim and the SQL disagree.
- **Answer:** Wrap both `ADD CONSTRAINT`s (002 and 004) in `DO` blocks that check `pg_constraint` first, matching the doc's 'defensive' rule. `migrate.py` version tracking is the primary guard; this makes a manual re-run on a half-migrated DB safe too. §1.2, §4.3 updated.

### Q30. Local acceptance row and the ordering note still describe 001–003 applying together
- **Type:** comment
- **Where:** §L.4 table row "3 + 4"; §4.6 ordering note
- **Status:** answered
- After Q16 split the migrations across Phases 3 and 4, these two places still said one run applies 001–003.
- **Answer:** Split the L.4 row into separate Phase 3 (001, observations) and Phase 4 (002–003, 004 guard, repair) rows. The §4.6 note now distinguishes nalu01 (R2 deploys both phases together, so 001–003 apply in one run) from local (001 already applied in Phase 3). No change to any code or SQL.

## Summary of the local run (2026-12-06)

Branch `dec-fixes`, commits a8041dc → 1cfa5ab, not pushed. Everything below was done and verified on this Mac
(OrbStack, arm64). Nothing was deployed to nalu01 or epee01.

### What changed
| Phase | Change | Commit |
|---|---|---|
| L, 1 | `COORDINATOR_BIND`, `.dockerignore`s, `db/migrations/` + `tools/migrate.py`, tools service mounts `./db` | a8041dc |
| 2 | `scraper-worker/proc.py` (read-before-join, process-group kill, `classify_outcome`); text extraction in the child; real status codes; `NavigationError`; UA from `browser.version`; `FETCH_TIMEOUT` 60 | 37f2d88 |
| 3 | Migration 001 `scrape_observations` + backfill; `complete_job` rewrite (`FOR UPDATE`, `GREATEST`, observation insert, ownership check); status counts on all attempts | 7030a93 |
| 4 | Migrations 002–004; `v_complete_classifications`; both views rebuilt; batch-only sentiment writes; `sentiment_failures` + cooldown; typed LLM errors; `repair_sentiment.py`; `export_jsonl.py` exports sightings | 7030a93 |
| 5 | `{name, role}` keys with legacy fallback; `require_role`; cached status with `Cache-Control`; heartbeat identity from the key; nginx micro-cache; `generate_key.py <name> <role>` | 7030a93 |
| 6 | Catch-up scheduler, `refresh_views.py`, webhook summary + healthcheck ping, `ops/backup/` | b31a259 |
| 7 | `sync_urls.py` metadata refresh (never `active`), `JOB_TIMEOUT_SECONDS`, `.env.example`, README, `deploy.md`, banners | c40a4ea, 1cfa5ab |

Deviation: `coordinator/main.py` and `db.py` carry Phases 3–5, so those three phases are one commit. The
`--no-deps` note in L.4 came from a real mistake during the run (a scraper rebuild replaced the coordinator).

### What was verified
- **Baseline on the old code (38 URLs):** 12 URLs hit `fetch timed out after 60s` (F1). 4 fake successes were
  stored with a hash: `ed.gov` 403, `unicor.gov` 403, `phe.gov` 0 words, `usbm.gov` 0 words (F4).
- **Same 38 URLs on the new code:** 30/38 good, 0 subprocess timeouts. Big pages finish in 5–14 s:
  `whitehouse.gov` 300 KB, `nasa.gov` 352 KB, `noaa.gov` 335 KB. The 8 failures are genuine:
  - DNS failures: `usbm`, `fdicconnect`, `ncrc`
  - Bad certificates: `phe`, `ioss`
  - HTTP 403: `ed`, `unicor`
  - No TCP connect: `tcis`
- **Migrations on the baseline DB:**
  - 001 alone: 13 observations = 13 success rows.
  - 002–003 apply; 002 removed the `unknown` set; 004 stops at its guard.
  - The repair dry run found exactly the deliberate partial set (scrape 20). After the repair, 004 applies.
  - Both broken sets were later reclassified as complete sets.
- **§3.5 / §4.8:**
  - Unchanged URLs: 3 sightings, 1 content row.
  - 0 partial sets, 0 invalid labels.
  - A URL whose latest attempt failed stays in `mv_latest_sentiment` (2b).
  - Classified counts stay stable across cycles.
- **Phase 5:**
  - scraper → `/admin/*` 403; scraper → `/sentiment-work` 403; sentiment → `/work` 403.
  - `javascript:` heartbeat 422; bad action 422; no key 401.
  - Another worker's job via `/result` → 403, and nothing is written.
  - A spoofed `worker_id` is ignored.
  - Cached `/public/status` responds in ~1 ms.
  - nginx `X-Cache-Status` goes MISS → HIT → EXPIRED.
- **Phase 6:**
  - A missed 00:00 run caught up: refresh → sync → 40-URL cycle.
  - The webhook got `⚠ … 29/38 ok, 9 failed (24%)` and the healthcheck was pinged.
  - A restart did not trigger a second run.
  - Backup script: a good dump passes `gzip -t` and the size check; a too-small dump and a missing container
    both fail and leave no file.
- **Phase 7:** a sync reported 1 updated / 1172 unchanged; a manually deactivated URL stayed inactive.
- **Clean slate (`down -v`):**
  - Every image builds on arm64; the scraper image also builds for amd64.
  - `init.sql` → 001–004 in one run → sync → 29/38 good.
  - observations = success rows (29), 0 partial sets, both views populated, 0 fake successes.
  - `ssa.gov` timed out three times in this run while it was taking 15 s per TCP connect. Fetched afterwards
    through the same code, it finished in 6.7 s.
- **Tests:** scraper 4 passed (Python 3.10), sentiment 24 passed (Python 3.12).
- **pyright:** 0 errors in every service. The baseline was 1 / 0 / 3 / 1.

### Follow-ups found during the run (not done)
- When a fetch hits `SUBPROCESS TIMEOUT`, the child's logs are lost, so you can't see which step it was stuck in.
  Streaming child log lines through the queue as they happen would fix this.
- On a fresh database the scheduler runs a cycle as soon as it starts, because there is no `cycle_state` yet.
  nalu01 already has a cycle, so this only matters for new installs. Worth noting in `deploy.md`.

### Left for the deployment pass (`[ops]`)
- Phase 0 and the R0 checks and backup.
- R1–R4 on nalu01. Use `--no-deps` on every partial rebuild.
- Convert nalu01's `keys.json` to `{name, role}`, renaming `sentiment` → `sentiment-1`, and update `WORKER_LOCATIONS`.
- Set `COORDINATOR_BIND=100.99.91.99` on nalu01.
- Run `repair_sentiment.py` on production data before migration 004.
- Redeploy nginx on epee01.
- Install the backup units, then run a restore drill.
- Choose `ALERT_WEBHOOK_URL` and `HEALTHCHECK_PING_URL`.
- The §7.6 URL review after 5+ cycles.
- Key rotation, only if a key stops working.
