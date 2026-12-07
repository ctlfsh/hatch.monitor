# Sentimentor v2: Re-Familiarization Research (Dec 2026)

Written 2026-12-06 after a ~7 month gap. The last commit is `bb6d47c fixing timeouts` (2026-05-13).
This doc covers what the system is, how every piece works today (from the code, not the
plans), where the plans and the code disagree, and what is broken or risky.

> **Read this first: the scraper timeout bug from May was misdiagnosed.** The real cause is a
> multiprocessing queue hang in `run_fetch_subprocess`. The `networkidle → load` change
> does not fix it. Any page whose HTML is larger than about 64 KB is killed and reported as
> `fetch timed out`. See [Finding #1](#1-critical-every-page-with-html--64-kb-is-reported-as-a-timeout).

---

## 1. What the system is

**hatch.monitor / Sentimentor v2** monitors the homepages of US federal executive-branch
`.gov` sites for partisan or accusatory language, such as possible Hatch Act violations (for
example, "Party X shut down the government"). It works in three steps:

1. **Seed** about 1,200 URLs from CISA's `dotgov-data` registry (`current-federal.csv`,
   filtered to `Federal - Executive`).
2. **Scrape** each homepage once a day with headless Chromium (Playwright plus stealth) and
   store the extracted text.
3. **Classify** the text in chunks of 4,000 chars with an LLM through OpenRouter. Each chunk
   gets the label `partisan` or `neutral`. A page counts as partisan if any chunk is.

The results feed a public static site (`hatch.watch`, served from epee01). The site shows
historical data from v1 (`data.json`) and a live status modal that polls `/api/status`.

v2 replaces a v1 that ran as ad-hoc scripts on a Mac and epee01. v1 lives at
`~/wrangling/sentimentor`, and its corpus is `archive/master_scrapes.jsonl`.

## 2. Topology

```
                Cloudflare (hatch.watch)
                         │
          epee01: nginx:alpine on 127.0.0.1:8080
          ├─ /            → static site (sentimentor-web/site: index.html, data.json)
          └─ /api/status  → proxy → http://100.99.91.99:8000/public/status   (Tailscale)
                         │
nalu01 (4c/32GB Linux, Tailscale IP 100.99.91.99) — docker-compose.yml
 ├─ postgres:16        127.0.0.1:5432   (init.sql only runs on a fresh volume)
 ├─ coordinator        100.99.91.99:8000  FastAPI + asyncpg; the job queue lives in Postgres
 ├─ scraper-worker-1   ┐ Playwright 1.44 image; poll /work → scrape → POST /result
 ├─ scraper-worker-2   ┘
 ├─ sentiment-worker   poll /sentiment-work → chunk → LLM → POST /sentiment-result
 ├─ scheduler          (tools image) daily: sync_urls.py, then POST /admin/start-cycle
 └─ [profile tools]    tools container + pgweb on 127.0.0.1:8081
```

- **GHCR images.** `.github/workflows/` builds `ghcr.io/ctlfsh/sentimentor-{scraper,sentiment}-worker:latest`
  on every push to `main` that touches the worker folders. External or friend workers use
  `docker-compose.worker.yml` / `FRIEND_SETUP.md`. **The public tunnel was never set up**:
  every item in `external-api.md` is unchecked, and `FRIEND_SETUP.md` still says
  `scraper.yourdomain.com`.
- `epee01/` in this repo holds the nginx compose file and config. **The frontend `index.html`
  is not in this repo.** It lives at `/home/wikiwiki/wrangling/sentimentor-web/site/` on epee01.
- **Remote:** `github.com/ctlfsh/hatch.monitor`.

## 3. Data model (`db/init.sql`)

