# Phase 0: Foundation
**Goal:** A running Postgres + coordinator on nalu01, seeded with CISA URLs, accepting API key auth, with all endpoints working. Nothing else needs to exist yet — no scraper, no sentiment worker. Phase 0 is done when `curl /status` returns real counts.

---

## What exists already

- `db/init.sql` — complete schema, indexes, materialized views ✓
- `tools/sync_urls.py` — CISA seeder ✓
- `tools/gap_report.py` — coverage report ✓
- `.env.example` ✓
- v1 `scraper-cluster/coordinator.py` — reference for auth pattern, SIGHUP handler, endpoint contracts

---

## Step 1: `docker-compose.yml`

**File:** `v2/docker-compose.yml`

Three services for Phase 0: `postgres`, `coordinator`, and `tools` (one-shot helper for seeding). Sentiment worker added in Phase 2.

```yaml
services:
  postgres:
    image: postgres:16
    restart: unless-stopped
    environment:
      POSTGRES_DB: sentimentor
      POSTGRES_USER: sentimentor
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
    volumes:
      - postgres_data:/var/lib/postgresql/data
      - ./db/init.sql:/docker-entrypoint-initdb.d/init.sql
    ports:
      - "127.0.0.1:5432:5432"   # localhost only — never exposed externally
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U sentimentor -d sentimentor"]
      interval: 10s
      timeout: 5s
      retries: 5
    logging:
      driver: json-file
      options:
        max-size: "50m"
        max-file: "3"

  coordinator:
    build: ./coordinator
    restart: unless-stopped
    depends_on:
      postgres:
        condition: service_healthy
    environment:
      DATABASE_URL: postgresql://sentimentor:${POSTGRES_PASSWORD}@postgres:5432/sentimentor
      KEYS_FILE: /app/keys.json
    volumes:
      - ./coordinator/keys.json:/app/keys.json:ro
    ports:
      - "127.0.0.1:8000:8000"   # localhost only — cloudflared or Tailscale connect here
    logging:
      driver: json-file
      options:
        max-size: "50m"
        max-file: "3"

  tools:
    build: ./tools
    profiles: ["tools"]
    depends_on:
      postgres:
        condition: service_healthy
    environment:
      DATABASE_URL: postgresql://sentimentor:${POSTGRES_PASSWORD}@postgres:5432/sentimentor
    volumes:
      - ./tools:/app/tools
    working_dir: /app

volumes:
  postgres_data:
```

**Key decisions:**
- `ports: 127.0.0.1:5432:5432` — Postgres never reachable from outside nalu01, not even Tailscale
- `ports: 127.0.0.1:8000:8000` — coordinator also localhost-only; cloudflared connects to it locally
- `./db/init.sql` mounted into `docker-entrypoint-initdb.d/` — Postgres runs it automatically on first start
- `depends_on: condition: service_healthy` — coordinator waits for Postgres to be ready before starting
- Named volume `postgres_data` — data survives container rebuilds
- `tools` service uses `profiles: ["tools"]` — only runs when explicitly invoked, never on `docker compose up`; portable to any node without a local Python environment; built from `tools/Dockerfile` which installs `psycopg2-binary`, `requests`, `python-dotenv`; no `entrypoint`/`command` set — caller provides the full command
- Log rotation on all long-running services — `json-file` driver with 50 MB max, 3 files (150 MB max total per service)

**`.env` file (create on nalu01, never committed):**
```
POSTGRES_PASSWORD=<strong random password>
```

---

## Step 2: `tools/Dockerfile`

```dockerfile
FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir psycopg2-binary requests python-dotenv
COPY . .
```

No `CMD` or `ENTRYPOINT` — the caller supplies the full command via `docker compose run`.

---

## Step 3: `coordinator/requirements.txt`

```
fastapi==0.115.0
uvicorn[standard]==0.30.0
asyncpg==0.29.0
pydantic==2.7.0
python-dotenv==1.0.1
```

Pinned versions for reproducibility. `uvicorn[standard]` includes `uvloop` and `httptools` for performance.

---

