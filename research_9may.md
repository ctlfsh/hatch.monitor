# Sentimentor v2 — Deep System Research

> **Dec 2026 corrections** (see bugfixes-updates-dec.md §7.8): `keys.json` stores raw tokens, not SHA-256 hashes, so treat the file as a secret. Compose did not pass `SCHEDULE_HOUR=13` to both services; that is fixed in §6.1.
*May 9, 2026*

---

## Overview

Sentimentor v2 is a distributed pipeline that monitors US federal government (.gov) websites for partisan content. It runs continuously on a homelab server (nalu01) and publishes results to a static frontend (hatch.watch) served from a second machine (epee01). The system is built entirely from Docker containers, communicates over a private Tailscale network, and exposes a single public-facing API endpoint via nginx.

The pipeline has five stages, each handled by a dedicated process:

1. **Scheduler** — wakes up once a day, syncs the URL list from CISA, resets jobs
2. **Coordinator** — HTTP API that hands out work, receives results, serves status
3. **Scraper workers** (×2) — fetch rendered page content using a headless Chromium browser
4. **Sentiment worker** — sends page text to an LLM and stores the classification
5. **Frontend** — static HTML+JS served by nginx, polls the coordinator for live status

The entire system runs on one physical machine (nalu01) with the exception of the nginx/frontend, which runs on epee01. Both machines are on the same Tailscale network. The coordinator is the only process that touches the database. Workers never touch Postgres directly.

---

## System Architecture Diagram (text)

```
                    ┌─────────────────────────────────────────┐
                    │                 nalu01                   │
                    │                                          │
                    │  ┌──────────┐    ┌────────────────────┐ │
                    │  │scheduler │    │    coordinator     │ │
                    │  │          │───▶│    FastAPI :8000   │ │
                    │  └──────────┘    └────────┬───────────┘ │
                    │                           │asyncpg      │
                    │  ┌──────────┐             │             │
                    │  │scraper-1 │────GET/POST▶│ ┌────────┐ │
                    │  └──────────┘             │ │Postgres│ │
                    │  ┌──────────┐             │ │  :5432 │ │
                    │  │scraper-2 │────GET/POST▶│ └────────┘ │
                    │  └──────────┘             │             │
                    │  ┌──────────┐             │             │
                    │  │sentiment │────GET/POST▶│             │
                    │  └──────────┘             └────────────┘│
                    │                                          │
                    │  coordinator port: 100.99.91.99:8000     │
                    └──────────────────────────────────────────┘
                                         │ Tailscale
                    ┌────────────────────▼─────────────────────┐
                    │                  epee01                   │
                    │  ┌──────────────────────────────────────┐ │
                    │  │  nginx :8080 (→ Cloudflare → public) │ │
                    │  │                                      │ │
                    │  │  GET /api/status  ──────────────────▶│ │
                    │  │  (proxy_pass to nalu01:8000/public/  │ │
                    │  │   status)                            │ │
                    │  │                                      │ │
                    │  │  GET / ──▶ static index.html         │ │
                    │  └──────────────────────────────────────┘ │
                    └───────────────────────────────────────────┘
```

---

## Docker Images — Quick Reference

| Service | Image | Base | Purpose |
|---|---|---|---|
| `postgres` | `postgres:16` | Official | Database |
| `coordinator` | built `./coordinator` | `python:3.12-slim` | API + job dispatch |
| `scraper-worker-1/2` | built `./scraper-worker` | `mcr.microsoft.com/playwright/python:v1.44.0-jammy` | Headless Chrome scraping |
| `sentiment-worker` | built `./sentiment-worker` | `python:3.12-slim` | LLM classification |
| `scheduler` | built `./tools` | `python:3.12-slim` | Daily trigger |
| `tools` | built `./tools` | `python:3.12-slim` | One-off admin scripts (profile: tools) |
| `web` (epee01) | `nginx:alpine` | Official | Static site + API proxy |

---

## Database Schema

Five tables, two materialized views, a pile of indexes. Postgres 16.

### `domains`
The CISA registry. One row per `.gov` domain, with metadata: organization name, city, state, domain type (Federal - Executive, etc.), security contact email, first/last seen timestamps. `sync_urls.py` upserts into this table on every daily run, and `last_seen_at` lets you detect domains that disappeared from the CISA feed.

### `urls`
One row per URL being monitored. Currently always `https://<domain>` (the apex). Has `scrape_interval_hours` (default 24) and `active` boolean. The coordinator's dispatch query checks this to decide what to scrape and when.

### `jobs`
The work queue. One row per scrape attempt. Status lifecycle: `pending` → `in_progress` → `completed`/`failed`. Records who claimed it (`claimed_by` = worker ID string), when, and when completed. There is no separate queue table — jobs IS the queue.