| Table | Purpose / key details |
|---|---|
| `domains` | CISA registry mirror. `first_seen_at` / `last_seen_at` are used to spot deregistrations. `agency` is never populated. |
| `urls` | One row per homepage (`https://<domain>`). Per-cycle state lives here: **`needs_scraping`** and **`scrape_attempts`**. `scrape_interval_hours` is dead weight (cycles replaced it). |
| `jobs` | **In-flight tracker only.** A row is inserted on claim (`in_progress`) and **deleted** on result or reclaim. It is not an audit log. |
| `scrape_results` | One row per distinct content. A partial unique index on `(url_id, text_hash) WHERE text_hash IS NOT NULL` dedups successes. Every error row is kept (`text_hash` NULL). Columns `scraped_by` and `cycle_started_at` drive the status stats. |
| `sentiment_runs` | One row per `(scrape_result_id, model, prompt_version, chunk_index)`, unique. `label_override` exists but nothing sets it. |
| `domain_throttle` | Holds `last_dispatched_at` per domain, so a domain is dispatched at most once per 60 s. |
| `cycle_state` | A single row (`id=1`) holding `cycle_started_at` and `cycle_started_by`. |
| `mv_latest_sentiment`, `mv_partisan_over_time` | Materialized views for the dashboard. **Nothing in the pipeline refreshes them.** You refresh them by hand or in the offline `data.json` build. |

Migration note: `init.sql` only runs on a fresh volume. Schema changes since then
(`needs_scraping`, `scrape_attempts`, `scraped_by`, `cycle_started_at`, `cycle_state`) were
applied to the live DB by hand-run `ALTER` statements recorded in `bugfix-pending.md` and
`bugfix-status.md`. **There is no migrations directory.** Whether those ALTERs were run on
nalu01 is not recorded (the deploy checkboxes are unticked, but the code depends on them).

## 4. How a cycle works (current code)

### 4.1 Scheduler (`tools/scheduler.py`)
- The scheduler sleeps until `SCHEDULE_HOUR:00 UTC` (`.env`: `13`, which is 3 am HST). With
  `SCHEDULE_INTERVAL_HOURS` set, it runs every N hours instead (test mode).
- Each run calls `tools/sync_urls.py` as a subprocess and then `POST /admin/start-cycle?started_by=scheduler`
  using `ADMIN_KEY`, passing `limit=CYCLE_URL_LIMIT` if that is set.
- It uses plain `time.sleep`, so **a missed run is never caught up**. The May power outage
  skipped a cycle this way. A container restart after 13:00 waits until the next day.

### 4.2 `start_cycle` (`coordinator/db.py:30`)
One transaction does the following:
- Sets `needs_scraping=true, scrape_attempts=0` on all active URLs, or on a random `limit` of them.
- Upserts `cycle_state` to `now()`.
- The coordinator caches `cycle_started_at` in `app.state` and reloads it from the table at startup.

### 4.3 Claiming work: `GET /work` (`db.claim_job`)
- Picks one random URL that meets all of these conditions: active, `needs_scraping`,
  `scrape_attempts < MAX_SCRAPE_ATTEMPTS (3)`, no in-progress job, and its domain not
  dispatched in the last 60 s. It locks the row with `FOR UPDATE OF u SKIP LOCKED`.
- Inserts a `jobs` row and upserts `domain_throttle`, then returns `{job_id, url}`.
- Returns 204 when nothing is eligible. The worker then backs off 5→60 s.

### 4.4 Scraping (`scraper-worker/worker.py`)
- Each URL runs in a **fresh spawned subprocess** (`multiprocessing`, `spawn`). The
  subprocess launches Chromium with stealth, a Mac Chrome 131 user agent, and the
  America/New_York timezone.
- It calls `page.goto(wait_until="load", 30 s)`. On a timeout it keeps the page as it is. On
  any other exception it retries with `domcontentloaded`. After that it waits 3 s with jitter,
  scrolls to 1/4 of the page, and calls `page.content()`.
- The parent process hard-kills the child after `FETCH_TIMEOUT` (compose/.env: 120 s; the May
  notes say nalu01 used 60 s).
- Text extraction uses BeautifulSoup: it drops script, style and noscript, extracts text, and
  removes blank lines. The text is capped at `MAX_TEXT_CHARS` (500k).
  `text_hash = sha256[:16]` for any result without a `fetch_error`.
- `POST /result` is sent once. If it fails, the result is lost and the reclaimer frees the
  job after 5 minutes.
- Heartbeats (`scraping` / `waiting`) are posted on a best-effort basis.

### 4.5 Recording results: `POST /result` (`db.complete_job`)
- **No hash (error):** insert an error row and increment `scrape_attempts`. The URL stays
  eligible until the attempt limit is reached.
- **Hash (success):** insert, or on conflict `DO UPDATE scraped_at, scraped_by, cycle_started_at`,
  then set `needs_scraping=false`.
- Delete the `jobs` row.
- If the job row is already gone because it was reclaimed, the endpoint returns **404** and
  the result is discarded.