## Step 4: `coordinator/Dockerfile`

```dockerfile
FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
```

**Key decisions:**
- `python:3.12-slim` — small image, no unnecessary system packages
- No `--reload` in CMD — that's for development only, not production
- `COPY . .` after pip install — layer caching means requirements only reinstall when requirements.txt changes

---

## Step 5: `coordinator/db.py`

Single module: asyncpg connection pool + one typed function per SQL operation. No raw SQL anywhere in `main.py` — all queries live here.

**Pool setup:**
```python
import asyncpg
import os

_pool: asyncpg.Pool | None = None

async def get_pool() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        _pool = await asyncpg.create_pool(
            os.environ["DATABASE_URL"],
            min_size=2,
            max_size=10,
        )
    return _pool

async def close_pool():
    global _pool
    if _pool:
        await _pool.close()
        _pool = None
```

**Job types:** `'scrape'` (Phase 0+), `'reprocess'` (re-run sentiment on existing scrape), `'manual'` (operator-injected one-off). All jobs created by `/work` in Phase 0 use `job_type = 'scrape'`.

**Functions to implement — scrape job path:**

```python
async def claim_job(pool, worker_name: str) -> dict | None:
    """Atomically claim the next available scrape job. Returns {job_id, url} or None.

    Eligible URL criteria (all must be true):
      1. urls.active = true
      2. No existing job for this url_id with status 'pending' or 'in_progress'
      3. No scrape_results row for this url_id, OR most recent scraped_at is older
         than urls.scrape_interval_hours hours
      4. Domain not throttled: no domain_throttle row with
         last_dispatched_at > now() - interval '60 seconds'

    On claim: INSERTs job row (job_type='scrape', status='in_progress',
    claimed_by=worker_name, claimed_at=now()), UPSERTs domain_throttle.
    All in one transaction with SELECT FOR UPDATE OF u SKIP LOCKED.
    """

async def complete_job(pool, job_id: int, status_code: int, title: str,
                       text: str, word_count: int, text_hash: str, error: str | None,
                       scraped_at: datetime) -> int:
    """Insert scrape_result, mark job completed. Returns scrape_result_id.
    Looks up url_id internally from job_id (single transaction).
    Uses ON CONFLICT (url_id, text_hash) DO NOTHING for dedup.
    Job rows are never deleted — always marked completed. If job was reclaimed
    and reassigned, result is still inserted and a warning is logged."""

async def fail_job(pool, job_id: int, error: str):
    """Mark job failed with error message. Job row is never deleted."""

async def reclaim_timed_out_jobs(pool) -> int:
    """Reset jobs where status='in_progress' AND claimed_at < now() - interval '5 minutes'
    back to 'pending'. Returns count reclaimed."""
```

**Functions to implement — sentiment path:**

```python
async def get_unclassified_scrapes(pool, model: str, prompt_version: str,
                                   batch_size: int = 20) -> list[dict]:
    """Return scrape_results with status_code=200 and word_count>=50 that have no
    sentiment_run for (model, prompt_version). Ordered by scraped_at ASC."""

async def insert_sentiment_run(pool, scrape_result_id: int, model: str,
                                prompt_version: str, label: str, score: float,
                                rationale: str, partisan_quote: str | None,
                                label_override: bool = False) -> bool:
    """Insert sentiment_run. ON CONFLICT DO NOTHING. Returns True if inserted, False if duplicate."""
```

**Functions to implement — status / admin:**

```python
async def get_status(pool) -> dict:
    """Return counts: pending jobs, in_progress jobs, completed jobs, failed jobs,
    total urls, active urls, total scrape_results, unclassified scrape_results,
    by_worker = completed job count per claimed_by value."""

async def reset_failed_jobs(pool) -> int:
    """Reset all failed jobs to pending. Returns count reset."""
```

**Key decisions:**
- All functions take `pool` as first arg — makes them easily testable without FastAPI
- `asyncpg` returns `Record` objects — convert to `dict` at the DB layer, not in `main.py`
- No ORM — raw SQL via asyncpg is fast, explicit, and easy to debug
- Pool size `min=2, max=10` — more than enough for homelab scale