### `scrape_results`
Every scrape result. For successful fetches: stores `status_code`, `title`, `text` (up to 500k chars), `word_count`, and `text_hash` (SHA-256 first 16 hex chars). For errors: `text_hash` is NULL and every error attempt is stored unconditionally. The dedup logic is a partial unique index on `(url_id, text_hash) WHERE text_hash IS NOT NULL` — two successful scrapes of identical content get merged via `ON CONFLICT DO UPDATE SET scraped_at = EXCLUDED.scraped_at` rather than inserted twice.

### `sentiment_runs`
Classification results. One row per (scrape_result, model, prompt_version, chunk_index). `chunk_index` exists because long pages get split into 4000-char chunks and each chunk is classified separately. `label_override` flags manual reclassifications. Unique constraint on `(scrape_result_id, model, prompt_version, chunk_index)` prevents double-classification of the same chunk.

### `domain_throttle`
One row per domain, tracking `last_dispatched_at`. The coordinator updates this atomically with job creation. Any dispatch query filters out domains touched in the last 60 seconds, preventing both workers from hammering the same site simultaneously.

### Materialized Views

**`mv_latest_sentiment`** — For each URL, the most recent scrape with its most recent classification. Handles the chunk aggregation: a URL is `partisan` if ANY chunk of its latest scrape is partisan. The `partisan_quote` and `rationale` come from the highest-scoring partisan chunk (or highest overall if no chunks are partisan). This is what the data pipeline queries to build `data.json` for the frontend.

**`mv_partisan_over_time`** — Partisan counts per day, collapsed at the URL level (a URL with multiple partisan chunks still counts as one partisan URL). Used for the time-series chart on the frontend.

### Indexes

Targeted for the three hot query paths:
- Coordinator `/work` dispatch: `idx_urls_active`, `idx_jobs_status`, `idx_domain_throttle_dispatched`
- Coordinator `/sentiment-work`: `idx_scrape_results_status` (filters `status_code = 200`), `idx_sentiment_runs_scrape_id`
- Dedup check: `idx_scrape_results_url_text_hash` (partial unique index)

---

## Service Deep Dives

---

### 1. Scheduler (`tools/scheduler.py`)

**What it does:** A dead-simple time loop that fires once per day, then delegates.

**How it works:**

```python
SCHEDULE_HOUR = int(os.environ.get("SCHEDULE_HOUR", "3"))
```

On startup it calculates how many seconds until the next occurrence of `SCHEDULE_HOUR:00 UTC`, sleeps that long, then executes the daily run. After each run it sleeps 60 seconds before recalculating — this prevents re-triggering immediately if the run finishes in the same minute it started.

The daily run does two things in order:

1. **`run_sync_urls()`** — Spawns `sync_urls.py` as a subprocess via `subprocess.run()`. This is intentional: `sync_urls.py` uses `psycopg2` (synchronous), while `scheduler.py` uses `requests` (for the coordinator API). Keeping them separate processes avoids mixing sync/async DB connections and lets each use its own DB client. Log output from the subprocess is captured and prefixed with `[sync_urls]`.

2. **`reset_jobs()`** — Calls two coordinator admin endpoints: `POST /admin/reset-completed` (sets all completed jobs back to pending) and `POST /admin/reset-failed` (same for failed jobs). This is how the daily re-scrape cycle works — there's no "next scrape time" logic in the job itself. The scheduler just resets everything and the workers pick it back up.

**Test mode:** `SCHEDULE_INTERVAL_HOURS` bypasses the daily schedule and fires every N hours. `SCHEDULER_TEST_LIMIT` passes a `?limit=N` to `reset-completed` so only N random jobs get reset, preventing a full re-scrape during development.

**Note on SCHEDULE_HOUR mismatch:** The scheduler defaults to hour 3, the coordinator defaults to hour 13. This was a bug that got caught: `next_run_at` in the status modal was computing wrong because the coordinator didn't know what hour the scheduler was using. Fixed by passing `SCHEDULE_HOUR` as an env var to the coordinator from docker-compose.

---

### 2. `sync_urls.py` — URL List Management

**Source:** CISA's public GitHub repo, `dotgov-data/main/current-federal.csv`. This is the authoritative list of all registered `.gov` domains in the US federal government. CISA maintains it.

**Defensive fetching:**
- Checks HTTP 200
- Validates `Last-Modified` header — warns if data is older than 7 days
- Checks row count ≥ 1000 — aborts if the CSV is suspiciously short (e.g. CISA changed the format)
- All of these are fail-safe: if anything looks wrong, the script exits without touching the DB

**Sync logic:**
- For each row filtered to `"Federal - Executive"` domain type (default), upserts into `domains` and does `INSERT ... ON CONFLICT (url) DO NOTHING` into `urls`.
- New domains get URLs added. Existing URLs are never modified (scrape interval, active flag are set only on first insert).
- After the loop, checks how many `domains` rows have `last_seen_at` older than the run start — these are domains that appeared in the DB but not in this CISA pull, potentially deregistered. Printed as a warning, not acted upon automatically.