### 4.6 Reclaim loop (coordinator background task, every 60 s)
Deletes `in_progress` jobs older than 5 minutes and increments `scrape_attempts` on their URLs.

### 4.7 Sentiment (`sentiment-worker/`)
- `GET /sentiment-work` returns up to 20 rows with `status_code=200`, `word_count>=50`, and
  **no** `sentiment_runs` row for this `(model, prompt_version)`, oldest `scraped_at` first.
- For each row, the worker calls `chunk_text(text, 4000)` and makes one LLM call per chunk
  (temperature 0, 256 max tokens, OpenAI-compatible `/chat/completions`), then sends one
  `POST /sentiment-result` per chunk.
- The prompt is `PROMPT_TEMPLATE` in `llm.py` (version `v1`). The parser keeps only the label;
  score is forced to 1 for partisan and 0 for neutral. A parse failure is stored as
  `label='unknown'`. HTTP errors raise, so nothing is written (commit `eacd7b3`).
- **Model:** `.env` uses `google/gemma-4-31b-it` (paid; earlier `:free`). The code's default
  is `anthropic/claude-haiku-4-5`. Changing either `LLM_MODEL` or `PROMPT_VERSION`
  reclassifies the whole corpus, because the "unclassified" check is per (model, prompt).

### 4.8 Status
- `GET /status` (any key) and **`GET /public/status` (no auth)** both run `db.get_status`:
  - in-flight jobs, URL counts, `urls_awaiting` (excludes URLs that used up their attempts)
  - this run's good/failed counts, resolved per URL and keyed by `cycle_started_at`
  - all-time good/failed counts, resolved per (cycle, URL)
  - sentiment totals, unclassified count, per-worker distinct URLs, and the last scrape time
- The public endpoint also merges the in-memory heartbeat state (stale after 180 s) and the
  `WORKER_LOCATIONS` coordinates for the Leaflet map.
- The frontend polls this every 15 s.

### 4.9 Tools
| Tool | Purpose |
|---|---|
| `sync_urls.py` | Upserts domains and inserts new URLs. It never deactivates anything and never updates `urls.organization`. Has a `--dry-run` flag. |
| `gap_report.py` | Compares CISA against the `urls` table and lists never-scraped and deregistered domains. |
| `export_jsonl.py` | Exports JSONL in the v1 shape (`sentiment_llm` nested), filtered by `--model` and a date range. |
| `generate_key.py` | Generates a 64-hex token. Add it to `coordinator/keys.json` as `{key: name}`, then reload with `POST /admin/reload-keys` or SIGHUP. |

Auth: `keys.json` maps a **plaintext** key to a name. The name becomes `worker_name` and
`scraped_by`. Current names are `admin`, `scraper-1`, `scraper-2` and `sentiment`.
**Every valid key can call every endpoint, including the admin ones.**

## 5. Project history (from commits and docs)

| Date (2026) | What happened | Doc |
|---|---|---|
| Apr 14 | URL registry plan, CISA gap analysis | `plan-current-urls.md` |
| May 2 | Phases 0 and 1: coordinator, DB, scraper and sentiment workers, chunked classification | `overview.md`, `phase0.md`, `phase1.md` |
| May 3 | CISA renamed columns (fixed). LLM HTTP errors stopped writing `unknown`. Backup and external-API plans written (**not implemented**). | `feature-backups.md`, `external-api.md` |
| May 7 | Daily scheduler | `feature-automation.md`, `research_7may.md` |
| May 8–9 | Public status endpoint, nginx proxy on epee01, heartbeats and worker map. Hung-Chrome fixes (subprocess plus hard kill). | `feature-status.md`, `feature-morestatus.md`, `research_9may.md` |
| May 10 | **Redesign:** pending jobs were never dispatched after a reset. The fix moved per-cycle state onto `urls` (`needs_scraping`/`scrape_attempts`), made `jobs` in-flight only, and added the `start-cycle` endpoint. | `bugfix-pending.md` |
| May 11 | Status accuracy work: `cycle_state` table, `cycle_started_at` stamping, good/failed resolution | `bugfix-status.md` |
| May 12–13 | First full cycle: **513 of about 1,200 URLs failed**, 437 of them fine in v1. Diagnosed as networkidle plus a double-goto; switched to `load` and added subprocess logging. A power outage skipped the 3 am run, and a manual cycle was started. **Results were never recorded.** | `bugfix-scrapes.md`, `failed_urls.txt`, README |
| May 17 | The README was overwritten with an LLM help prompt about the scraper discrepancy (uncommitted) | `README.md` |