---

## Step 6: `coordinator/main.py`

FastAPI app. All business logic delegated to `db.py`. Thin HTTP layer only.

**Startup / shutdown:**
```python
@asynccontextmanager
async def lifespan(app: FastAPI):
    # startup
    pool = await db.get_pool()
    app.state.pool = pool
    reload_keys()
    asyncio.create_task(reclaim_loop())
    yield
    # shutdown
    await db.close_pool()

app = FastAPI(lifespan=lifespan)
```

**Auth dependency (carried forward from v1):**
```python
async def require_api_key(request: Request) -> str:
    key = request.headers.get("X-API-Key", "")
    name = api_keys.get(key)
    if not name:
        raise HTTPException(status_code=401, detail="Invalid or missing API key")
    return name
```

**Key management (carried forward from v1):**
```python
KEYS_FILE = Path(os.environ.get("KEYS_FILE", "/app/keys.json"))
api_keys: dict[str, str] = {}

def reload_keys(*_):
    global api_keys
    if KEYS_FILE.exists():
        api_keys = json.loads(KEYS_FILE.read_text())
    else:
        api_keys = {}

signal.signal(signal.SIGHUP, reload_keys)
```

**Background task — job reclaimer (every 60s):**
```python
async def reclaim_loop():
    while True:
        await asyncio.sleep(60)
        n = await db.reclaim_timed_out_jobs(app.state.pool)
        if n:
            log.warning("Reclaimed %d timed-out jobs", n)
```

**Endpoints — request/response models:**

`GET /healthz` — no auth, returns `{"ok": true}`. Used by Docker healthcheck and monitoring.

`GET /work` — returns job or 204:
```python
# Response
{"job_id": 42, "url": "https://commerce.gov"}
```

`POST /result` — accepts completed scrape:
```python
class ScrapeResult(BaseModel):
    job_id: int
    status_code: int
    title: str | None = None
    text: str | None = None
    word_count: int = 0
    text_hash: str
    scraped_at: datetime
    error: str | None = None
```
- Job rows are never deleted, so `job_id` is always resolvable. If job was reclaimed and reassigned while the worker was scraping, insert `scrape_results` normally and log a warning — the `ON CONFLICT DO NOTHING` handles the duplicate case.
- Low word count results are stored as-is — no special handling, no deactivation
- Returns `{"ok": true, "scrape_result_id": 123}`

`GET /sentiment-work` — returns batch of unclassified scrapes or 204:
```python
# Query params
model: str           # e.g. "anthropic/claude-haiku-4-5"
prompt_version: str  # e.g. "v1"
batch_size: int = 20

# Response
[{
    "scrape_result_id": 456,
    "url": "https://commerce.gov",
    "title": "...",
    "text": "...",   # already capped at 50k chars by scraper
    "scraped_at": "2026-05-01T12:00:00Z"
}]
```

`POST /sentiment-result` — accepts one classification:
```python
class SentimentResult(BaseModel):
    scrape_result_id: int
    model: str
    prompt_version: str
    label: str           # "partisan" | "neutral" | "unknown"
    score: float
    rationale: str
    partisan_quote: str | None = None
    label_override: bool = False
```
- Idempotent via `ON CONFLICT DO NOTHING`
- Returns `{"ok": true, "inserted": true/false}`

`GET /status` — returns system health counts:
```python
{
    "jobs": {"pending": 0, "in_progress": 0, "completed": 0, "failed": 0},
    "urls": {"total": 1195, "active": 1195},
    "scrape_results": {"total": 0},
    "sentiment_runs": {"total": 0, "unclassified": 0},
    "by_worker": {"nalu01-scraper": 42}
}
```

`POST /admin/reload-keys` — reloads `keys.json`, returns new key count:
```python
{"ok": true, "key_count": 3}
```

`POST /admin/reset-failed` — resets failed jobs to pending:
```python
{"ok": true, "reset_count": 5}
```

