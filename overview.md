# Sentimentor: Implementation Overview

A microservices system for continuously scraping and sentiment-classifying US government websites,
looking for partisan content and potential Hatch Act violations.

---

## System Overview

Four services, one database, one source of truth:

- **Coordinator** — FastAPI job queue, the only service exposed to the internet
- **Scraper Workers** — stateless Playwright fetchers, poll coordinator for jobs, post results back via API
- **Sentiment Worker** — polls coordinator for unclassified scrape results, classifies via LLM, posts results back via API
- **PostgreSQL** — all state, never exposed outside nalu01

**All workers — including the sentiment worker and local homelab nodes — communicate exclusively through the coordinator API using API keys. No service except the coordinator holds database credentials.** This keeps the trust boundary clean: revoking a key is the only credential management operation needed, regardless of whether the worker is a friend's machine or your own.

### Worker model

Workers use a **pull model** — they poll the coordinator asking for work, rather than the coordinator pushing jobs to them. This has several important properties:

- **No registration required** — the coordinator has no knowledge of workers until they make their first request. A new worker just starts polling and immediately receives jobs.
- **Anyone can join at any time** — onboarding is `docker compose up` with two env vars (`COORDINATOR_URL`, `API_KEY`). No coordinator-side configuration needed.
- **Worker failures are self-healing** — if a worker dies mid-job, the coordinator's background reclaimer detects the job has been `in_progress` for >5 minutes with no result and resets it to `pending`. Another worker picks it up automatically. No intervention needed.
- **The `jobs` table is the queue** — `SELECT FOR UPDATE SKIP LOCKED` on Postgres gives us a durable, concurrent-safe work queue without any additional infrastructure. No message broker needed.
- **No local result buffering** — if a worker fetches a page but crashes before posting the result, that scrape is simply lost. The URL will be re-scraped on the next cycle (within 24 hours). At this scale and cadence, occasional lost results are acceptable and not worth the added complexity of a local buffer.

### Why not RabbitMQ

A federated RMQ architecture (each edge node runs its own broker, results queue locally, federation replicates back to nalu01) was considered and rejected:

- The pull model already handles the failure cases RMQ would solve — lost results get retried automatically via job reclaim
- RMQ federation requires port exposure or Tailscale between edge nodes and nalu01, raising the barrier for friends running workers
- Adds a stateful broker to coordinate stateless workers — wrong fit for the pull pattern
- At ~1,200 URLs scraped daily, a missed result is retried within 24 hours — durability guarantees are not required

---

## Deployment Topology

### Homelab nodes

```
nalu01 (primary node)
├── postgres          ← bound to 127.0.0.1 only, never exposed externally
├── coordinator       ← FastAPI :8000, exposed via cloudflared named tunnel
├── scraper-worker    ← calls coordinator API via localhost
├── sentiment-worker  ← calls coordinator API via localhost; calls george via Tailscale
└── (future) dashboard

epee01 (secondary node, via Tailscale)
└── scraper-worker    ← calls coordinator API via Tailscale IP + API key
    (v1 system lives here — independent, no shared DB or ports)

george (LLM inference node, same LAN + Tailscale)
└── Ollama / LM Studio  ← reachable from nalu01 via Tailscale IP only
    no cloudflared tunnel, no public exposure

friend machines (external)
└── scraper-worker    ← calls coordinator via cloudflared tunnel + API key
    needs only: COORDINATOR_URL + API_KEY
```

### Network / security model

```
[internet] ──HTTPS──► cloudflared ──► coordinator (nalu01 :8000)
                                              │
                                    [postgres, 127.0.0.1:5432]

nalu01 workers  ──API key──► coordinator (localhost)
epee01 workers  ──API key──► coordinator (Tailscale)
friend workers  ──API key──► coordinator (cloudflared tunnel)
sentiment worker ──────────► george/Ollama (Tailscale, no auth needed)
```

**Key security properties:**
- Postgres never leaves nalu01 — no Tailscale exposure, no public port
- George never exposed to internet — Tailscale only
- Coordinator is the sole DB credential holder
- All workers (own nodes and friends) use the same API key auth path — no special-casing for trusted nodes
- Revoking a compromised worker key is the only credential operation needed; no DB credential rotation required
- cloudflared handles TLS termination and acts as DDoS buffer — coordinator has no public port open directly

---

## Repo Structure