**Why psycopg2 not asyncpg:** This is a one-shot script run as a subprocess. Async makes no sense here — it would just add complexity for no concurrency benefit.

---

### 3. Coordinator (`coordinator/main.py` + `coordinator/db.py`)

The coordinator is the nervous system of the pipeline. Everything goes through it. Workers never touch Postgres directly.

#### Startup — lifespan context manager

```python
@asynccontextmanager
async def lifespan(app: FastAPI):
    pool = await db.get_pool()
    app.state.pool = pool
    reload_keys()
    asyncio.create_task(reclaim_loop())
    yield
    await db.close_pool()
```

FastAPI's `lifespan` parameter runs setup before the server starts serving requests and teardown when it shuts down. On startup: creates the asyncpg connection pool (2–10 connections), loads API keys from disk, and starts the reclaim background task. On shutdown: closes the pool cleanly.

#### Authentication — static file, live-reloadable

API keys are stored in `coordinator/keys.json` as `{sha256_hex: "worker_name"}`. The `require_api_key` dependency reads the `X-API-Key` header, looks it up in the in-memory `api_keys` dict, and returns the worker name (or raises 401). This worker name is used in log lines, making it easy to trace which worker did what.

Keys can be reloaded without restarting via `SIGHUP`:
```python
signal.signal(signal.SIGHUP, reload_keys)
```

And via the `POST /admin/reload-keys` endpoint. The file is mounted read-only into the container (`./coordinator/keys.json:/app/keys.json:ro`) so it can be edited on the host and reloaded without rebuilding.

#### Reclaim loop — the dead worker detector

```python
async def reclaim_loop():
    while True:
        await asyncio.sleep(60)
        try:
            n = await db.reclaim_timed_out_jobs(app.state.pool)
            if n:
                log.warning("Reclaimed %d timed-out job(s)", n)
        except Exception:
            log.exception("reclaim_loop error")
```

Every 60 seconds, resets any `in_progress` job where `claimed_at < now() - interval '5 minutes'` back to `pending`. This is the dead worker recovery mechanism. If a scraper crashes mid-fetch, its job gets orphaned as `in_progress`. After 5 minutes, this loop reclaims it. The 5-minute threshold is intentional — the max fetch timeout is 120 seconds, so a job still in_progress after 5 minutes is definitely stuck.

#### `/work` — job dispatch with atomic claiming

```sql
SELECT u.id AS url_id, u.url, u.domain
FROM urls u
WHERE u.active = true
  AND NOT EXISTS (  -- no in-flight job
      SELECT 1 FROM jobs j
      WHERE j.url_id = u.id AND j.status IN ('pending', 'in_progress')
  )
  AND NOT EXISTS (  -- domain throttle
      SELECT 1 FROM domain_throttle dt
      WHERE dt.domain = u.domain
        AND dt.last_dispatched_at > now() - interval '60 seconds'
  )
  AND (
      NOT EXISTS (SELECT 1 FROM scrape_results sr WHERE sr.url_id = u.id)
      OR (
          SELECT MAX(sr.scraped_at) FROM scrape_results sr WHERE sr.url_id = u.id
      ) < now() - (u.scrape_interval_hours || ' hours')::interval
  )
ORDER BY RANDOM()
LIMIT 1
FOR UPDATE OF u SKIP LOCKED
```

This is the most complex query in the system. Breaking it down:

- `WHERE active = true` — skip deactivated URLs
- `NOT EXISTS jobs (pending/in_progress)` — skip URLs already being worked on
- `domain_throttle` check — prevents dispatching two jobs for the same domain within 60 seconds (anti-hammering)
- `scrape_interval_hours` check — only dispatch URLs that haven't been scraped in 24 hours (or whatever the interval is set to)
- `ORDER BY RANDOM()` — distributes work randomly rather than always hitting the same URLs first
- `FOR UPDATE OF u SKIP LOCKED` — the critical part. This acquires a row lock on the URL row. If two workers call `/work` simultaneously, only one will get the lock; the other skips it via `SKIP LOCKED`. This prevents the same URL from being dispatched twice.

After selecting the URL, the transaction atomically inserts the job and updates `domain_throttle`. Returns 204 (no content) if nothing is available.

#### `/result` — storing scrape output

Calls `db.complete_job()` which runs in a single transaction:
1. Fetches the job to get `url_id` and verify it's `in_progress`
2. If late (status already changed), logs a warning but still inserts
3. Inserts into `scrape_results` with dedup logic (see below)
4. Updates job to `completed`

**The dedup logic:**

For success results (text_hash is not NULL):
```sql
INSERT INTO scrape_results (...)
ON CONFLICT (url_id, text_hash) WHERE text_hash IS NOT NULL
DO UPDATE SET scraped_at = EXCLUDED.scraped_at
```