**Key decisions:**
- No `/ingest` endpoint — URLs come from `sync_urls.py` directly into DB, not via API
- `SIGHUP` reloads keys (same as v1) — `POST /admin/reload-keys` is a convenience wrapper for the same operation
- All error responses use FastAPI's `HTTPException` — consistent JSON error format
- Log every request at INFO level: timestamp, worker_id, endpoint, outcome

---

## Step 7: `tools/generate_key.py`

Simple script, run once per worker:
```python
import secrets, json, sys
key = secrets.token_hex(32)
name = sys.argv[1] if len(sys.argv) > 1 else input("Worker name: ")
print(f"\nKey for '{name}':\n{key}\n")
print(f'Add to keys.json: "{key}": "{name}"')
```

Usage: `python3 tools/generate_key.py nalu01-scraper`

---

## Step 8: `coordinator/keys.json` (on nalu01 only, never committed)

```json
{
  "<generated-key>": "nalu01-scraper",
  "<generated-key>": "nalu01-sentiment"
}
```

Generate before first run. File is mounted read-only into the coordinator container.
`.gitignore` must include `coordinator/keys.json`.

---

## Step 9: `.gitignore`

```
.env
coordinator/keys.json
*.jsonl
__pycache__/
*.pyc
.venv/
```

---

## Step 10: Deployment on nalu01

Order of operations:

```bash
# 1. Clone repo on nalu01
git clone <repo> ~/sentimentor && cd ~/sentimentor/v2

# 2. Create .env
cp .env.example .env
# edit .env — set POSTGRES_PASSWORD to a strong random value

# 3. Create keys.json (requires python3 on the host — standard on Ubuntu 20.04+)
echo '{}' > coordinator/keys.json
python3 tools/generate_key.py nalu01-scraper    # add output to keys.json
python3 tools/generate_key.py nalu01-sentiment  # add output to keys.json

# 4. Start Postgres first, let it initialize
docker compose up -d postgres
docker compose logs -f postgres   # wait for "database system is ready to accept connections"

# 5. Start coordinator
docker compose up -d coordinator
docker compose logs -f coordinator   # watch for startup errors

# 6. Smoke test
curl -s http://localhost:8000/healthz
curl -s -H "X-API-Key: <your-key>" http://localhost:8000/status

# 7. Seed URLs from CISA (runs inside Docker — no local Python needed)
docker compose run --rm tools python3 tools/sync_urls.py --dry-run   # verify counts first
docker compose run --rm tools python3 tools/sync_urls.py             # seed domains + urls

# 8. Verify
curl -s -H "X-API-Key: <your-key>" http://localhost:8000/status
# Should show urls.total ~1195, urls.active ~1195, jobs.pending 0
# Jobs are created on-demand by /work — the jobs table is empty until the first /work request
```

**Note on schema changes post-deploy:** `docker-entrypoint-initdb.d/` only runs when the Postgres data volume is empty (first start). If `init.sql` changes after initial deployment, the running DB will not pick up changes automatically. While there is no production data, reset with `docker compose down -v && docker compose up`. Once real data exists, schema changes require a manual migration — there is no automatic upgrade path.

---

## Step 11: Verify checklist

- [ ] `docker compose ps` — both services `Up (healthy)`
- [ ] `curl /healthz` → `{"ok": true}`
- [ ] `curl /status` (with key) → shows `urls.total ~1195`, `urls.active ~1195`, `jobs.pending 0` (jobs are on-demand — table is empty until first `/work` request)
- [ ] `curl /work` (with key) → returns a job `{job_id, url}`; now `jobs.in_progress 1`
- [ ] `curl /work` again immediately → same domain is throttled (different domain returned)
- [ ] Wait 6 minutes, `curl /work` — reclaimer has reset the in-progress job back to pending
- [ ] `POST /result` with a fake payload → accepted, appears in `scrape_results`
- [ ] `GET /sentiment-work` → 204 (nothing classified yet, correct)
- [ ] `POST /admin/reload-keys` → `{"ok": true, "key_count": N}` — this is the primary key reload method; SIGHUP is a secondary option
- [ ] `docker compose logs coordinator` — no errors, requests logged at INFO level

---