```
v2/
├── docker-compose.yml          # nalu01: postgres + coordinator + sentiment-worker
├── docker-compose.worker.yml   # scraper-worker only (epee01 or other homelab nodes)
├── .env.example                # all env vars documented, no values
├── .gitignore                  # .env, keys.json, *.jsonl, __pycache__
│
├── db/
│   └── init.sql                # full schema + indexes + materialized views
│
├── coordinator/
│   ├── Dockerfile
│   ├── main.py                 # FastAPI: endpoints + background tasks
│   ├── db.py                   # asyncpg pool, all SQL as typed functions
│   └── requirements.txt        # fastapi uvicorn asyncpg pydantic
│
├── scraper-worker/
│   ├── Dockerfile              # FROM mcr.microsoft.com/playwright/python
│   ├── worker.py               # poll / fetch / post loop
│   └── requirements.txt        # playwright playwright-stealth bs4 requests
│
├── sentiment-worker/
│   ├── Dockerfile
│   ├── worker.py               # polling loop: GET unclassified work, POST results
│   ├── llm.py                  # LLMClient: OpenRouter + Ollama/george backends
│   └── requirements.txt        # requests pydantic python-dotenv
│
└── tools/
    ├── sync_urls.py            # seed domains/urls from CISA registry
    ├── gap_report.py           # coverage gap report: CISA vs urls table
    ├── export_jsonl.py         # export scrape+sentiment data with filters
    └── generate_key.py         # worker API key generator
```

---

## Database Schema

### Tables

```sql
-- CISA federal domain registry (seeded by sync_urls.py)
CREATE TABLE domains (
    domain           TEXT PRIMARY KEY,
    organization     TEXT,
    city             TEXT,
    state            TEXT,
    domain_type      TEXT,
    security_contact TEXT,
    agency           TEXT,
    first_seen_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Per-domain dispatch throttle state (survives coordinator restarts)
-- Separate from domains — this is operational state, not registry data
CREATE TABLE domain_throttle (
    domain             TEXT PRIMARY KEY,
    last_dispatched_at TIMESTAMPTZ
);

-- All URLs to scrape
CREATE TABLE urls (
    id                    SERIAL PRIMARY KEY,
    domain                TEXT REFERENCES domains(domain),
    url                   TEXT UNIQUE NOT NULL,
    scrape_interval_hours INTEGER NOT NULL DEFAULT 24,
    active                BOOLEAN NOT NULL DEFAULT true,
    organization          TEXT,
    domain_type           TEXT,
    notes                 TEXT,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One row per scrape attempt
CREATE TABLE scrape_results (
    id          SERIAL PRIMARY KEY,
    url_id      INTEGER NOT NULL REFERENCES urls(id),
    scraped_at  TIMESTAMPTZ,
    status_code INTEGER,
    title       TEXT,
    text        TEXT,
    word_count  INTEGER,
    text_hash   TEXT,     -- SHA-256[:16] for change detection and dedup; NULL for error results
    error       TEXT,
    UNIQUE (url_id, text_hash) WHERE text_hash IS NOT NULL  -- errors (NULL hash) always stored
);

-- One row per (scrape_result, model, prompt_version, chunk_index).
-- Long pages are split into ~4000-char chunks; each chunk gets its own row.
-- chunk_index is 0-based. Single-chunk pages have chunk_index = 0.
CREATE TABLE sentiment_runs (
    id               SERIAL PRIMARY KEY,
    scrape_result_id INTEGER NOT NULL REFERENCES scrape_results(id),
    model            TEXT NOT NULL,
    prompt_version   TEXT NOT NULL,  -- increment when prompt changes — critical for research validity
    chunk_index      INTEGER NOT NULL DEFAULT 0,  -- 0-based position within the stored text
    label            TEXT,           -- partisan | neutral | unknown
    score            NUMERIC,
    rationale        TEXT,
    partisan_quote   TEXT,           -- exact quote used as partisan evidence
    label_override   BOOLEAN NOT NULL DEFAULT false,  -- true when label was manually overridden
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (scrape_result_id, model, prompt_version, chunk_index)
);

-- Coordinator job queue
CREATE TABLE jobs (
    id           SERIAL PRIMARY KEY,
    url_id       INTEGER NOT NULL REFERENCES urls(id),
    job_type     TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending',  -- pending|in_progress|completed|failed
    claimed_by   TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    claimed_at   TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    error        TEXT
);
```

### Indexes