Most docs end with "Deploy" todo sections left unchecked even though the code was committed.
Commits and the README imply most of it was deployed, but **the live state of nalu01 and
epee01 is unknown** and needs checking (see §8).

---

## 6. Findings: bugs and risks, ranked

### 1. CRITICAL: every page with HTML over ~64 KB is reported as a timeout

`scraper-worker/worker.py:156` `run_fetch_subprocess` does this:

```python
p.start()
p.join(timeout=fetch_timeout)   # waits for the child to EXIT
if p.is_alive(): p.kill() ...   # → "fetch timed out after Ns"
if not q.empty(): result = q.get()
```

A `multiprocessing.Queue` child **cannot exit until its queued data is flushed into the
pipe** (documented under "Joining processes that use queues" in the Python docs). The pipe
buffer is about 64 KB, and the parent does not read until after `join` returns. So whenever
the pickled `{"html": ...}` is larger than about 64 KB, the child finishes the scrape in a
few seconds and then blocks. The join runs for the full `FETCH_TIMEOUT`, the child is killed,
and the scrape is recorded as an error.

**Reproduced locally** (throwaway script mirroring the same start → join → read order, 5 s timeout):

```
html_chars=  10000  ok
html_chars=  60000  ok
html_chars=  66000  HUNG -> killed (reported as timeout)
html_chars= 125000  HUNG -> killed
html_chars= 350000  HUNG -> killed
```

The May evidence fits this cause:
- All 437 failures were `fetch timed out after 60s`, which is exactly `FETCH_TIMEOUT`.
- They were the big, content-heavy sites (nih, cdc, irs, nasa, whitehouse, state, treasury…).
- The five test pages had 66K–350K chars of HTML, all above the threshold.
- The Mac tests that "had no timeouts" ran the v1 script or printed per-call `chars=`
  results. Neither path goes through `run_fetch_subprocess`. The "nalu01-specific Chromium"
  theory is a red herring. Nothing is wrong with nalu01.
- With `FETCH_TIMEOUT=120`, the cycle was very slow (every large page burned 120 s) but some
  results may still have arrived. That explains the old symptom that "120 s made it slow".

The `networkidle → load` change is harmless and probably still worthwhile, but **it does not
fix this**. If the May 13 manual cycle ran with the deployed code, the large sites will have
failed again. The new `SUBPROCESS TIMEOUT` log lines after a fast `GOTO OK` line would show
it.

**Fix** (verified locally with payloads up to 2 MB): read from the queue before
joining.

```python
try:
    result = q.get(timeout=fetch_timeout)
except queue.Empty:
    result = None
p.join(timeout=5)
if p.is_alive():
    p.kill(); p.join()
if result is None: -> timeout error
```

(Alternatives: return only the extracted text, not the HTML; or use a `Pipe` with `poll()`.)
After the fix, `FETCH_TIMEOUT` can return to about 60 s, because real fetches take 5–15 s.

### 2. HIGH: dedup rewrites history, which breaks the time series and all-time stats

`complete_job` handles unchanged content with `ON CONFLICT … DO UPDATE SET scraped_at, cycle_started_at`,
so a page that does not change keeps **one** `scrape_results` row whose date moves forward
every day. Consequences:

- `mv_partisan_over_time` groups by `DATE(sr.scraped_at)`, so an unchanged page **only
  appears on its latest day**. Earlier days drop it from both `total_classified` and
  `partisan_count`. A partisan page that stays up for 30 days shows up as one day. That is the
  core metric of the project.
- `get_status.all_time` groups by `(cycle_started_at, url_id)`, and re-stamping moves past
  cycles' successes into the current cycle, so the all-time totals undercount.
- `export_jsonl --from/--to` misses unchanged pages in older windows for the same reason.

The dedup exists to avoid storing and reclassifying identical text, which is a good reason.
The fix is to record *observations* separately from *content*. For example, add a small
`scrape_observations(url_id, scrape_result_id, observed_at, cycle_started_at)` table, or a
`first_seen_at`/`last_seen_at` pair plus a per-cycle observation row. Then build the time
series from observations joined to classifications.