## Resolved decisions for Phase 0

**Q1: Should `jobs` be pre-populated at sync time, or created on-demand by `/work`?**
**Resolved: on-demand.** `/work` queries `urls` directly for eligible URLs and creates the job atomically in the same transaction. No pre-population step, no separate scheduler. Re-scrape scheduling works automatically — a URL becomes eligible again once `scrape_interval_hours` elapses since its last `scrape_results` row. Pre-population would require re-running sync or a separate cron to create new jobs after each completed scrape cycle.

**Q2: How many concurrent `/work` requests can the coordinator handle safely?**
**Resolved: not a concern at homelab scale.** `SELECT FOR UPDATE OF u SKIP LOCKED` makes concurrent requests safe — each worker gets a different URL or 204. The asyncpg pool (max 10 connections) is the practical limit. With 2-3 workers this is irrelevant.

**Q3: What is the `text_hash` computed from?**
**Resolved:** `sha256(text or '')[:16]` — first 16 hex chars of SHA-256 of the page text. Scraper worker computes it before POSTing. `UNIQUE(url_id, text_hash)` on `scrape_results` means re-scraping an unchanged page produces no new row — natural dedup with no extra logic.

**Q4: Should `/work` return the `domain` to the scraper worker?**
**Resolved: no.** Worker only needs `job_id` and `url`. Keep the response minimal.

**Q5: Should workers buffer results locally (SQLite) in case the coordinator is down?**
**Resolved: no.** A lost result means the URL gets re-scraped within 24 hours — acceptable at this cadence. Local buffering adds complexity (another file to manage, drain logic on startup) without meaningful benefit. The pull model already handles failures gracefully via job reclaim.

**Q6: Should RabbitMQ be used for work dispatch or result submission?**
**Resolved: no.** The `jobs` table with `SELECT FOR UPDATE SKIP LOCKED` is already a durable concurrent-safe queue. RMQ federation would require port exposure between edge nodes and nalu01, raising the onboarding barrier. The pull model handles all the failure cases RMQ would solve. See `overview.md` for full rationale.

---

## Resolved decisions (Q7–Q15)

**Q7: Where does `keys.json` live long-term, and how does it get onto nalu01?**
**Resolved: keep it manual.** Create on nalu01, never commit. Copy to another node for safekeeping — manual but easy for getting started. Document the key rotation process so re-keying workers after a machine loss is straightforward.

**Q8: What happens when `init.sql` changes after Postgres has already initialized?**
**Resolved: documented in Step 9.** `docker-entrypoint-initdb.d/` only runs on first start (empty volume). While there is no production data, reset with `docker compose down -v && docker compose up`. Once real data exists, schema changes require a manual migration — there is no automatic upgrade path.

**Q9: `sync_urls.py` in Step 9 is run outside Docker — what Python environment?**
**Resolved: use the `tools` Docker service.** Added a `tools` service to `docker-compose.yml` (profile-gated, so it never starts on `docker compose up`). Run with `docker compose run --rm tools python tools/sync_urls.py`. No local Python needed — portable to any node.

**Q10: The verify checklist said "~1195 pending jobs" but jobs are created on-demand.**
**Resolved: fixed in Step 9 and verify checklist.** Correct post-seed state is `urls.total ~1195`, `jobs.pending 0`. Jobs are created by `/work` on first request.

**Q11: The `complete_job` function signature included `url_id` but `/result` payload doesn't.**
**Resolved: `complete_job` takes `job_id` only and looks up `url_id` internally in a single transaction.** Keeps `main.py` thin. Already reflected in Step 4 function spec.

**Q12: Low word count tracking — how does "10 consecutive times" get tracked?**
**Resolved: don't auto-deactivate.** Low word count results are stored as-is; the gap report can surface them for manual review. `complete_job` has no deactivation logic.

**Q13: `SIGHUP` signal handling inside a Docker container.**
**Resolved: `POST /admin/reload-keys` is the documented primary method.** SIGHUP is a secondary option (`docker compose kill -s HUP coordinator`) but reliability depends on uvicorn's signal forwarding. Verify checklist updated to use the HTTP endpoint.

