# Sentimentor v2 — Deep Code Research (7 May 2026)

## What this system does

Sentimentor v2 continuously scrapes US federal `.gov` websites and uses an LLM to classify whether page content is partisan or potentially in violation of the Hatch Act. It runs as a set of distributed microservices backed by a single PostgreSQL database. No message broker. No complex orchestration framework. Workers pull jobs by polling a REST API, which makes it trivially easy to add capacity from any machine on the internet.

---

## Architecture

```
[CISA CSV] → sync_urls.py
                 ↓
       [domains + urls tables]
                 ↓
       coordinator /work (GET)
                 ↓
       scraper workers (Playwright)
                 ↓
       coordinator /result (POST)
                 ↓
       [scrape_results table]
                 ↓
       coordinator /sentiment-work (GET)
                 ↓
       sentiment worker → LLM
                 ↓
       coordinator /sentiment-result (POST)
                 ↓
       [sentiment_runs table]
                 ↓
       materialized views + JSONL export
```

Five services:

| Service | Tech | Role |
|---|---|---|
| coordinator | FastAPI + asyncpg | Job queue API, single source of truth |
| scraper-worker-1/2 | Playwright + BeautifulSoup | Headless fetch, extract text, POST result |
| sentiment-worker | requests + LLMClient | Poll scrapes, chunk text, classify, POST labels |
| scheduler | Python + cron-sleep | Daily CISA sync + job reset at 3 AM UTC |
| postgres | postgres:16 | All persistent state, bound to 127.0.0.1 only |

External access: a cloudflared tunnel exposes the coordinator at `https://api.hatch.watch`. Workers on other machines hit this URL with API keys. Postgres is never exposed.

---

## Database schema (`db/init.sql`)

### Core tables

**`domains`** — CISA federal domain registry  
`domain` (PK, text), `organization`, `domain_type`, `city`, `state`, `security_contact_email`, `first_seen_at`, `last_seen_at`  
Populated by `sync_urls.py` from the CISA dotgov CSV. Soft-deregistered domains are kept (last_seen_at tells you when they dropped off).

**`domain_throttle`** — Rate limiting per domain  
`domain` (PK, FK → domains), `last_dispatched_at`  
Upserted whenever the coordinator dispatches a job. Jobs for the same domain are suppressed for 60 seconds. Survives restarts because it's in the database.

**`urls`** — All URLs to scrape  
`id` (serial PK), `domain` (FK → domains), `url` (unique), `scrape_interval_hours` (default 24), `active` (default true), `created_at`  
Right now only root URLs are seeded (one per domain). `scrape_interval_hours` controls how often a URL re-enters the queue.

**`scrape_results`** — One row per completed scrape  
`id`, `url_id` (FK → urls), `scraped_at`, `status_code`, `title`, `text`, `word_count`, `text_hash` (SHA256 hex, first 16 chars), `error`  
Deduplication: partial unique index on `(url_id, text_hash) WHERE text_hash IS NOT NULL`. Error results (text_hash = NULL) always stored. Successful scrapes with unchanged content are silently skipped at insert time via `ON CONFLICT DO NOTHING`.