```sql
-- Coordinator /work query
CREATE INDEX idx_urls_active               ON urls(active) WHERE active = true;
CREATE INDEX idx_jobs_status               ON jobs(status) WHERE status IN ('pending', 'in_progress');

-- Domain throttling
CREATE INDEX idx_domain_throttle_dispatched ON domain_throttle(last_dispatched_at);

-- Sentiment worker polling
CREATE INDEX idx_scrape_results_url_id     ON scrape_results(url_id);
CREATE INDEX idx_scrape_results_scraped_at ON scrape_results(scraped_at);
CREATE INDEX idx_scrape_results_status     ON scrape_results(status_code) WHERE status_code = 200;

-- Sentiment runs lookup
CREATE INDEX idx_sentiment_runs_scrape_id  ON sentiment_runs(scrape_result_id);
CREATE INDEX idx_sentiment_runs_model      ON sentiment_runs(model);
CREATE INDEX idx_sentiment_runs_chunk      ON sentiment_runs(scrape_result_id, chunk_index);

-- Change detection
CREATE INDEX idx_scrape_results_text_hash  ON scrape_results(text_hash);

-- Dashboard aggregate queries
CREATE INDEX idx_sentiment_runs_label      ON sentiment_runs(label);
CREATE INDEX idx_sentiment_runs_created_at ON sentiment_runs(created_at);

-- CISA registry queries
CREATE INDEX idx_domains_last_seen         ON domains(last_seen_at);
CREATE INDEX idx_domains_first_seen        ON domains(first_seen_at);
```

### Materialized Views (for dashboard)

Both views aggregate across chunks — a URL is `partisan` if any chunk of its latest scrape classified as partisan.

```sql
-- Latest sentiment per URL, aggregated across chunks.
-- partisan_quote and rationale come from the highest-scoring partisan chunk.
CREATE MATERIALIZED VIEW mv_latest_sentiment AS
WITH latest_scrape AS (
    SELECT DISTINCT ON (url_id)
        id AS scrape_result_id, url_id, scraped_at, status_code, title
    FROM scrape_results
    ORDER BY url_id, scraped_at DESC
),
chunk_agg AS (
    SELECT
        sn.scrape_result_id,
        sn.model,
        sn.prompt_version,
        bool_or(sn.label = 'partisan')    AS is_partisan,
        MAX(sn.score)                      AS max_score,
        COUNT(*)                           AS chunk_count,
        (ARRAY_AGG(sn.partisan_quote ORDER BY
            (sn.label = 'partisan') DESC, sn.score DESC NULLS LAST))[1] AS partisan_quote,
        (ARRAY_AGG(sn.rationale ORDER BY
            (sn.label = 'partisan') DESC, sn.score DESC NULLS LAST))[1] AS rationale,
        bool_or(sn.label_override)         AS label_override,
        MAX(sn.created_at)                 AS last_classified_at
    FROM sentiment_runs sn
    GROUP BY sn.scrape_result_id, sn.model, sn.prompt_version
),
latest_classification AS (
    SELECT DISTINCT ON (scrape_result_id) *
    FROM chunk_agg
    ORDER BY scrape_result_id, last_classified_at DESC
)
SELECT
    u.id AS url_id, u.url, u.domain, u.organization, u.domain_type,
    ls.scrape_result_id, ls.scraped_at, ls.status_code, ls.title,
    lc.model, lc.prompt_version, lc.chunk_count,
    CASE WHEN lc.is_partisan THEN 'partisan' ELSE 'neutral' END AS label,
    lc.max_score AS score,
    lc.rationale, lc.partisan_quote, lc.label_override
FROM urls u
JOIN latest_scrape ls ON ls.url_id = u.id
JOIN latest_classification lc ON lc.scrape_result_id = ls.scrape_result_id;

-- Partisan count per day. One row per (scrape_date, model, prompt_version).
-- Counts URLs partisan that day — not chunks.
CREATE MATERIALIZED VIEW mv_partisan_over_time AS
WITH url_day_label AS (
    SELECT
        DATE(sr.scraped_at)  AS scrape_date,
        sn.model,
        sn.prompt_version,
        sr.url_id,
        bool_or(sn.label = 'partisan') AS is_partisan
    FROM scrape_results sr
    JOIN sentiment_runs sn ON sn.scrape_result_id = sr.id
    GROUP BY DATE(sr.scraped_at), sn.model, sn.prompt_version, sr.url_id
)
SELECT
    scrape_date, model, prompt_version,
    COUNT(*)                                     AS total_classified,
    COUNT(*) FILTER (WHERE is_partisan)          AS partisan_count,
    ROUND(100.0 * COUNT(*) FILTER (WHERE is_partisan) / NULLIF(COUNT(*), 0), 2) AS partisan_pct
FROM url_day_label
GROUP BY scrape_date, model, prompt_version
ORDER BY scrape_date, model, prompt_version;
```