**Q14: `docker-compose.yml` has no resource limits.**
**Resolved: Phase 3 polish item.** Set `mem_limit` on containers once baseline usage is known from Phase 1/2 operation.

**Q15: No log rotation configured.**
**Resolved: added to `docker-compose.yml` in Step 1.** Both `postgres` and `coordinator` services now have `logging: driver: json-file, max-size: 50m, max-file: 3` (150 MB max per service).

---

## Resolved decisions (Q16–Q27)

**Q16: `tools` service had no dependencies installed.**
**Resolved:** Added `tools/Dockerfile` (Step 2) that installs `psycopg2-binary`, `requests`, `python-dotenv`. `tools` service now uses `build: ./tools`. `DATABASE_URL` format (`postgresql://...`) is compatible with both psycopg2 and asyncpg.

**Q17: `claim_job` return value included unused `url_id` and `domain` fields.**
**Resolved:** `claim_job` returns `{job_id, url}` only — matches the `/work` response exactly, no dead fields.

**Q18: `jobs.job_type` was `NOT NULL` with no default and not mentioned in the plan.**
**Resolved:** Defined in Step 5. Job types: `'scrape'` (Phase 0+ scrape jobs created by `/work`), `'reprocess'` (re-run sentiment on existing scrape result), `'manual'` (operator-injected one-off). All Phase 0 jobs use `job_type = 'scrape'`.

**Q19: `claim_job` parameter named `worker_id` but DB column is `claimed_by`.**
**Resolved:** Parameter renamed to `worker_name` throughout. It is the human-readable name from `keys.json` (e.g. `"nalu01-scraper"`), stored in `jobs.claimed_by`.

**Q20: Domain throttling logic was entirely unspecified.**
**Resolved:** 60-second throttle window. Check and upsert happen inside the same transaction as the job claim. Spec documented in `claim_job` docstring in Step 5.

**Q21: "Eligible URL" for the `/work` query was never defined.**
**Resolved:** Eligibility criteria documented in `claim_job` docstring in Step 5: `active=true`, no pending/in-progress job for this url, last scrape older than `scrape_interval_hours`, domain not throttled within 60 seconds.

**Q22 + Q23: `complete_job` couldn't insert a `scrape_results` row when `job_id` not found — `url_id NOT NULL`.**
**Resolved:** Job rows are never deleted — always marked `completed` or `failed`. Reclaimer resets `in_progress` → `pending`, never deletes. Any `job_id` a worker holds will always resolve to a row. The "job not found" special case is removed from the `POST /result` spec.

**Q24: `by_worker` semantics were unspecified.**
**Resolved:** `by_worker` = completed job count per `claimed_by` value. Attribution goes to whoever last held and completed the job. Documented in `get_status` docstring in Step 5.

**Q25: `reclaim_timed_out_jobs` timeout column was unconfirmed.**
**Resolved:** Condition is `status = 'in_progress' AND claimed_at < now() - interval '5 minutes'`. Documented in `reclaim_timed_out_jobs` docstring in Step 5.

**Q26: `tools` service `entrypoint`/`command` conflicted with Step 10 invocation.**
**Resolved:** Removed `entrypoint` and `command` from `tools` service. Caller provides the full command: `docker compose run --rm tools python3 tools/sync_urls.py`.

**Q27: Step 10 used bare `python` on the host for `generate_key.py`.**
**Resolved:** Updated to `python3` throughout. `generate_key.py` runs on the host (no DB needed); Step 10 notes it requires `python3` (standard on Ubuntu 20.04+).

---

## Todo list

### Infrastructure files (Steps 1–4)

- [x] **0.1** — Create `v2/docker-compose.yml`
  - [x] `postgres` service: image, env, volumes (data + init.sql), port binding, healthcheck, log rotation
  - [x] `coordinator` service: build, depends_on healthy postgres, env, keys.json volume mount, port binding, log rotation
  - [x] `tools` service: build, profile-gated, depends_on healthy postgres, env, tools volume mount, no entrypoint/command
  - [x] Named volume `postgres_data`