This means if a page's content hasn't changed, we don't create a new scrape_result row — we just update `scraped_at` on the existing one. This keeps the table lean and prevents the sentiment worker from re-classifying identical content. Critical detail: it updates `scraped_at` rather than doing nothing. If it did nothing, the next dispatch check (`MAX(scraped_at) < now() - interval '24 hours'`) would think the page was never re-scraped and queue it again immediately. Updating `scraped_at` resets the 24-hour clock.

For error results (text_hash is NULL): always inserts a new row. Every failed attempt is recorded — no dedup on errors.

#### `/heartbeat` — in-memory worker state

```python
_worker_state: dict = {}

@app.post("/heartbeat")
async def post_heartbeat(payload: HeartbeatPayload, ...):
    _worker_state[payload.worker_id] = {
        "url": payload.url,
        "action": payload.action,
        "updated_at": datetime.utcnow(),
    }
    return {"ok": True}
```

Pure in-memory. No DB write. Workers POST to this before starting a fetch (`action: "scraping"`) and after finishing (`action: "waiting"`). The state is lost on coordinator restart but recovers within seconds as workers send their next heartbeat.

The stale threshold in `/public/status` is 180 seconds (3 minutes). The max fetch timeout is 120 seconds, so the 60-second buffer means a worker processing a slow URL won't flip to "waiting" falsely.

#### `/public/status` — the unauthenticated status endpoint

Merges data from three sources:
1. DB aggregate counts (jobs, scrape_results, sentiment_runs) via `db.get_status()`
2. In-memory `_worker_state` (live activity from heartbeats)
3. In-memory `_worker_locations` (coordinates loaded from `WORKER_LOCATIONS` env var at startup)

The worker list is built by taking the union of all worker IDs seen in `jobs.claimed_by` (from DB) and all worker IDs in `_worker_state` (from heartbeats). This means a worker that has never completed a job but has sent a heartbeat will appear, and a worker that completed jobs but has been offline for >3 minutes will still appear (with completed count from DB, action: "waiting").

`next_run_at` is computed from `_schedule_hour` (loaded from `SCHEDULE_HOUR` env var):
```python
def next_run_utc() -> str:
    now = datetime.now(timezone.utc)
    target = now.replace(hour=_schedule_hour, minute=0, second=0, microsecond=0)
    if now >= target:
        target += timedelta(days=1)
    return target.isoformat()
```

This is stateless — computed fresh on every request.

**CORS:** Only `GET` methods are allowed. The coordinator is bound to the Tailscale IP (`100.99.91.99:8000`) not a public IP, so it's not directly reachable from the internet. CORS with `allow_origins=["*"]` is fine here because the only sensitive data is behind API key auth, and the public status endpoint has no auth.

#### `db.get_status()` — aggregate query

Runs five queries to build the status snapshot. Not a single complex query — five separate simple ones. Each uses `fetchval` or `fetch` directly, with no ORM. asyncpg returns asyncpg Record objects; they get converted to plain dicts before returning.

---

### 4. Scraper Workers (`scraper-worker/worker.py`)

Two identical instances (`scraper-worker-1`, `scraper-worker-2`) with different API keys and worker IDs.

#### The base image choice

The scraper uses `mcr.microsoft.com/playwright/python:v1.44.0-jammy` — Microsoft's official Playwright image which includes a pre-installed Chromium browser and all its system dependencies (fonts, audio libs, etc.). This is significantly larger than `python:3.12-slim` but avoids the nightmare of installing Chromium and its deps manually in a Dockerfile.

#### The subprocess isolation pattern

Playwright is a known crasher, especially with anti-bot pages. The key design decision is running every fetch in a child process:

```python
def run_fetch_subprocess(url, ...) -> tuple[int, str, str | None]:
    q = multiprocessing.Queue()
    p = multiprocessing.Process(target=_fetch_worker, args=(..., q))
    p.start()
    p.join(timeout=fetch_timeout)
    if p.is_alive():
        p.kill()
        p.join()
        return 0, "", f"fetch timed out after {fetch_timeout}s"
    ...
```

Each URL fetch spawns a fresh child process. The child runs Playwright, puts the result into a `multiprocessing.Queue`, and exits. The parent waits up to `fetch_timeout` seconds (default 120). If the child hangs, the parent kills it. This means:

- A Playwright crash or segfault kills only the child, not the worker loop
- A hung page load hits the timeout and gets killed cleanly
- Memory is fully reclaimed between fetches (Chromium leaks)