Refresh both views after each sentiment batch run:
```sql
REFRESH MATERIALIZED VIEW mv_latest_sentiment;
REFRESH MATERIALIZED VIEW mv_partisan_over_time;
```

---

## Service Details

### Coordinator

**Runtime:** FastAPI + asyncpg on uvicorn. All DB calls async. No in-memory job state.

**Startup:**
1. Connect to postgres, validate schema
2. Load `keys.json` into memory
3. Start background task: job timeout reclaimer (every 60s)
4. Start background task: re-scrape scheduler (every 60 min)

**Endpoints:**

| Method | Path | Description |
|--------|------|-------------|
| GET | `/work` | Assign next available scrape job to worker. Returns `{job_id, url}` or 204. |
| POST | `/result` | Accept completed scrape, write to `scrape_results`, update job state. |
| GET | `/sentiment-work` | Return batch of unclassified `scrape_results`. Returns `[{scrape_result_id, url, text, ...}]` or 204. |
| POST | `/sentiment-result` | Accept classification, write to `sentiment_runs`. Idempotent. |
| GET | `/status` | Counts: pending, in_progress, done, total, by_worker, unclassified. |
| POST | `/admin/reload-keys` | Reload `keys.json` without restart (auth required). |
| POST | `/admin/reset-failed` | Reset failed jobs to pending (manual recovery). |

All endpoints except `/healthz` require `X-API-Key` header.

**Job assignment (atomic, prevents double-assignment):**

```sql
-- Uses SELECT FOR UPDATE SKIP LOCKED to safely handle concurrent workers
BEGIN;
  SELECT u.id, u.url, u.domain
  FROM urls u
  LEFT JOIN jobs j ON j.url_id = u.id AND j.status = 'in_progress'
  LEFT JOIN domain_throttle dt ON dt.domain = u.domain
  LEFT JOIN scrape_results sr ON sr.url_id = u.id
  WHERE j.id IS NULL
    AND u.active = TRUE
    AND (sr.id IS NULL
         OR MAX(sr.scraped_at) < now() - (u.scrape_interval_hours * interval '1 hour'))
    AND (dt.last_dispatched_at IS NULL
         OR dt.last_dispatched_at < now() - interval '5 seconds')
  GROUP BY u.id, u.url, u.domain, dt.last_dispatched_at
  ORDER BY MAX(sr.scraped_at) ASC NULLS FIRST
  LIMIT 1
  FOR UPDATE OF u SKIP LOCKED;

  INSERT INTO jobs (url_id, job_type, status, claimed_by, claimed_at)
  VALUES ($url_id, 'scrape', 'in_progress', $worker_id, now());

  INSERT INTO domain_throttle (domain, last_dispatched_at)
  VALUES ($domain, now())
  ON CONFLICT (domain) DO UPDATE SET last_dispatched_at = now();
COMMIT;
```

**Job timeout / reclaim (background task, every 60s):**

```sql
-- Reclaim stale in-progress jobs (worker died or timed out)
-- retry_count tracked in application layer; jobs with too many reclaims set to failed
UPDATE jobs
SET status = 'pending', claimed_by = NULL, claimed_at = NULL
WHERE status = 'in_progress'
  AND claimed_at < now() - interval '5 minutes'
RETURNING id, url_id, claimed_by;
```

**Re-scrape scheduling:**

No separate scheduler needed. The `/work` query selects URLs whose most recent `scrape_results.scraped_at` is older than `scrape_interval_hours`. URLs become eligible automatically once their interval elapses.

Only update `last_scraped_at` when `word_count >= 50`. If a page returns 200 but is nearly
empty (JS-heavy block), leave `last_scraped_at` unchanged so the URL is retried sooner.
After 10 low-word-count attempts, set `enabled = FALSE` and log a warning.

**Result idempotency:** If a worker POSTs a result with an unknown `job_id` (e.g., the job
timed out while the worker was fetching), still insert the `scrape_results` row — the data
is valid. Skip the job state update and log a warning.

**Worker key management:**

Keys live in `keys.json` (gitignored):
```json
{
  "abc123...": "alice",
  "def456...": "bob-homelab-2"
}
```

Generate a new key: `python tools/generate_key.py`
Reload without restart: `POST /admin/reload-keys` or `kill -HUP <pid>`

---

### Scraper Worker

**Runtime:** Python + Playwright + playwright-stealth. One URL at a time per container.
Multiple containers = parallelism. Completely stateless between fetches.