- [x] **0.2** — Create `v2/tools/Dockerfile`
  - [x] `FROM python:3.12-slim`, `WORKDIR /app`
  - [x] `RUN pip install --no-cache-dir psycopg2-binary requests python-dotenv`
  - [x] `COPY . .` (no CMD or ENTRYPOINT)
- [x] **0.3** — Create `v2/.gitignore`
  - [x] Entries: `.env`, `coordinator/keys.json`, `*.jsonl`, `__pycache__/`, `*.pyc`, `.venv/`
- [x] **0.4** — Create `v2/coordinator/requirements.txt`
  - [x] Pin: `fastapi==0.115.0`, `uvicorn[standard]==0.30.0`, `asyncpg==0.29.0`, `pydantic==2.7.0`, `python-dotenv==1.0.1`
- [x] **0.5** — Create `v2/coordinator/Dockerfile`
  - [x] `FROM python:3.12-slim`, `WORKDIR /app`
  - [x] `COPY requirements.txt .` then `RUN pip install --no-cache-dir -r requirements.txt`
  - [x] `COPY . .`
  - [x] `CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]`

### coordinator/db.py (Step 5)

- [x] **0.6** — Create `v2/coordinator/db.py`
  - [x] Pool setup: `get_pool()` with `min_size=2, max_size=10`, `close_pool()`
  - [x] `claim_job(pool, worker_name)` → `{job_id, url} | None`
    - [x] Eligibility filter: `active=true`, no pending/in-progress job for url, scrape interval elapsed (or never scraped), domain not throttled within 60s
    - [x] Single transaction: `SELECT FOR UPDATE OF u SKIP LOCKED`, INSERT job (`job_type='scrape'`, `status='in_progress'`, `claimed_by=worker_name`, `claimed_at=now()`), UPSERT `domain_throttle`
  - [x] `complete_job(pool, job_id, status_code, title, text, word_count, text_hash, error, scraped_at)` → `int`
    - [x] Look up `url_id` from `job_id` internally (single transaction)
    - [x] INSERT into `scrape_results` with `ON CONFLICT (url_id, text_hash) DO NOTHING`
    - [x] Mark job `completed`
    - [x] Log warning if job was already reclaimed/reassigned
    - [x] Return `scrape_result_id`
  - [x] `fail_job(pool, job_id, error)` — mark job `failed`, store error, never delete row
  - [x] `reclaim_timed_out_jobs(pool)` → `int` — reset `status='in_progress'` rows where `claimed_at < now() - interval '5 minutes'` back to `'pending'`, return count
  - [x] `get_unclassified_scrapes(pool, model, prompt_version, batch_size=20)` → `list[dict]` — `status_code=200`, `word_count>=50`, no existing `sentiment_run` for `(model, prompt_version)`, ordered by `scraped_at ASC`
  - [x] `insert_sentiment_run(pool, scrape_result_id, model, prompt_version, label, score, rationale, partisan_quote, label_override)` → `bool` — `ON CONFLICT DO NOTHING`, return True if inserted
  - [x] `get_status(pool)` → `dict` — counts for jobs (pending/in_progress/completed/failed), urls (total/active), scrape_results (total), sentiment_runs (total/unclassified), by_worker (completed count per `claimed_by`)
  - [x] `reset_failed_jobs(pool)` → `int` — reset all `failed` jobs to `pending`, return count
  - [x] All functions convert asyncpg `Record` → `dict` before returning

### coordinator/main.py (Step 6)