### 3. HIGH: partial chunk classification is never finished

`sentiment-worker/worker.py:155`: if any chunk fails at the LLM, the loop `break`s and logs
"will retry next poll". If any chunk's POST fails, it logs and skips. But
`get_unclassified_scrapes` treats a scrape as done once **any** `sentiment_runs` row exists
for that (model, prompt). So chunks 0..k-1 are stored, the rest are never classified, and the
views treat the page as fully classified. A partisan sentence in a later chunk is missed
silently.

Fix options:
- Store the expected `chunk_count` and treat the scrape as unclassified until all chunks exist.
- Classify every chunk first and POST them together, all or nothing.

Related problems:
- A scrape that always fails on chunk 0 is re-served forever at the head of the
  oldest-first queue. Twenty of those would stall the worker completely (head-of-line
  blocking).
- **Parse failures are stored as `label='unknown'`**, and both views map anything not
  partisan to `neutral`. The README notes show these were being deleted by hand.

### 4. MEDIUM: failed navigations are recorded as successful 200s

In `fetch()`, if `load` raises a non-timeout error (DNS, refused connection, TLS) **and**
the `domcontentloaded` fallback also fails, no exception escapes. `response` stays `None`, so
`status = 200`, and `page.content()` returns an empty or error page. `fetch_error` is `None`,
so the worker computes the hash of `""` and the coordinator stores a **success** with
`needs_scraping=false`. HTTP 403/404/5xx responses are also stored as successes because they
have a hash. The per-cycle good/failed numbers in the status UI therefore overstate success,
and dead sites show as "good". Sentiment skips them because `word_count<50`, so they do not
pollute classification.

Fix:
- Return an error when both navigations fail.
- Decide on purpose whether non-2xx or near-empty pages count as failures.

The same applies to a `load` timeout: partial content is stored as a 200
(`bugfix-scrapes.md` Q4, still open).

### 5. MEDIUM: the public status endpoint is expensive and unauthenticated

`/public/status` runs about 9 queries on every call. Two of them (`all_time` and `by_worker`)
aggregate **all of `scrape_results`**. Every visitor polls every 15 s, and nothing is cached,
so DB load grows with traffic and with table size, and Cloudflare will not cache it by
default. Fix: an in-process cache with a TTL of about 10–15 s, or compute the stats in the
reclaim loop.

The same endpoint also echoes heartbeat data that **any key holder can forge**: any
`worker_id` and any `url` text appear on the public page. `_worker_state` grows without limit
as new IDs are posted. Today only your own keys exist, but this matters if external workers
are ever added.

### 6. MEDIUM: no roles on API keys

Any scraper key can call `/admin/start-cycle` (and reset a running cycle) and
`/admin/reload-keys`. This is listed as an open item in `external-api.md` and
`feature-automation.md`. It must be fixed before any friend or external worker gets a key.

### 7. MEDIUM: plaintext secrets in untracked files

**What is exposed:**
- `output.txt` contains a live **OpenRouter API key** (`sk-or-v1-…`) and the **admin
  coordinator key**.
- `.claude/settings.local.json` also contains the admin key.

Git history is clean, because both files are untracked. But `git status` shows them
untracked rather than ignored, so a `git add .` would publish them to
`github.com/ctlfsh/hatch.monitor`.

**What to do:**
- Rotate the OpenRouter key, since it has been in a scratch file for months.
- Delete or scrub `output.txt`.
- Add `.claude/settings.local.json`, `.DS_Store`, `output.txt` and `failed_urls.txt` to `.gitignore`.

(The claim in `research_9may.md` that "keys are SHA-256 hashes" is wrong. `keys.json` stores
the raw tokens.)

### 8. LOW: config drift and stale text
- `SCHEDULE_HOUR` defaults to `13` for the coordinator in compose but `3` for the scheduler
  in both compose and `scheduler.py`. This is fine while `.env` sets it, but the two drift
  apart silently if it is ever unset. (`research_9may.md` says both default to 13, which is
  incorrect.)
- `.env.example` says `GOTO_TIMEOUT` "tries networkidle", which is stale.
  `SCHEDULER_TEST_LIMIT` in `.env` is unused, replaced by `CYCLE_URL_LIMIT`.