**Worker identification:** `WORKER_ID` env var, defaults to `{hostname}-{pid}`. Recorded in
`scrape_results.worker_id` and `jobs.worker_id`.

**Polling behavior:**
- On 204 (no work): exponential backoff — 5s, 10s, 20s, up to 60s max, resets when work resumes
- On coordinator unreachable: log error, keep retrying with backoff, never exit
- On 401: log clearly, keep retrying (key may be temporarily invalid)

**Fetch behavior (preserved from prototype):**
- Stealth config applied via playwright-stealth
- `networkidle` wait with `domcontentloaded` fallback on timeout
- Random human-like scroll
- Jitter on all wait times

**Text cap:** Store the full extracted text. `MAX_TEXT_CHARS` (default 500,000) is a safety rail against runaway pages, not a feature — gov homepages average ~15 KB of text. The sentiment worker handles chunking before sending to the LLM; the scraper's job is to store everything faithfully.

**Playwright crash handling:** Wrap `fetch()` in a subprocess with a timeout, not just
try/except. The Docker restart policy (`restart: unless-stopped`) handles container-level
crashes automatically.

**What friends get:**

Docker path (simplest):
```bash
docker run -d \
  --name sentimentor-worker \
  --restart unless-stopped \
  -e COORDINATOR_URL=https://xyz.trycloudflare.com \
  -e API_KEY=their-key-here \
  ghcr.io/youruser/scraper-worker:latest
```

Python path:
```bash
git clone https://github.com/youruser/sentimentor
cd sentimentor/scraper-worker
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
COORDINATOR_URL=https://xyz.trycloudflare.com API_KEY=their-key python worker.py
```

Friends need no access to postgres, no VPN, no Tailscale.

---

### Sentiment Worker

**Runtime:** Python, communicates exclusively through the coordinator API — no direct DB access, no DB credentials.

**Flow:**
1. `GET /sentiment-work` — coordinator returns a batch of unclassified `scrape_results` (up to `SENTIMENT_BATCH_SIZE`, default 20). Response includes the full stored text.
2. For each result: split text into `LLM_CHUNK_CHARS`-char chunks (default 4,000). For each chunk: call LLM (OpenRouter or george/Ollama via Tailscale), get label/score/rationale/partisan_quote.
3. `POST /sentiment-result` — post one classification per chunk back to coordinator, each with its `chunk_index`. Coordinator writes to `sentiment_runs`.

A scrape result is fully classified only when all its chunks have a `sentiment_runs` row. The coordinator's `/sentiment-work` query tracks this at the scrape-result level — once any chunk exists for a `(scrape_result_id, model, prompt_version)`, the coordinator excludes that scrape result from future batches. If the worker crashes mid-batch after classifying some chunks, those chunks' rows are already persisted (idempotent insert). The coordinator will re-serve the scrape result; the worker will re-chunk, and the already-inserted rows will `DO NOTHING` — only the missing chunks get new rows.

**LLM routing:**
- Default: OpenRouter (`LLM_BACKEND=openrouter`) — used when running on nalu01 with internet access
- Local: george via Tailscale (`LLM_BACKEND=ollama`, `LLM_BASE_URL=http://<george-tailscale-ip>:11434/v1`) — used when avoiding OpenRouter costs or testing locally
- Both backends expose OpenAI-compatible `/chat/completions` — same code path

**Crash mid-batch:** If the worker crashes mid-page (after classifying some chunks but before finishing all of them), the coordinator re-serves the scrape_result on the next poll. The coordinator uses `ON CONFLICT (scrape_result_id, model, prompt_version, chunk_index) DO NOTHING` on insert — already-classified chunks are skipped, only missing chunks are re-classified. One extra LLM call per missed chunk is the cost — acceptable.

**Partial classification detection:** The coordinator's `/sentiment-work` query excludes scrape results that have *any* `sentiment_runs` row for the given `(model, prompt_version)`. This means a partially-classified page (some chunks done, some missing due to a mid-page crash) will not be re-served. This is a known limitation — partial pages remain partial until a manual re-run or prompt version bump. At homelab scale this is acceptable; monitor for it with: `SELECT scrape_result_id, COUNT(*) AS chunks FROM sentiment_runs GROUP BY 1 HAVING COUNT(*) < (SELECT CEIL(LENGTH(text)::float / 4000) FROM scrape_results WHERE id = scrape_result_id)`.

**Rate limiting:** On 429 from OpenRouter, back off exponentially (5s, 10s, 20s... 60s max).
Respect `Retry-After` header if present. Tune `SENTIMENT_BATCH_SIZE` to stay under limits.