- [x] **0.7** — Create `v2/coordinator/main.py`
  - [x] Imports: fastapi, asynccontextmanager, asyncio, signal, json, logging, os, pathlib
  - [x] Key management: `KEYS_FILE` from env, `api_keys` dict, `reload_keys(*_)` reads file, `signal.signal(SIGHUP, reload_keys)`
  - [x] `require_api_key` dependency: reads `X-API-Key` header, looks up in `api_keys`, raises 401 if missing/invalid, returns worker name
  - [x] `lifespan`: startup (get pool, store on `app.state`, call `reload_keys()`, start `reclaim_loop` task), shutdown (close pool)
  - [x] `reclaim_loop()`: `asyncio.sleep(60)` loop, calls `db.reclaim_timed_out_jobs`, logs warning if count > 0
  - [x] `GET /healthz` — no auth, returns `{"ok": true}`
  - [x] `GET /work` — requires auth, calls `claim_job(pool, worker_name)`, returns `{job_id, url}` or 204
  - [x] `POST /result` — requires auth, `ScrapeResult` model (`job_id`, `status_code`, `title`, `text`, `word_count`, `text_hash`, `scraped_at`, `error`), calls `complete_job`, returns `{"ok": true, "scrape_result_id": N}`
  - [x] `GET /sentiment-work` — requires auth, query params `model`, `prompt_version`, `batch_size=20`, calls `get_unclassified_scrapes`, returns list or 204
  - [x] `POST /sentiment-result` — requires auth, `SentimentResult` model (`scrape_result_id`, `model`, `prompt_version`, `label`, `score`, `rationale`, `partisan_quote`, `label_override`), calls `insert_sentiment_run`, returns `{"ok": true, "inserted": bool}`
  - [x] `GET /status` — requires auth, calls `get_status`, returns full status dict
  - [x] `POST /admin/reload-keys` — requires auth, calls `reload_keys()`, returns `{"ok": true, "key_count": N}`
  - [x] `POST /admin/reset-failed` — requires auth, calls `reset_failed_jobs`, returns `{"ok": true, "reset_count": N}`
  - [x] Request logging middleware or per-endpoint: log timestamp, worker name, endpoint, outcome at INFO level

### Tools (Steps 7–9)

- [x] **0.8** — Create `v2/tools/generate_key.py`
  - [x] Generate `secrets.token_hex(32)`
  - [x] Accept worker name as `sys.argv[1]` or prompt
  - [x] Print key and instruction to add to `keys.json`
- [x] **0.9** — Create `v2/.env.example` (updated to include `POSTGRES_PASSWORD=changeme`)

### Deployment on nalu01 (Step 10)

- [ ] **0.10** — Clone repo on nalu01 and `cd` into `v2/`
- [ ] **0.11** — Create `.env` from `.env.example`, set strong random `POSTGRES_PASSWORD`
- [ ] **0.12** — Create `coordinator/keys.json`: run `python3 tools/generate_key.py nalu01-scraper`, run `python3 tools/generate_key.py nalu01-sentiment`, populate the file
- [ ] **0.13** — `docker compose up -d postgres`, watch logs until "ready to accept connections"
- [ ] **0.14** — `docker compose up -d coordinator`, watch logs for startup errors
- [ ] **0.15** — Smoke test: `curl /healthz` returns `{"ok": true}`, `curl /status` (with key) returns valid JSON
- [ ] **0.16** — Seed URLs: `docker compose run --rm tools python3 tools/sync_urls.py --dry-run` (verify counts), then `docker compose run --rm tools python3 tools/sync_urls.py`

### Verify checklist (Step 11)

- [ ] **0.17** — `docker compose ps` — both `postgres` and `coordinator` show `Up (healthy)`
- [ ] **0.18** — `curl /healthz` → `{"ok": true}`
- [ ] **0.19** — `curl /status` (with key) → `urls.total ~1195`, `urls.active ~1195`, `jobs.pending 0`
- [ ] **0.20** — `curl /work` (with key) → returns `{job_id, url}`; `jobs.in_progress` becomes 1
- [ ] **0.21** — `curl /work` immediately again → different domain returned (throttle working)
- [ ] **0.22** — Wait 6 minutes, `curl /work` → reclaimer has reset in-progress job back to pending
- [ ] **0.23** — `POST /result` with a fake payload → 200, row appears in `scrape_results`
- [ ] **0.24** — `GET /sentiment-work` → 204 (no classified scrapes yet, correct)
- [ ] **0.25** — `POST /admin/reload-keys` → `{"ok": true, "key_count": N}`
- [ ] **0.26** — `docker compose logs coordinator` — no errors, all requests logged at INFO level