- `db.fail_job` is dead code. If it were ever called, it would leave a `failed` jobs row that
  nothing cleans up. The fallback `fetchval` after the upsert in `complete_job` is
  unreachable, because `DO UPDATE … RETURNING` always returns a row. The `status !=
  'in_progress'` warning cannot fire, because jobs only ever hold `in_progress`.
- `get_status.unclassified` ignores model and prompt, so after a model switch it reads 0
  while the worker has a full backlog.
- `datetime.utcnow()` is deprecated in Python 3.12.
- The user agent claims Chrome 131 while the image ships Chromium about 125 (Playwright
  1.44). That mismatch is mildly detectable. Playwright 1.44 and `playwright-stealth` 1.0.6 are
  now quite old.
- The domain throttle is soft. Two concurrent claims for the same domain can both pass the
  check before either commits. Harmless at two workers.
- `sync_urls` never refreshes `urls.organization`/`domain_type`, or `domains.city`/`state`/`security_contact`,
  after the first insert.
- The 56 URLs that always fail use 3 attempts every cycle. `gap_report.py` and the planned
  manual cleanup were never done.

### 9. Ops gaps (planned, not built)
- **Backups:** `feature-backups.md` (pg_dump → epee01 via a systemd timer) was never
  implemented. **Postgres on nalu01 is the single point of failure, and nothing is backed up.**
- No alerting for failed cycles, missed scheduler runs, or a stalled sentiment worker.
- No migration tooling (§3).
- The materialized views are never refreshed automatically, and the `data.json` build
  pipeline is not in this repo.
- The README is an LLM prompt, not a README.

---

## 7. Doc inventory (what each `.md` is now)

| Doc | Status |
|---|---|
| `overview.md` | Original architecture. Mostly accurate. The job model and edge-case notes predate the May 10 redesign. |
| `phase0.md`, `phase1.md` | Build plans, largely implemented. Many verification and deploy boxes are unchecked. |
| `plan-current-urls.md` | Done except the step to activate the 35 priority domains (5a–5d). |
| `feature-automation.md` | Implemented, but describes the obsolete `reset-completed` endpoint. |
| `feature-status.md`, `feature-morestatus.md` | Implemented. Deploy boxes unchecked. |
| `bugfix-pending.md`, `bugfix-status.md` | Implemented in `e1c19a2` and `3e461a5`. Live migrations unconfirmed. |
| `bugfix-scrapes.md` | Implemented in `bb6d47c`. **Root cause is wrong (see Finding 1).** |
| `feature-backups.md`, `external-api.md` | **Not implemented.** |
| `deploy.md` | Fresh-install guide. Partly stale (references to `reset-completed` and `jobs.pending`). |
| `research_7may.md`, `research_9may.md` | Earlier snapshots. Superseded by this doc. `9may` has the errors noted above. |

## 8. Recommended next steps

1. **Check the live state on nalu01:**
   - `docker compose ps`
   - `curl localhost:8000/healthz`, then `/status` with a key
   - `docker compose logs --since 24h scheduler scraper-worker-1 | grep -E 'SUBPROCESS (TIMEOUT|OK)'`
   - In SQL: `SELECT max(scraped_at) FROM scrape_results;`

   Seven months of unattended daily cycles may have filled the disk with error rows, or may
   have stopped completely.
2. **Secrets hygiene:** rotate the OpenRouter key, scrub `output.txt`, and extend `.gitignore`. (Finding 7)
3. **Fix the queue hang** (Finding 1), rebuild the scraper image, run a limited cycle
   (`?limit=50`), and confirm the large sites succeed. Then compare success against
   `failed_urls.txt`.
4. **Make failed navigations real errors** (Finding 4), so the good/failed stats mean something.
5. **Fix chunk completeness** in the sentiment worker (Finding 3), and decide what to do with
   `unknown` labels.
6. **Model observations separately from content** (Finding 2) before trusting any
   partisan-over-time chart built from v2 data.
7. **Set up backups** (`feature-backups.md`), then cache `/public/status` (Finding 5).
8. Before any external worker: add key roles (Finding 6), the named tunnel, and a real `FRIEND_SETUP.md` URL.
9. Housekeeping:
   - Restore a real README and move the planning docs into `docs/`.
   - Add a `migrations/` folder.
   - Make the `SCHEDULE_HOUR` defaults agree.
   - Bump Playwright.