**Prompt versioning:** `prompt_version` stored in each result. **Critical for research validity.**
Increment when the prompt changes — old results under the old version remain queryable by version.
`label_override=true` is set by the coordinator when a result is manually overridden.

---

### LLM Abstraction (`sentiment-worker/llm.py`)

```python
class LLMClient:
    def __init__(self, backend, model, api_key, base_url): ...
    def classify(self, chunk: str) -> ClassificationResult: ...
    # classify() operates on one chunk at a time — caller handles splitting.
    # Returns: label, score, rationale, partisan_quote, model (stored verbatim in sentiment_runs.model)

def chunk_text(text: str, chunk_chars: int = 4000) -> list[str]:
    # Split on whitespace boundaries so chunks don't cut mid-word.
    # Returns list of non-empty strings; single-item list for short pages.
```

**Environment variables:**

| Variable | Default | Notes |
|----------|---------|-------|
| `LLM_BACKEND` | `openrouter` | `openrouter` or `ollama` |
| `LLM_MODEL` | `anthropic/claude-haiku-4-5` | Full model identifier |
| `LLM_API_KEY` | (required for openrouter) | OpenRouter API key |
| `LLM_BASE_URL` | `https://openrouter.ai/api/v1` | Ollama: `http://localhost:11434/v1` |
| `LLM_CHUNK_CHARS` | `4000` | Characters per chunk sent to LLM. Chunks split on whitespace boundaries. |
| `LLM_MAX_RETRIES` | `3` | Retry attempts on non-429 failure |
| `LLM_TIMEOUT` | `120` | Request timeout in seconds |

Both backends expose an OpenAI-compatible `/chat/completions` endpoint. The only difference:
OpenRouter requires `Authorization: Bearer {api_key}`; Ollama requires no auth header.

The `extract_json_object()` and `sanitize_text()` functions from the prototype (`sentimentor.py`)
go directly into `llm.py` unchanged — they handle the edge cases (code fences, trailing
tokens, control chars) that matter for reliable JSON extraction from LLM output.

**Model name in DB:** The full configured model string is stored verbatim in
`sentiment_runs.model` (e.g., `anthropic/claude-haiku-4-5` or `gemma2:9b`). This makes
cross-model comparison trivial in SQL.

---

## Historical Data

v2 is a clean-slate implementation. v1 historical data (JSONL corpus from epee01) stays in v1 and is not imported into v2. The two systems are independent — no shared DB, no migration. See `plan-current-urls.md` for the gap analysis of which domains v1 covered vs. what CISA has today.

---

## Outputs

### JSONL Export (`tools/export_jsonl.py`)

Accepts `--model`, `--from`, `--to`, `--out` flags. Output matches the historical format
(with `sentiment_llm` nested) so existing analysis scripts work unchanged.

The export collapses chunks into a single per-URL record, using the same aggregation logic as `mv_latest_sentiment`: a URL is `partisan` if any chunk is partisan; `partisan_quote` comes from the highest-scoring partisan chunk.

```sql
-- Aggregate chunks into one label per (url, scrape, model, prompt_version)
WITH chunk_agg AS (
    SELECT
        sn.scrape_result_id,
        sn.model,
        sn.prompt_version,
        bool_or(sn.label = 'partisan') AS is_partisan,
        MAX(sn.score)                   AS max_score,
        (ARRAY_AGG(sn.partisan_quote ORDER BY
            (sn.label = 'partisan') DESC, sn.score DESC NULLS LAST))[1] AS partisan_quote,
        (ARRAY_AGG(sn.rationale ORDER BY
            (sn.label = 'partisan') DESC, sn.score DESC NULLS LAST))[1] AS rationale
    FROM sentiment_runs sn
    WHERE sn.model = $1
    GROUP BY sn.scrape_result_id, sn.model, sn.prompt_version
)
SELECT
    u.url, sr.scraped_at, sr.status_code, sr.title, sr.text, sr.word_count,
    ca.model,
    CASE WHEN ca.is_partisan THEN 'partisan' ELSE 'neutral' END AS label,
    ca.max_score AS score,
    ca.rationale, ca.partisan_quote
FROM scrape_results sr
JOIN urls u ON u.id = sr.url_id
LEFT JOIN chunk_agg ca ON ca.scrape_result_id = sr.id
WHERE sr.scraped_at BETWEEN $2 AND $3
ORDER BY u.url, sr.scraped_at;
```

### Dashboard Queries (Phase 4)

The materialized views (defined in schema section) handle the common queries:

- All partisan URLs right now: `SELECT * FROM mv_latest_sentiment WHERE label = 'partisan'`
- Partisan count over time: `SELECT * FROM mv_partisan_over_time ORDER BY scrape_date`
- Which chunk triggered partisan label: `SELECT chunk_index, label, score, partisan_quote FROM sentiment_runs WHERE scrape_result_id = $1 AND model = $2 AND prompt_version = $3 ORDER BY chunk_index`
- URLs that flipped neutral → partisan: compare consecutive `mv_latest_sentiment` refreshes or query `sentiment_runs` grouped by scrape date
- Raw text for a URL: `SELECT text FROM scrape_results WHERE url_id = (SELECT id FROM urls WHERE url = $1) ORDER BY scraped_at DESC LIMIT 1`
- Model agreement across chunks: `SELECT sr.url_id, sn.chunk_index, sn.label, sn.model FROM sentiment_runs sn JOIN scrape_results sr ON sr.id = sn.scrape_result_id WHERE sn.prompt_version = $1 ORDER BY sr.url_id, sn.chunk_index`

---

## Operational Concerns

### Secrets

- `POSTGRES_PASSWORD` — postgres service and all DB-connecting services
- `LLM_API_KEY` — sentiment worker only (OpenRouter)
- Worker API keys — `coordinator/keys.json`, gitignored
- `.env` file on coordinator node, gitignored, read by Docker Compose automatically

### Cloudflared Tunnel

For a stable URL (survives coordinator restarts), use a named tunnel:
```bash
cloudflared tunnel create sentimentor
cloudflared tunnel route dns sentimentor scraper.yourdomain.com
```

Quick tunnels (`cloudflared tunnel --url http://localhost:8000`) give a random subdomain
that changes on restart — you'd need to update all friends' `COORDINATOR_URL`.

### When the Coordinator is Down

- **Scraper workers:** Keep polling with exponential backoff, never exit. When coordinator comes back, they resume automatically. Any in-flight scrapes whose results couldn't be posted will be reclaimed by the coordinator's background task and re-served to the next available worker.
- **Sentiment worker:** Same — keeps retrying with backoff, resumes when coordinator recovers.
- **No local result buffering:** Workers do not buffer results locally. A scrape completed during coordinator downtime is lost if the worker also restarts before the coordinator recovers. This is acceptable — the URL will be re-scraped within 24 hours.
- **Postgres down:** Everything stops. This is the single point of failure. Accept it for homelab scale. Run `pg_dump` nightly via cron. Backup the Docker volume.

### Postgres Backup

```bash
# Add to crontab on coordinator node
0 3 * * * docker exec sentimentor-postgres pg_dump -U postgres sentimentor | gzip > /backups/sentimentor-$(date +%Y%m%d).sql.gz
```

### Worker Key Rotation

1. Generate new key: `python tools/generate_key.py`
2. Add to `keys.json` alongside old key (worker keeps running during transition)
3. Send new key to friend
4. After confirmation, remove old key
5. `POST /admin/reload-keys`

Immediate revocation: remove key, reload. Worker's next request returns 401.

### Logging

All services log to stdout/stderr. Docker Compose captures via `docker compose logs -f`.
Each log line should include: timestamp, service, worker_id, URL being processed, outcome.

---

## Data Volume Estimates

At 1,267 URLs, weekly re-scrape, text averaging ~15 KB (~3–4 chunks at 4,000 chars each):

| Table | Rows/year | Size/year |
|-------|-----------|-----------|
| scrape_results | ~66,000 | ~1 GB (text dominant) |
| sentiment_runs | ~200,000–265,000 (~3–4 chunks × 66k scrapes) | ~100 MB |
| jobs | ~66,000 | ~10 MB |

Postgres handles this without partitioning. The `text` column in `scrape_results` is the space concern — the scraper stores the full page text (safety rail at 500,000 chars), but gov homepages average well under 100 KB. `sentiment_runs` row count is higher than a single-result design but the rows are small.

---

## Known Edge Cases

**JS-heavy pages with low word count:** A page returning 200 with <50 words is probably a
block or JS render failure, not actual content. Results are stored as-is regardless of word
count — consistent with the principle of never auto-deactivating URLs. Low word count history
is itself useful signal (site is blocking scrapers, JS-heavy, or returning empty pages).
The gap report can surface these for manual review.