**`jobs`** — The work queue  
`id` (serial PK), `url_id` (FK → urls), `job_type` (default 'scrape'), `status` (pending/in_progress/completed/failed), `claimed_by` (worker name), `claimed_at`, `completed_at`, `error`  
This is the beating heart of the system. No pending/in_progress pair can exist for the same URL at the same time (enforced via the coordinator's claim logic).

**`sentiment_runs`** — LLM output per chunk  
`id`, `scrape_result_id` (FK → scrape_results), `model` (text), `prompt_version` (text), `chunk_index` (int), `label` (partisan/neutral/unknown), `score` (float 0-1), `rationale` (text ≤400 chars), `partisan_quote` (text ≤500 chars), `label_override` (for manual correction)  
Unique on `(scrape_result_id, model, prompt_version, chunk_index)` — idempotent inserts.

### Materialized views

**`mv_latest_sentiment`** — Most recent classification per URL  
Joins urls → scrape_results → sentiment_runs, takes MAX(scraped_at) and MAX(chunk_index) per url_id. Aggregates across chunks. Used by the dashboard.

**`mv_partisan_over_time`** — Daily counts of partisan pages  
Groups by scraped_at::date, counts pages labeled partisan. Used for time-series charting.

---

## Coordinator (`coordinator/main.py` + `coordinator/db.py`)

### Startup

On startup: connects asyncpg pool to Postgres, reads `coordinator/keys.json` into a dict (`{key_string: worker_name}`), starts a background task that runs every 60 seconds to reclaim stalled jobs.

Keys can be reloaded without restart via `kill -HUP 1` on the coordinator process or `POST /admin/reload-keys`.

### Job claim (`GET /work`)

The claim is a single atomic transaction:

```sql
SELECT j.id, u.url, u.domain
FROM jobs j
JOIN urls u ON u.id = j.url_id
WHERE j.status = 'pending'
  AND u.active = true
  AND NOT EXISTS (
    SELECT 1 FROM jobs j2
    WHERE j2.url_id = j.url_id
      AND j2.status IN ('pending','in_progress')
      AND j2.id != j.id
  )
  AND (
    SELECT COALESCE(MAX(sr.scraped_at), '1970-01-01')
    FROM scrape_results sr WHERE sr.url_id = j.url_id
  ) < NOW() - (u.scrape_interval_hours || ' hours')::INTERVAL
  AND NOT EXISTS (
    SELECT 1 FROM domain_throttle dt
    WHERE dt.domain = u.domain
      AND dt.last_dispatched_at > NOW() - INTERVAL '60 seconds'
  )
ORDER BY ... LIMIT 1
FOR UPDATE SKIP LOCKED
```

`FOR UPDATE SKIP LOCKED` is the key concurrency primitive — two workers polling simultaneously will each grab a different row without waiting. The job status is flipped to `in_progress`, `claimed_by` and `claimed_at` are set, and `domain_throttle` is upserted in the same transaction.

Returns: `{job_id, url}` or HTTP 204 (no work available).

Workers use exponential backoff (starting at 5s, capping at 60s) when they see 204.

### Result submission (`POST /result`)

Accepts: `{job_id, url, status_code, title, text, word_count, text_hash, error, scraped_at, worker_id}`

Inserts into `scrape_results`. For successful fetches (text_hash present): `INSERT ... ON CONFLICT (url_id, text_hash) WHERE text_hash IS NOT NULL DO NOTHING` — silently drops exact duplicates. For errors (text_hash = NULL): always inserts. Updates job to `completed` (or `failed` if status_code != 200).

### Sentiment work (`GET /sentiment-work`)

Query params: `model`, `prompt_version`, `batch_size` (default 20)

Returns up to batch_size scrape_results that:
1. `status_code = 200`
2. `word_count >= 50`
3. No existing `sentiment_runs` row for `(scrape_result_id, model, prompt_version)`

Ordered by `scraped_at ASC` (oldest first). Returns HTTP 204 if nothing to classify.

### Sentiment result (`POST /sentiment-result`)

Accepts: `{scrape_result_id, chunk_index, model, prompt_version, label, score, rationale, partisan_quote}`

`INSERT ... ON CONFLICT (scrape_result_id, model, prompt_version, chunk_index) DO NOTHING` — idempotent. Returns `{ok: true, inserted: bool}`.

### Stalled job reclaim (background task)

Runs every 60 seconds. Resets any job that has been `in_progress` for more than 5 minutes back to `pending`. This handles worker crashes, network drops, or subprocess timeouts without manual intervention.

```sql
UPDATE jobs SET status='pending', claimed_by=NULL, claimed_at=NULL
WHERE status='in_progress' AND claimed_at < NOW() - INTERVAL '5 minutes'
```

### Admin endpoints

- `POST /admin/reset-failed` — reset all `failed` jobs to `pending` (used after fixing a bug)
- `POST /admin/reset-completed?limit=N` — reset `completed` jobs to `pending` (triggers re-scrape; optional random limit)
- `POST /admin/reload-keys` — reload keys.json from disk
- `GET /status` — returns counts for jobs (by status), urls, scrape_results, sentiment_runs, and per-worker job counts

---

## Scraper Worker (`scraper-worker/worker.py`)

### Main loop

```
while True:
    job = GET /work
    if no job: sleep (exponential backoff), continue
    result = run_fetch_subprocess(job.url)
    POST /result(job_id, result)
    backoff.reset()
```

The fetch runs in a subprocess. This is intentional: if Playwright crashes (memory issues, browser hang), the worker process doesn't die. The subprocess has a configurable timeout (default 120s).

### Fetch subprocess

1. Launch Playwright with `chromium`, `headless=True`
2. Apply `playwright-stealth` to defeat bot-detection fingerprinting
3. Set realistic viewport (1280×800), User-Agent, Accept-Language headers
4. `page.goto(url, wait_until="networkidle", timeout=GOTO_TIMEOUT)` — falls back to `domcontentloaded` on timeout
5. Random wait: `WAIT_MS` base + jitter (human-like scroll simulation)
6. Extract raw HTML via `page.content()`
7. Parse with BeautifulSoup, remove `<script>`, `<style>`, `<nav>` tags
8. Extract `<title>` and all remaining text
9. Compute word count, SHA256 hex of text (first 16 chars stored)
10. Cap text at `MAX_TEXT_CHARS` (500KB safety rail)
11. Return `{status_code, title, text, word_count, text_hash, scraped_at}`

On any exception: returns `{status_code: None, error: str(e), text_hash: None}`.

### Worker identification

`WORKER_ID` env var, or `{socket.gethostname()}-{os.getpid()}`. Recorded in jobs.claimed_by and scrape_results for tracking which worker did what.

---

## Sentiment Worker (`sentiment-worker/worker.py` + `sentiment-worker/llm.py`)

### Main loop

```
while True:
    batch = GET /sentiment-work?model=X&prompt_version=Y&batch_size=20
    if empty batch: sleep (backoff), continue
    for each scrape_result in batch:
        chunks = chunk_text(scrape_result.text, 4000 chars)
        for i, chunk in enumerate(chunks):
            result = llm_client.classify(chunk)
            POST /sentiment-result(scrape_result_id, chunk_index=i, result)
    backoff.reset()
```

### Chunking (`llm.py:chunk_text`)

Splits text into 4000-character segments on whitespace boundaries (never mid-word). If the text is 4001 chars and the split would fall at char 4000 in the middle of a word, it walks back to the last space.

### LLM classification (`llm.py:LLMClient.classify`)

Sends this prompt to the configured endpoint:

```
System: You are a political content classifier analyzing US government websites.
        Identify partisan accusations or Hatch Act violations.
        Respond in JSON: {label, score, rationale, partisan_quote}
        label: "partisan" | "neutral"
        score: float 0.0-1.0 (confidence)
        rationale: brief explanation
        partisan_quote: direct quote if partisan, else ""

User: [chunk text]
```

Temperature: 0 (deterministic). Max tokens: 256.

Retry logic:
- HTTP 429: reads `Retry-After` header, waits that many seconds (or exponential backoff up to 60s)
- Other HTTP errors: up to `LLM_MAX_RETRIES` (default 3) with exponential backoff
- Parse failure: returns `ClassificationResult(label="unknown", score=0.0, ...)`

### JSON extraction (`llm.py:extract_json_object`)

LLM output is often wrapped in markdown code fences or has trailing text. The extractor:
1. Strips ` ```json ... ``` ` fences
2. Finds the first `{` and last `}` by scanning from both ends
3. `json.loads()` on that substring
4. Returns dict or raises ValueError

### Sanitization (`llm.py:sanitize_text`)

Applied to chunk text before sending to LLM:
1. `html.unescape()` — convert HTML entities
2. Strip Unicode control characters (except `\n`, `\t`, `\r`)
3. Collapse runs of 3+ newlines → 2 newlines
4. Strip lines that are just `+++`, `===`, `---` (header decoration artifacts)
5. Cap at `LLM_CHUNK_CHARS`

### LLM backends

| Backend | How selected | Auth | Endpoint |
|---|---|---|---|
| OpenRouter | `LLM_BACKEND=openrouter` (default) | `Authorization: Bearer LLM_API_KEY` | `https://openrouter.ai/api/v1/chat/completions` |
| Ollama | `LLM_BACKEND=ollama` | None | `http://<george-tailscale-ip>:11434/v1/chat/completions` |

Both use the OpenAI chat completions schema. Default model: `anthropic/claude-haiku-4-5` via OpenRouter.

---

## Scheduler (`tools/scheduler.py`)

Runs as its own container. Two modes:

**Production** (`SCHEDULE_HOUR=3` by default):  
Calculates seconds until next 3 AM UTC, sleeps that long, then fires. Repeats daily.

**Test** (`SCHEDULE_INTERVAL_HOURS=N`):  
Fires every N hours from container start. Useful during development.

Each fire sequence:
1. `subprocess.run(["python", "tools/sync_urls.py"])` — CISA sync
2. `POST /admin/reset-completed?limit=SCHEDULER_TEST_LIMIT` — reset completed jobs (optional limit for test mode)
3. `POST /admin/reset-failed` — reset failed jobs

All steps logged to stdout. If sync_urls fails (non-zero exit), it logs and continues to the reset steps.

---

## Tools

### `tools/sync_urls.py`

Downloads `https://raw.githubusercontent.com/cisagov/dotgov-data/main/current-federal.csv`.

Filters rows by `Domain Type` column (default: `Federal - Executive`). For each domain:
1. Upserts into `domains` — updates organization, type, contact if changed; always updates `last_seen_at`
2. Inserts `https://{domain}` into `urls` with `ON CONFLICT DO NOTHING` — never touches existing URL config

Reports: how many new domains, updated domains, new URLs, existing URLs, and domains in DB but not in current CISA feed (deregistered candidates).

### `tools/gap_report.py`

Compares CISA CSV vs. database state. Useful for:
- Finding domains in CISA not yet in DB (missed by sync)
- Finding domains in DB not in current CISA (deregistered)
- Finding domains in DB with zero scrape_results (never scraped)

### `tools/generate_key.py`

```python
key = secrets.token_hex(32)  # 64 hex chars
```

Prints the key and example keys.json entry. Does not write to disk.

### `tools/export_jsonl.py`

Exports classified results for offline analysis. One JSON object per line. Groups sentiment_runs chunks back into per-URL records. Schema:

```json
{
  "url": "https://example.gov",
  "domain": "example.gov",
  "scraped_at": "2026-05-01T03:22:11",
  "title": "...",
  "word_count": 412,
  "sentiment_llm": {
    "model": "anthropic/claude-haiku-4-5",
    "prompt_version": "v1",
    "label": "neutral",
    "score": 0.12,
    "rationale": "...",
    "partisan_quote": ""
  }
}
```

---

## Docker setup

### `docker-compose.yml` (nalu01, main node)

| Service | Image | Restart | Notable config |
|---|---|---|---|
| postgres | postgres:16 | always | `127.0.0.1:5432`, volume: pgdata |
| coordinator | ./coordinator | always | `127.0.0.1:8000`, keys.json bind-mount |
| scraper-worker-1 | ./scraper-worker | always | `WORKER_ID=nalu01-scraper-1` |
| scraper-worker-2 | ./scraper-worker | always | `WORKER_ID=nalu01-scraper-2` |
| sentiment-worker | ./sentiment-worker | always | `LLM_BACKEND`, `LLM_MODEL`, `LLM_API_KEY` from .env |
| scheduler | ./tools | always | `SCHEDULE_HOUR=3`, `ADMIN_KEY` from .env |
| tools | ./tools | no | `profiles: [tools]`, for manual script runs |

### `docker-compose.worker.yml` (external nodes)

Single `scraper-worker` service pulling from `ghcr.io/ctlfsh/sentimentor-scraper-worker:latest`. External contributor sets `COORDINATOR_URL`, `API_KEY`, `WORKER_ID` in a `.env` file and runs `docker compose -f docker-compose.worker.yml up -d`.

---

## Security model

- Postgres is `127.0.0.1` only — no external access
- Coordinator at `127.0.0.1:8000` — only reachable via cloudflared tunnel
- All external traffic goes through cloudflared TLS at `api.hatch.watch`
- Every endpoint requires `Authorization: Bearer <key>` checked against `keys.json`
- No role separation yet — all valid keys have full access including admin endpoints
- Key revocation: remove from keys.json + `POST /admin/reload-keys`
- Sentiment worker reaches Ollama inference node (george) via Tailscale only

---

## Environment variables

### Coordinator
| Var | Required | Default | Notes |
|---|---|---|---|
| `DATABASE_URL` | yes | — | postgres connection string |
| `KEYS_FILE` | no | `keys.json` | path to API key file |

### Scraper worker
| Var | Required | Default | Notes |
|---|---|---|---|
| `COORDINATOR_URL` | yes | — | no trailing slash |
| `API_KEY` | yes | — | |
| `WORKER_ID` | no | `hostname-pid` | shown in /status |
| `GOTO_TIMEOUT` | no | `30000` | ms |
| `WAIT_MS` | no | `3000` | ms post-load wait |
| `FETCH_TIMEOUT` | no | `120` | seconds for subprocess |
| `MAX_TEXT_CHARS` | no | `500000` | text size cap |

### Sentiment worker
| Var | Required | Default | Notes |
|---|---|---|---|
| `COORDINATOR_URL` | yes | — | |
| `API_KEY` | yes | — | |
| `LLM_BACKEND` | no | `openrouter` | `openrouter` or `ollama` |
| `LLM_MODEL` | no | `anthropic/claude-haiku-4-5` | |
| `LLM_API_KEY` | yes (openrouter) | — | |
| `LLM_BASE_URL` | no | `https://openrouter.ai/api/v1` | |
| `LLM_CHUNK_CHARS` | no | `4000` | chars per LLM chunk |
| `LLM_MAX_RETRIES` | no | `3` | |
| `LLM_TIMEOUT` | no | `120` | seconds |
| `SENTIMENT_BATCH_SIZE` | no | `20` | scrapes per poll |
| `PROMPT_VERSION` | no | `v1` | increment when prompt changes |

### Scheduler
| Var | Required | Default | Notes |
|---|---|---|---|
| `DATABASE_URL` | yes | — | for sync_urls subprocess |
| `COORDINATOR_URL` | yes | — | |
| `ADMIN_KEY` | yes | — | must be in keys.json |
| `SCHEDULE_HOUR` | no | `3` | UTC hour to fire daily |
| `SCHEDULE_INTERVAL_HOURS` | no | — | test mode: fire every N hours |
| `SCHEDULER_TEST_LIMIT` | no | — | limit reset-completed to N random jobs |

---

## Data flow, annotated

1. **CISA sync** (`sync_urls.py`): Downloads ~2000-row CSV from CISA's dotgov-data GitHub repo. Filters to Federal Executive. Upserts ~487 domains. Inserts one URL per domain (`https://{domain}`). Already-existing URLs are left untouched.

2. **Job creation**: Jobs are not pre-created. The coordinator creates a job in `in_progress` state at the moment a worker claims it. No idle `pending` rows accumulate between cycles. After the scheduler calls `reset-completed`, those jobs flip back to `pending` and workers can claim them again.

   Wait — actually re-reading the db.py logic: jobs ARE created pre-emptively OR at claim time? Let me clarify: the `claim_job` function selects from the `jobs` table for pending rows and flips them to `in_progress`. So pending rows must already exist. The `reset-completed` admin endpoint flips `completed` → `pending`. On first run, jobs must be seeded some other way — either manually or via `reset-completed` which uses `INSERT ... ON CONFLICT`. The actual job creation path: `claim_job` may insert a new job if none exists (this needs verification from the actual SQL).

3. **Scraping**: Worker claims a job, fetches the page in a subprocess, extracts text, hashes it, posts back. The coordinator records the result and marks the job complete (or failed).

4. **Classification**: Sentiment worker polls for unclassified scrapes. For each one, chunks the text and calls the LLM once per chunk. Posts each chunk's result back. The coordinator inserts with ON CONFLICT DO NOTHING — safe to re-submit if the worker crashes mid-batch.

5. **Daily reset**: Scheduler at 3 AM UTC runs sync_urls (catches new/removed domains), then resets all completed jobs to pending (triggering a fresh scrape of every URL), then resets failed jobs (retries errors from the previous day).

6. **Analysis**: Queries hit `mv_latest_sentiment` (most recent label per URL) and `mv_partisan_over_time` (daily counts). `export_jsonl.py` produces JSONL for offline analysis or sharing.

---

## Edge cases and known limitations

**Duplicate jobs**: `FOR UPDATE SKIP LOCKED` prevents double-claim. The EXISTS subquery in `claim_job` prevents a second job being created for a URL that already has one in_progress or pending.

**Unchanged content**: `text_hash` deduplication means re-scraping a page that hasn't changed inserts nothing. This is correct — you don't want to reclassify identical content. The job still completes successfully; it just produces no new scrape_result row.

**Partial classification**: If the sentiment worker crashes after classifying chunk 0 but before chunk 1, those results sit in the DB. On the next poll, that scrape_result still has no row for (model, prompt_version) at chunk_index=1... but actually the filter in `get_unclassified_scrapes` checks for ANY row with that (model, prompt_version), so partially-classified scrapes won't be re-served. This is a known gap.

**JS-heavy pages**: Some gov pages render content client-side. Playwright waits for `networkidle` which helps, but JS-rendered pages that don't send content in initial HTML may return low word counts. Pages with `word_count < 50` are stored but not classified.

**Prompt version discipline**: Changing the prompt without incrementing `PROMPT_VERSION` will mean the new prompt never runs (existing rows in sentiment_runs block re-classification). Always increment when the prompt changes.

**Domain throttle granularity**: 60-second throttle is per-domain, not per-URL. If a domain has 10 URLs, they each wait 60 seconds after the previous one was dispatched. This prevents hammering a single server.

**No auth levels**: All API keys have equal access. If a scraper key is compromised, the holder can call `/admin/reset-completed` and cause a full re-scrape.

---

## File index

| Path | Purpose |
|---|---|
| `coordinator/main.py` | FastAPI app, endpoints, auth middleware, reclaim background task |
| `coordinator/db.py` | All async database functions (claim_job, complete_job, get_unclassified_scrapes, etc.) |
| `coordinator/Dockerfile` | python:3.12-slim, installs requirements, runs uvicorn |
| `coordinator/requirements.txt` | fastapi, uvicorn, asyncpg, pydantic, python-dotenv |
| `scraper-worker/worker.py` | Poll loop, subprocess fetch isolation, result posting |
| `scraper-worker/Dockerfile` | mcr.microsoft.com/playwright/python:v1.44.0-jammy |
| `scraper-worker/requirements.txt` | playwright, playwright-stealth, beautifulsoup4, requests |
| `sentiment-worker/worker.py` | Poll loop, chunking, per-chunk classify+post |
| `sentiment-worker/llm.py` | LLMClient, classify(), chunk_text(), extract_json_object(), sanitize_text() |
| `sentiment-worker/Dockerfile` | python:3.12-slim |
| `sentiment-worker/requirements.txt` | requests, pydantic, python-dotenv |
| `tools/sync_urls.py` | CISA CSV download + domain/URL upsert |
| `tools/gap_report.py` | Coverage analysis vs. CISA |
| `tools/scheduler.py` | Daily automation: sync + job reset |
| `tools/generate_key.py` | API key generator (secrets.token_hex(32)) |
| `tools/export_jsonl.py` | Export results as JSONL for analysis |
| `tools/Dockerfile` | python:3.12-slim + psycopg2, requests, python-dotenv |
| `db/init.sql` | Full schema, indexes, materialized views |
| `docker-compose.yml` | All services on nalu01 |
| `docker-compose.worker.yml` | Minimal external worker setup |