`multiprocessing.set_start_method("spawn", force=True)` is set in `main()` — not at module level. The `spawn` method is required because:
1. Playwright is not fork-safe (it uses background threads that don't survive a fork cleanly)
2. On Linux, the default multiprocessing start method is `fork`, which would cause subtle crashes

The `force=True` is needed because by the time `main()` runs, the interpreter may have already set the start method (e.g. if something imported multiprocessing earlier).

#### The zombie process problem and `init: true`

When a subprocess ends, its parent must call `wait()` to reap it. If the parent doesn't, the child becomes a zombie — its PID entry stays in the process table. Docker containers run with PID 1 being the CMD entrypoint (in this case `python worker.py`). PID 1 doesn't have automatic zombie reaping — that's normally the init system's job.

When the fetch subprocess spawns Chromium and then exits, Python calls `p.join()` on the subprocess, which reaps it. But Chromium itself is a grandchild process — it's spawned by the subprocess, and when the subprocess is killed, Chromium can become an orphan. Orphans get reparented to PID 1 (the Python worker), which never calls `wait()` on them, so they pile up as zombies.

The fix is `init: true` in docker-compose, which makes Docker inject `tini` as PID 1 before the Python process. `tini` is a minimal init that does exactly one thing: reaps zombies. The Python process runs as a child of tini, not as PID 1.

#### The fetch function itself

```python
def fetch(url, wait_ms=3000, goto_timeout=30000, headless=True):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=[
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
            "--no-sandbox",
        ])
        context = browser.new_context(
            viewport={"width": 1920, "height": 1080},
            user_agent="Mozilla/5.0 (Macintosh; ...) Chrome/131.0.0.0 Safari/537.36",
            locale="en-US",
            timezone_id="America/New_York",
            extra_http_headers={...},
        )
        page = context.new_page()
        stealth_sync(page)
```

Several anti-bot evasion techniques:
- `--disable-blink-features=AutomationControlled` removes the `navigator.webdriver` flag that Cloudflare and others check
- `playwright_stealth` patches ~20 browser fingerprint signals (canvas, WebGL, permissions, plugins, etc.)
- Realistic user agent, viewport, locale, timezone, and request headers
- Random wait time with ±500–1000ms jitter after page load to simulate human timing
- Scroll down 25% of the page (triggers lazy load, looks more human)

The goto has a two-stage fallback:
```python
try:
    response = page.goto(url, wait_until="networkidle", timeout=goto_timeout)
except PlaywrightTimeoutError:
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=goto_timeout)
    except PlaywrightTimeoutError:
        pass
```

`networkidle` means "no network activity for 500ms" — ideal but many SPAs and analytics-heavy sites never reach it. Fallback to `domcontentloaded` (HTML parsed, deferred scripts not yet run) is a best-effort. If even that times out, `html = page.content()` is still called to grab whatever loaded.

#### Text extraction

`extract_text()` uses BeautifulSoup to strip `<script>`, `<style>`, and `<noscript>` tags before extracting text, then `clean_text()` strips blank lines and normalizes whitespace. The text is capped at `MAX_TEXT_CHARS` (500k) as a safety rail — not a design target for what gets sent to the LLM (that's `LLM_CHUNK_CHARS`).

#### Content dedup hash

```python
def compute_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]
```

16 hex chars = 64 bits of hash. Collision probability with ~1300 URLs is negligible. The short hash saves space in the DB index and is faster to compare.

#### Heartbeat integration

Three call sites in the main loop:
1. Before `run_fetch_subprocess()`: `post_heartbeat(worker_id, url, "scraping")`
2. After posting result: `post_heartbeat(worker_id, None, "waiting")`
3. When `get_work()` returns 204: `post_heartbeat(worker_id, None, "waiting")`

The function swallows all exceptions:
```python
def post_heartbeat(worker_id, url, action):
    try:
        SESSION.post(f"{COORDINATOR_URL}/heartbeat", json=..., timeout=5)
    except Exception:
        pass
```

Heartbeats are best-effort. A coordinator restart or network hiccup should never stall a scrape.

#### Backoff

Two separate `Backoff` instances: `idle_backoff` (for when there's no work) and `error_backoff` (for HTTP errors getting work). Both start at 5 seconds and double up to 60. The idle backoff resets when work is found. The error backoff resets when a successful response comes back. Keeping them separate means an idle worker backs off slowly while an erroring worker backs off independently.

---

### 5. Sentiment Worker (`sentiment-worker/worker.py` + `sentiment-worker/llm.py`)

#### Main loop structure

Mirrors the scraper pattern: poll for work, process batch, post results, repeat. Two key differences:
1. Works in batches (20 items at a time, configurable via `SENTIMENT_BATCH_SIZE`)
2. No subprocess isolation — the LLM call is just an HTTP request, nothing that can crash the process

#### Getting work — `/sentiment-work`

```python
GET /sentiment-work?model=google/gemma-4-31b-it:free&prompt_version=v1&batch_size=20
```

The coordinator returns up to 20 `scrape_results` rows that:
- Have `status_code = 200` (successful scrape)
- Have `word_count >= 50` (not empty/trivial pages)
- Do NOT have a `sentiment_runs` row for this exact `(model, prompt_version)` combination

The `(model, prompt_version)` parameterization is intentional — you can re-run classification with a different model or prompt without losing the existing data. Each combination is independent. The sentiment worker embeds these as query params so the coordinator can filter appropriately.

#### Chunking

Long pages (>4000 chars of extracted text) are split into chunks:
```python
def chunk_text(text, chunk_chars=4000):
    while len(text) > chunk_chars:
        split_at = text.rfind(" ", 0, chunk_chars)  # split on whitespace boundary
        if split_at == -1:
            split_at = chunk_chars  # no space found, hard split
        chunk = text[:split_at].strip()
        text = text[split_at:].strip()
```

Splits on the last space before the limit so words aren't cut mid-word. Each chunk gets its own `sentiment_runs` row with its own `chunk_index`. The materialized view aggregates chunks back: a page is partisan if ANY chunk is partisan.

The stored text is up to 500k chars (`MAX_TEXT_CHARS`). The LLM only sees 4k chars per chunk. This means very long pages get many API calls. In practice most government homepages are well under 4k chars of meaningful text.

#### The LLM client (`llm.py`)

**Text sanitization before sending:**
```python
def sanitize_text(text, max_chars=4000):
    text = html.unescape(text)                         # decode &amp; etc.
    text = re.sub(r'[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]', '', text)  # control chars
    text = re.sub(r'<\|[^>]*\|>', '', text)            # Llama special tokens
    text = re.sub(r"```.*?```", "", text, flags=re.S)  # strip code fences (prompt injection)
    text = re.sub(r'([^\w\s])\1{3,}', r'\1\1', text)  # collapse repeated punctuation
    text = re.sub(r'\s+', ' ', text).strip()
    return text[:max_chars]
```

The Llama special token stripping (`<|...|>`) prevents a page from injecting tokens that could manipulate the model. The code fence stripping prevents prompt injection via ` ``` ` blocks. These were real concerns when running open-weight models.

**The prompt:**
```
You are a sentiment classifier looking for ANY partisan or accusatory statements 
on US government websites or ANY potential violations of the Hatch Act...

Return strict JSON ONLY with keys:
  label ∈ ["partisan","neutral"], score ∈ [0,1], rationale (short), 
  partisan_quote (exact quote or null).
```

Temperature is 0.0 for deterministic output. `max_tokens: 256` — the JSON response is short, no need for more. Both the system prompt and user prompt hammer "JSON only" because open-weight models frequently wrap JSON in prose or code fences.

**JSON extraction:**
```python
def extract_json_object(s: str) -> dict:
    s = re.sub(r"^```(?:json)?|```$", "", s, ...)  # strip code fences
    s = re.sub(r"<\|[^>]*\|>", "", s)              # strip special tokens
    try:
        return json.loads(s)   # fast path: clean JSON
    except Exception:
        pass
    # Slow path: find first { and walk to matching }
    start = s.find("{")
    depth = 0
    for i in range(start, len(s)):
        if s[i] == "{": depth += 1
        elif s[i] == "}":
            depth -= 1
            if depth == 0:
                return json.loads(s[start:i+1])
```

The brace-walking fallback handles models that wrap JSON in prose ("Sure, here's the JSON: {...}"). Robust enough for all the open-weight models tested.

**Retry logic:**
```python
backoff = 5
for attempt in range(self.max_retries + 1):
    try:
        resp = requests.post(...)
        if resp.status_code == 429:
            retry_after = int(resp.headers.get("Retry-After", backoff))
            time.sleep(retry_after)
            continue
        resp.raise_for_status()
        raw = resp.json()["choices"][0]["message"]["content"]
        return self._parse(raw)
    except ...:
        time.sleep(backoff)
        backoff = min(backoff * 2, 60)
```

429 rate limit responses use `Retry-After` from the response header if present (OpenRouter sends it). Other errors use exponential backoff starting at 5s. After all retries exhausted, raises `RuntimeError`. The caller in `worker.py` catches this and `break`s out of the chunk loop, leaving the item unclassified for the next poll cycle.

**Label normalization:**
```python
lbl = str(data.get("label", "")).lower()
if lbl not in {"partisan", "neutral"}:
    lbl = "unknown"
score = 1.0 if lbl == "partisan" else 0.0 if lbl == "neutral" else 0.0
```

Score from the LLM is discarded and recomputed deterministically from the label. This is intentional — the model's numeric score was unreliable (it would sometimes say `label: "partisan", score: 0.3`). Using label-derived scores makes the data consistent.

**Error behavior change:** Originally, if the LLM returned a 400/500 error, the result was stored as `"unknown"`. This caused misclassifications when API errors happened for pages that would have classified as partisan. The fix was to not write "unknown" on API errors at all — leave the item unclassified and retry next poll cycle. Only genuine model-returned "unknown" labels (when JSON parses but label isn't partisan/neutral) are stored.

#### Heartbeat in the sentiment worker

```python
for item in batch:
    url = item.get("url", "")
    post_heartbeat(worker_id, url, "analyzing")
    # ... classify ...
post_heartbeat(worker_id, None, "waiting")
```

Fires per-item at the top of the loop (before the LLM call), so the status modal shows the URL currently being analyzed. The LLM call can take 5–30 seconds for slow models, so this is useful signal.

---

### 6. Frontend — nginx on epee01

#### Network topology

epee01 is a different physical machine from nalu01. They communicate over Tailscale (a WireGuard-based mesh VPN). The coordinator is bound to `100.99.91.99:8000` — that's nalu01's Tailscale IP. It's not reachable from the public internet directly, only from other Tailscale nodes.

The nginx container on epee01 has two jobs:

1. **Serve static files** from `/home/wikiwiki/wrangling/sentimentor-web/site/` (volume-mounted read-only). The static files — `index.html`, `data.json` — are copied here manually or by a build script.

2. **Proxy `/api/status`** to the coordinator:
```nginx
location /api/status {
    proxy_pass http://100.99.91.99:8000/public/status;
    proxy_set_header Host $host;
}
```

This is the only bridge between the public internet and the nalu01 backend. The coordinator's `/public/status` endpoint is unauthenticated by design — it's the one endpoint that doesn't require an API key. All other coordinator endpoints (worker APIs, admin endpoints) are only reachable from within the Tailscale network.

The nginx itself listens on `127.0.0.1:8080` — localhost only. Cloudflare sits in front of epee01 and routes the public domain (hatch.watch) to port 8080.

#### epee01 docker-compose

```yaml
services:
  web:
    image: nginx:alpine
    ports:
      - "127.0.0.1:8080:80"
    volumes:
      - /home/wikiwiki/wrangling/sentimentor-web/site:/usr/share/nginx/html:ro
      - ./nginx.conf:/etc/nginx/conf.d/default.conf:ro
```

Uses `nginx:alpine` (smallest official nginx image, ~8MB). No custom build needed.

---

### 7. Frontend (`index.html`)

A single-file static site. No build step, no bundler, no framework. Everything is in one HTML file.

#### Data sources

Two completely separate data sources:
1. **`data.json`** — static file, built by an offline pipeline from the historical archive (v1 sentimentor data). Contains time-series, partisan cards, label flips, summary stats. Loaded once on page init.
2. **`/api/status`** — live API, polled every 15 seconds. Contains only operational status (job counts, worker activity, scrape timestamps).

These serve different purposes. `data.json` is the public research data — the actual classification results. The status endpoint is operational monitoring. They're deliberately decoupled: you could tear down the entire nalu01 pipeline and the site would still show historical data, just with a red status light.

#### Status modal

```javascript
let statusMap = null;
let mapInitialized = false;

function openStatusModal() {
    document.getElementById('status-modal-overlay').classList.add('open');
    if (!mapInitialized) {
        mapInitialized = true;
        statusMap = L.map('worker-map').setView([21.35, -158.07], 12);
        L.tileLayer('https://{s}.tile.openstreetmap.org/...').addTo(statusMap);
        if (window._pendingWorkers) {
            updateMarkers(window._pendingWorkers);
            window._pendingWorkers = null;
        }
    }
    setTimeout(() => statusMap && statusMap.invalidateSize(), 50);
}
```

The Leaflet map is initialized lazily — only when the modal is opened for the first time. This avoids loading tile images for users who never open the status modal. The `invalidateSize()` call after 50ms is necessary because the map renders into a hidden element (`display: none` overlay), which has zero dimensions. After the overlay becomes visible, Leaflet needs to recalculate its container size or tiles don't render correctly.

`window._pendingWorkers` is a buffer for the case where `fetchStatus()` fires and receives worker locations before the modal has been opened (and thus before the map exists). The markers are stored in `_pendingWorkers` and drawn as soon as the modal opens.

#### Status light logic

```javascript
const hasWorkers = d.workers && d.workers.some(w => w.completed > 0);
light.className = hasWorkers ? 'green' : 'red';
```

Green = at least one worker has completed at least one job. Red = fetch failed OR no workers have completed anything. The intent is: green means the pipeline is running and has produced results; red means something is wrong or the system just started.

#### Worker table

```javascript
const action = w.action || 'waiting';
const activity = action === 'waiting'
    ? '<span style="color:#aaa">waiting</span>'
    : `${action} <span style="font-size:0.8em;color:#555">${escHtml(w.current_url || '')}</span>`;
const jobsCell = w.id.includes('sentiment') ? '—' : w.completed.toLocaleString();
```

The sentiment worker appears in the same table as scrapers. The "Jobs completed" column shows "—" for the sentiment worker because `jobs.claimed_by` tracks scraper jobs, not sentiment classifications — the sentiment worker doesn't claim jobs from the jobs table at all. Detecting this via `w.id.includes('sentiment')` is a simple heuristic that works given the naming convention.

#### `fetchStatus()` polling

```javascript
fetchStatus();
setInterval(fetchStatus, 15000);
```

Fires immediately on page load (so the status light isn't grey for 15 seconds), then every 15 seconds. The 15-second interval is a balance: short enough to show live activity during an active scrape, long enough to not hammer the coordinator.

The `STATUS_URL` switches between environments:
```javascript
const STATUS_URL = window.location.hostname === 'localhost'
    ? 'http://localhost:8000/public/status'
    : '/api/status';
```

On localhost, hits the coordinator directly. In production, uses the nginx proxy path. This lets the frontend be tested locally without any proxy setup.

#### Chart.js usage

The chart renders four modes (Sites, Traffic %, Est. Daily, Est. Cumulative) from the same `data.json` dataset. Key pattern: each mode switch destroys and recreates the chart instance:

```javascript
if (chartInstance) {
    chartInstance.destroy();
    chartInstance = null;
}
const existing = Chart.getChart(canvas);
if (existing) existing.destroy();
```

The double-destroy (own reference + Chart.js registry lookup) handles the case where the chart reference gets out of sync with Chart.js's internal registry, which can happen if the canvas element gets reused.

The Est. Daily chart is a mixed type (bar + line on dual Y axes). The bar represents partisan visit estimates, the line is total .gov traffic as a 7-day rolling average. The dual Y axes (`y` for partisan visits, `y2` for total .gov traffic) are necessary because the scales differ by ~100×. `y2` is hidden (`display: false`) — it exists only to scale the line independently, with no visible axis label.

---

## Engineering Decisions and Trade-offs

### Why not a message queue (Redis, RabbitMQ)?

The coordinator's job table in Postgres serves as the queue. `FOR UPDATE SKIP LOCKED` makes it safe for concurrent workers. This means one fewer moving part — no Redis to deploy, monitor, or back up. The trade-off is that Postgres is doing work a dedicated queue would handle more efficiently at scale. For two scraper workers and ~1300 URLs, this is completely fine.

### Why not async in scraper/sentiment workers?

Both workers use `requests` (synchronous HTTP) and `time.sleep()`. They could have used `aiohttp` and `asyncio`. The decision not to: each worker is a single-threaded loop processing one item at a time. Async would add complexity with zero concurrency benefit — the bottleneck is network I/O to external sites (scrapers) or the LLM API (sentiment), not the coordinator communication.

### Why subprocess isolation for Playwright?

Playwright's Chromium is a separate process anyway, but the Python Playwright bindings maintain state between pages in the same browser context. Running in a subprocess means each URL gets a completely fresh browser instance — no state leakage between pages, no memory accumulation, clean crash isolation. The cost is subprocess spawn overhead (~1-2 seconds) per URL, which is negligible against a 30-second page load timeout.

### Why bearer token auth rather than mTLS or JWTs?

Static API keys in a JSON file. Simple to manage, simple to rotate (edit file, send SIGHUP). For a homelab system on a private Tailscale network, this is entirely appropriate. The keys are SHA-256 hashes, not plaintext passwords, so the keys.json file doesn't expose the actual credentials if it leaks.

### Why materialized views rather than live queries?

`mv_latest_sentiment` and `mv_partisan_over_time` are materialized because the underlying join chain (urls → scrape_results → sentiment_runs, collapsed across chunks, filtered to latest) is expensive to run live, especially as the tables grow. The offline `data.json` build pipeline refreshes these views before querying. They're not refreshed by the live pipeline at all — they serve the historical data site, not the live status.

### Why `DO UPDATE SET scraped_at` rather than `DO NOTHING`?

The dedup trap: if identical content does `DO NOTHING`, the `scraped_at` of the existing row doesn't update. The coordinator's dispatch query looks at `MAX(scraped_at)` to decide if a URL needs re-scraping. If `scraped_at` never updates, the URL re-queues every cycle, causing 12k jobs for 610 URLs as every URL gets scraped ~20 times. The fix is `DO UPDATE SET scraped_at = EXCLUDED.scraped_at` — same row, updated timestamp, 24-hour clock resets correctly.

### Why is the frontend on a different machine?

epee01 was already running as a web server for other projects. Cloudflare was already pointed at it. Moving the static site there required no DNS changes. The Tailscale proxy solves the cross-machine API access cleanly. The trade-off is operational complexity (two machines to manage) versus setup simplicity (using existing infrastructure).

### Why 16-char hash instead of full SHA-256?

64 bits is more than enough collision resistance for ~1300 URLs with O(100) scrapes each. The full hash is 64 chars; 16 chars saves 48 bytes per row in the DB index. Not a meaningful saving at this scale, but there's also no reason to store more than needed.

### Why `SCHEDULE_HOUR` is inconsistent between scheduler and coordinator

The scheduler defaulted to `3` (3:00 UTC) and the coordinator defaulted to `13` (13:00 UTC). These are the same time — 3:00 UTC is... actually they're different. `SCHEDULE_HOUR=3` means 3 AM UTC (5 PM HST previous day). `SCHEDULE_HOUR=13` means 1 PM UTC (3 AM HST). The docker-compose now explicitly passes `SCHEDULE_HOUR: ${SCHEDULE_HOUR:-13}` to both services to keep them in sync. The scheduler's default of 3 was wrong for this deployment and overridden by the env var.