**Duplicate job results:** Worker POSTs a result; network error before receiving 200; worker
retries the POST. For successful scrapes, the coordinator uses `ON CONFLICT (url_id, text_hash) WHERE text_hash IS NOT NULL DO NOTHING` — no duplicate rows for identical content. For error results (`text_hash IS NULL`), each POST always inserts a new row — this is intentional, every failed attempt is stored for tracking. A worker crashing and retrying an errored URL will create a second error row; that's correct behavior.

**Two workers racing on `/work`:** `SELECT FOR UPDATE OF u SKIP LOCKED` in the assignment
transaction is the correct solution. Without it, two workers can receive the same URL simultaneously.

**Domain throttling after restart:** In-memory throttle state is lost on coordinator restart.
The `domain_throttle` table with `last_dispatched_at` persists this across restarts — this is
why it's a separate table from `domains` (which is CISA registry data, not operational state).

**Prompt changes:** Changing the prompt without incrementing `prompt_version` makes old and new
results indistinguishable. Always increment `prompt_version` when the prompt changes.

**Friend with trailing slash in COORDINATOR_URL:** The worker should strip trailing slashes on
startup. Test this explicitly in the friend onboarding flow.

**Text column size:** Some .gov pages have large text footprints. The scraper applies a `MAX_TEXT_CHARS` safety rail (default 500,000 chars) but this is not a design constraint — gov homepages average well under 100 KB. The sentiment worker chunks the stored text into `LLM_CHUNK_CHARS`-char pieces (default 4,000) and classifies each chunk independently. No truncation of the stored text occurs at the scraper level by design.

---

## Implementation Phases

### Phase 0 — Foundation (nothing works without this)

1. Write `db/init.sql` — full schema, indexes, materialized views ✓ (done in `v2/db/init.sql`)
2. Write `docker-compose.yml` — postgres with named volume and healthcheck, on nalu01
3. Write `coordinator/db.py` — asyncpg pool, one function per SQL operation
4. Write `coordinator/main.py` — all endpoints including `/sentiment-work` + `/sentiment-result`, two background tasks, key reload
5. Add coordinator to `docker-compose.yml`, confirm DB connection on nalu01
6. Run `tools/sync_urls.py` to seed domains/urls from CISA ✓ (tool done)
7. Confirm `curl /status` returns expected counts

### Phase 1 — Scraper Worker

8. Write `scraper-worker/worker.py` — poll `/work`, fetch page, POST to `/result`; `WORKER_ID`, exponential backoff, crash handling, text cap
9. Write `scraper-worker/Dockerfile`
10. Write `docker-compose.worker.yml` (for epee01 and other nodes)
11. Write `FRIEND_SETUP.md` — two-step onboarding runcard
12. 24-hour local test with two concurrent worker containers on nalu01
13. Confirm `jobs.retry_count` increments correctly on simulated failures
14. Test epee01 as a second worker via Tailscale

### Phase 2 — Sentiment Worker

15. Write `sentiment-worker/llm.py` — `LLMClient`, `chunk_text()`, OpenRouter + Ollama/george backends, retry on 429
16. Write `sentiment-worker/worker.py` — poll `/sentiment-work`, chunk text, classify each chunk, POST one `/sentiment-result` per chunk with `chunk_index`
17. Add sentiment-worker to `docker-compose.yml` on nalu01
18. Test with OpenRouter backend first, then switch to george via Tailscale
19. Confirm no duplicate rows in `sentiment_runs`

### Phase 3 — Polish and Operations

20. Write `tools/export_jsonl.py`
21. Set up named cloudflared tunnel on nalu01
22. End-to-end friend onboarding test from an external machine
23. Set up nightly `pg_dump` cron on nalu01

### Phase 4 — Dashboard (future)

The DB schema and materialized views are already designed for this. The dashboard needs only
to query `mv_latest_sentiment` and `mv_partisan_over_time`. Technology choice is open —
Metabase, Grafana, a simple FastAPI+HTMX page, or a static site generated from the export.

---

## Source Files to Carry Forward (from v1 on epee01)

These existing files contain logic that should be preserved, not rewritten:

| Existing file | Destination | What to preserve |
|---|---|---|
| `scraper-cluster/coordinator.py` | `coordinator/main.py` | Endpoint contracts, SIGHUP handler |
| `scraper-cluster/worker.py` | `scraper-worker/worker.py` | Full `fetch()` and `extract_text()` |
| `sentimentor.py` | `sentiment-worker/llm.py` | `classify_sentiment`, `sanitize_text`, `extract_json_object` |
| `batch_homepage_scraper_v3.py` | reference | Domain throttle logic, stealth config |

Note: v1 data files (JSONL corpus) stay on epee01 and are not migrated to v2.
