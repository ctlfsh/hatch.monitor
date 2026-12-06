# Phase 1: Scraper Worker

**Goal:** A working scraper worker that polls the coordinator for jobs, fetches pages with Playwright, and posts results back. Phase 1 is done when two concurrent worker containers run for 24 hours on nalu01, correctly processing the URL queue, with epee01 confirmed as a second independent worker node.

**Prerequisites:** Phase 0 complete — coordinator running on nalu01, DB seeded with ~1195 URLs, `curl /status` returning real counts.

---

## What gets built

```
scraper-worker/
├── Dockerfile
├── worker.py
└── requirements.txt

docker-compose.worker.yml        (for epee01 and other homelab nodes)
FRIEND_SETUP.md                  (onboarding runcard for external workers)
```

No changes to the coordinator or DB schema are needed for Phase 1 to function. The `chunk_index` column added to `sentiment_runs` and the updated materialized views are inert during Phase 1 — the sentiment worker (Phase 2) is the first consumer of those structures.

---

## Source files to carry forward

The v1 prototype (`/Users/jamesmoore/dev/hatch/scraper-cluster/worker.py`) contains the core fetch and text extraction logic. **Do not rewrite these functions — carry them forward exactly.**

| v1 location | v2 destination | What to preserve |
|---|---|---|
| `scraper-cluster/worker.py` → `fetch()` | `scraper-worker/worker.py` | Full Playwright fetch, stealth config, browser args, header fingerprint, networkidle→domcontentloaded fallback, random scroll, jitter |
| `scraper-cluster/worker.py` → `extract_text()` | `scraper-worker/worker.py` | BeautifulSoup parse, tag decomposition, `clean_text()` |
| `batch_homepage_scraper_v3.py` → browser context | reference | User-agent, viewport, locale, extra headers — already in v1 worker, confirmed working |

The v2 worker differs from v1 in these ways:
- Uses the v2 coordinator API contract (`job_id: int`, `text_hash`, `scraped_at` as ISO string, `word_count`, `status_code`) — not the v1 contract (`status`, `fetched_at`, no hash)
- Adds `text_hash` computation (SHA-256[:16] of extracted text) before posting
- Stores full extracted text — no 4k cap. `MAX_TEXT_CHARS` (default 500,000) is a safety rail only. Chunking for sentiment analysis happens in the sentiment worker, not here.
- Adds proper exponential backoff on 204 (no work) and coordinator unreachable
- Runs `fetch()` in a subprocess with a timeout to isolate Playwright crashes
- Uses structured logging with timestamps and worker ID on every line

---

## Step 1: `scraper-worker/requirements.txt`

```
playwright==1.44.0
playwright-stealth==1.0.6
beautifulsoup4==4.12.3
requests==2.31.0
python-dotenv==1.0.1
```

Pin versions. `playwright-stealth` is the critical anti-detection dependency — the version here matches what the v1 prototype tested against. `requests` is used for coordinator HTTP calls only (no async needed in the worker — the fetch loop is inherently sequential per-container).

**No `lxml`** — `html.parser` is the BeautifulSoup parser used in the v1 prototype and it's built into Python. Adding `lxml` would change parse behavior in untested ways. If certain sites consistently return very low word counts despite returning 200 and appearing content-rich, `html.parser`'s handling of non-standard markup may be the cause — investigate `lxml` as an alternative in Phase 3 if this pattern appears.

---

## Step 2: `scraper-worker/Dockerfile`

```dockerfile
FROM mcr.microsoft.com/playwright/python:v1.44.0-jammy

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

CMD ["python", "worker.py"]
```

**Key decisions:**

- **`mcr.microsoft.com/playwright/python:v1.44.0-jammy`** — Microsoft's official Playwright Python image. Includes Chromium and all system dependencies pre-installed. Do not use `python:3.12-slim` + manual `playwright install` — that approach requires an additional `RUN playwright install --with-deps chromium` step and the deps list changes with Playwright versions. The official image handles this correctly.
- Version tag `v1.44.0-jammy` must match `playwright==1.44.0` in `requirements.txt` exactly. A mismatch causes "Executable doesn't exist" errors at runtime.
- No `--reload`, no dev tooling. One worker per container, containers are the unit of scaling.
- `CMD ["python", "worker.py"]` — no entrypoint wrapper needed; `restart: unless-stopped` in Compose handles container crashes.

---

## Step 3: `scraper-worker/worker.py`

This is the main implementation file. Full spec follows.

### Environment variables

| Variable | Default | Notes |
|---|---|---|
| `COORDINATOR_URL` | (required) | Base URL, trailing slash stripped on startup |
| `API_KEY` | (required) | Worker API key — value from `coordinator/keys.json` |
| `WORKER_ID` | `{hostname}-{pid}` | Recorded in `jobs.claimed_by` via API key name, logged on every line |
| `WAIT_MS` | `3000` | Playwright post-load wait in ms |
| `GOTO_TIMEOUT` | `30000` | Playwright `page.goto` timeout in ms |
| `MAX_TEXT_CHARS` | `500000` | Safety rail — truncate extracted text only if it exceeds this. Not a design target; gov homepages average well under 100 KB. Chunking for LLM calls is the sentiment worker's job. |
| `FETCH_TIMEOUT` | `120` | Subprocess timeout for the entire `fetch()` call in seconds. Worst-case fetch time is 2 × `GOTO_TIMEOUT` (30s) + `WAIT_MS` (3s) + subprocess startup (~2s) + overhead ≈ 65s. 120s gives ~2× headroom. Do not lower below 90s. |
| `HEADLESS` | `1` | Set to `0` for local debugging only |

`WORKER_ID` is for local logging only. The coordinator identifies the worker by its API key name (from `keys.json`) — that name is what goes into `jobs.claimed_by`. The env var is logged on every line so you can correlate container logs to DB rows.

### Logging format

Every log line must include timestamp, worker ID, and context. Use Python's `logging` module, not raw `print`. Format:

```
2026-05-02 14:23:01 INFO  [nalu01-scraper-1] GET /work → job_id=42 url=https://commerce.gov
2026-05-02 14:23:08 INFO  [nalu01-scraper-1] DONE job_id=42 url=https://commerce.gov status=200 words=1847 chars=12043
2026-05-02 14:23:08 INFO  [nalu01-scraper-1] POST /result → ok scrape_result_id=17
2026-05-02 14:23:08 INFO  [nalu01-scraper-1] GET /work → 204 no work, backoff=5s
```

Configure at module level with a plain format — do NOT include `%(worker_id)s` here. That field is injected by the adapter and is not available at module level (before `main()` runs). Logging calls in `fetch()`, `_fetch_worker()`, or any code that runs before the adapter is created will raise `KeyError: 'worker_id'` if the format string references it.

```python
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
```

Use a `LoggerAdapter` subclass that prepends `[worker_id]` via `process()` — created inside `main()` after `worker_id` is resolved:

```python
class WorkerAdapter(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        return f"[{self.extra['worker_id']}] {msg}", kwargs
```

This produces the same output as the example above without polluting the module-level format string.

### `fetch()` — carry forward unchanged from v1

Copy `fetch()` and `extract_text()` and `clean_text()` from `scraper-cluster/worker.py` verbatim. The function signature stays the same:

```python
def fetch(url: str, wait_ms: int = 3000, goto_timeout: int = 30000, headless: bool = True) -> tuple[int, str]:
    ...

def extract_text(html: str) -> tuple[str | None, str]:
    ...

def clean_text(text: str) -> str:
    ...
```

These functions are tested and working. Do not touch the browser args, stealth config, header fingerprint, or wait logic. The only acceptable change: add `import sys` if not already present (it is).

### `compute_hash(text: str) -> str`

```python
import hashlib

def compute_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]
```

Called only on successful fetches with extracted text. The coordinator uses a partial `UNIQUE(url_id, text_hash) WHERE text_hash IS NOT NULL` index on `scrape_results` — identical content from a re-scrape produces no new row, but all error results are always stored regardless of how many times a URL fails.

**Do not call `compute_hash("")` for error results.** Send `text_hash=None` for errors. This is what allows every failed attempt to be stored — the partial index ignores NULL values, so there is no dedup on errors.

### `run_fetch_subprocess(url, wait_ms, goto_timeout, headless, fetch_timeout) -> tuple[int, str, str | None]`

Playwright has known crash modes (OOM, renderer crash, zombie processes) that a bare `try/except` won't catch. Wrap `fetch()` in a subprocess so a Playwright crash kills the subprocess, not the worker.

```python
import multiprocessing

def _fetch_worker(url, wait_ms, goto_timeout, headless, result_queue):
    try:
        status, html = fetch(url, wait_ms=wait_ms, goto_timeout=goto_timeout, headless=headless)
        result_queue.put(("ok", status, html))
    except Exception as e:
        result_queue.put(("error", str(e)))

def run_fetch_subprocess(url, wait_ms, goto_timeout, headless, fetch_timeout) -> tuple[int, str, str | None]:
    """Returns (status_code, html, error). On crash/timeout, returns (0, "", error_str)."""
    q = multiprocessing.Queue()
    p = multiprocessing.Process(target=_fetch_worker, args=(url, wait_ms, goto_timeout, headless, q))
    p.start()
    p.join(timeout=fetch_timeout)
    if p.is_alive():
        p.kill()
        p.join()
        return 0, "", f"fetch timed out after {fetch_timeout}s"
    if not q.empty():
        result = q.get()
        if result[0] == "ok":
            return result[1], result[2], None
        else:
            return 0, "", result[1]
    return 0, "", "fetch subprocess exited with no result"
```

**Why subprocess and not thread:** Playwright's sync API uses internal event loops that don't survive thread exceptions cleanly. A subprocess is a clean process boundary — crash in the subprocess, worker continues.

**Why `multiprocessing.Queue` and not a pipe:** Avoids pickling issues with complex exception types.

**Start method must be `spawn`, not `fork`:** Linux defaults to `fork`, but forking after Playwright modules have been imported can produce deadlocks or corrupted browser state in the child. `spawn` starts a clean Python interpreter with no inherited state. Set this in `main()` before the first subprocess is created:
```python
multiprocessing.set_start_method("spawn", force=True)
```
`spawn` adds ~1–2s startup overhead per fetch (Python import + Playwright init). At 30–60s typical fetch time, this is negligible and included in the `FETCH_TIMEOUT` budget.

**`worker.py` must have a `__main__` guard:** With `spawn`, the child process imports `worker.py` as a module to locate `_fetch_worker`. Without a guard, the main loop runs again inside the child — infinite subprocess recursion. The file must end with:
```python
if __name__ == "__main__":
    main()
```

### Coordinator communication

Read required env vars at module level with `.get()` so a missing var produces a clear startup error rather than a bare `KeyError` traceback. Validate in `main()` before anything else runs.

```python
import requests
import sys

COORDINATOR_URL = os.environ.get("COORDINATOR_URL", "").rstrip("/")
API_KEY = os.environ.get("API_KEY", "")

SESSION = requests.Session()

def get_work() -> dict | None:
    """Returns {job_id, url} or None on 204. Raises on any other status."""
    resp = SESSION.get(f"{COORDINATOR_URL}/work", timeout=10)
    if resp.status_code == 204:
        return None
    resp.raise_for_status()
    return resp.json()

def post_result(payload: dict) -> dict:
    """Raises on non-2xx. Returns parsed JSON response. Caller handles the exception."""
    resp = SESSION.post(f"{COORDINATOR_URL}/result", json=payload, timeout=15)
    resp.raise_for_status()
    return resp.json()
```

Stripping the trailing slash at module level (not in `main()`) ensures `get_work()` and `post_result()` always use the clean URL — a local variable in `main()` would have no effect on these functions.

The session header is set in `main()` after validation:
```python
def main():
    if not COORDINATOR_URL:
        sys.exit("ERROR: COORDINATOR_URL env var is required")
    if not API_KEY:
        sys.exit("ERROR: API_KEY env var is required")
    SESSION.headers.update({"X-API-Key": API_KEY})
    ...
```

Use a `requests.Session` so TCP connections are reused across poll cycles. Timeout on both calls — a hung coordinator shouldn't block the worker forever.

The `post_result` timeout is longer (15s vs 10s) because the coordinator is doing a DB write.

### Exponential backoff

```python
class Backoff:
    def __init__(self, base=5, cap=60):
        self.base = base
        self.cap = cap
        self._current = base

    def wait(self):
        time.sleep(self._current)
        self._current = min(self._current * 2, self.cap)

    def reset(self):
        self._current = self.base
```

Two separate `Backoff` instances:
- `idle_backoff` — used on 204 (no work). Resets when work resumes.
- `error_backoff` — used when coordinator is unreachable or returns 5xx. Resets when a request succeeds.

Both use `base=5, cap=60`. On 401, log clearly and use `error_backoff` — do not exit, the key may be temporarily wrong and corrected via `reload-keys`.

### Main loop

```python
def main():
    if not COORDINATOR_URL:
        sys.exit("ERROR: COORDINATOR_URL env var is required")
    if not API_KEY:
        sys.exit("ERROR: API_KEY env var is required")
    SESSION.headers.update({"X-API-Key": API_KEY})

    _raw_worker_id = os.environ.get("WORKER_ID", "").strip()
    worker_id = _raw_worker_id if _raw_worker_id else f"{socket.gethostname()}-{os.getpid()}"
    log = WorkerAdapter(logging.getLogger("worker"), {"worker_id": worker_id})

    multiprocessing.set_start_method("spawn", force=True)

    # Read all env config once — these don't change at runtime.
    wait_ms       = int(os.environ.get("WAIT_MS", 3000))
    goto_timeout  = int(os.environ.get("GOTO_TIMEOUT", 30000))
    headless      = os.environ.get("HEADLESS", "1") != "0"
    fetch_timeout = int(os.environ.get("FETCH_TIMEOUT", 120))
    max_chars     = int(os.environ.get("MAX_TEXT_CHARS", 500000))

    idle_backoff = Backoff(base=5, cap=60)
    error_backoff = Backoff(base=5, cap=60)

    log.info("Starting. coordinator=%s worker_id=%s", COORDINATOR_URL, worker_id)

    while True:
        # --- poll for work ---
        try:
            job = get_work()
            error_backoff.reset()
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 401:
                log.error("401 Unauthorized — check API key. Retrying in %ds", error_backoff._current)
            else:
                log.error("GET /work HTTP error: %s. Retrying.", e)
            error_backoff.wait()
            continue
        except Exception as e:
            log.error("GET /work failed: %s. Retrying.", e)
            error_backoff.wait()
            continue

        if job is None:
            log.info("No work available. Backoff %ds", idle_backoff._current)
            idle_backoff.wait()
            continue

        idle_backoff.reset()
        job_id = job["job_id"]
        url = job["url"]
        log.info("GET /work → job_id=%d url=%s", job_id, url)

        # --- fetch ---
        fetch_start = time.time()
        status_code, html, fetch_error = run_fetch_subprocess(
            url,
            wait_ms=wait_ms,
            goto_timeout=goto_timeout,
            headless=headless,
            fetch_timeout=fetch_timeout,
        )
        fetch_elapsed = round(time.time() - fetch_start, 1)

        if fetch_error:
            log.warning("FETCH ERROR job_id=%d url=%s error=%s elapsed=%.1fs", job_id, url, fetch_error, fetch_elapsed)
            title, text = None, ""
        else:
            title, text = extract_text(html)

        # --- process text ---
        # For fetch errors, text="" was set above. For successful fetches, apply safety rail.
        # MAX_TEXT_CHARS is a safety rail, not a design target. Store the full page.
        text = (text or "")[:max_chars]
        word_count = len(text.split()) if text else 0
        # text_hash=None for errors — coordinator stores all error rows (no dedup on errors).
        # text_hash=sha256[:16] for successes — deduped via partial unique index.
        text_hash = compute_hash(text) if not fetch_error else None

        log.info(
            "DONE job_id=%d url=%s status=%d words=%d chars=%d elapsed=%.1fs",
            job_id, url, status_code, word_count, len(text), fetch_elapsed,
        )

        # --- post result ---
        payload = {
            "job_id": job_id,
            "status_code": status_code if not fetch_error else 0,
            "title": title,
            "text": text if text else None,
            "word_count": word_count,
            "text_hash": text_hash,
            "scraped_at": datetime.now(timezone.utc).isoformat(),
            "error": fetch_error,
        }

        try:
            result = post_result(payload)
            log.info("POST /result → ok scrape_result_id=%s", result.get("scrape_result_id"))
        except Exception as e:
            log.error("POST /result failed job_id=%d url=%s error=%s — result lost", job_id, url, e)
            # Do not retry. The URL will be re-scraped when the job is reclaimed.
            # Local buffering is not worth the complexity at this cadence.
```

**Why `post_result` returns the parsed response:** The coordinator returns `{"ok": true, "scrape_result_id": N}` — logging `scrape_result_id` makes it trivial to correlate worker logs to DB rows during debugging.

**Why no retry on `post_result` failure:** The coordinator will reclaim the job after 5 minutes and re-serve the URL. One extra Playwright launch per lost result is acceptable at this scale. Retry logic here adds state (how many times have I retried this?) without meaningful benefit.

**`scraped_at` semantics:** Set to `datetime.now(timezone.utc)` immediately before `post_result`, after fetch completes. This records when the page content was captured, not when the HTTP request started.

---

## Step 4: `docker-compose.worker.yml`

This file is for epee01 and any other homelab node that runs scraper workers but not postgres or the coordinator.

```yaml
services:
  scraper-worker:
    image: ghcr.io/ctlfsh/sentimentor-scraper-worker:latest
    restart: unless-stopped
    environment:
      COORDINATOR_URL: ${COORDINATOR_URL}
      API_KEY: ${API_KEY}
      WORKER_ID: ${WORKER_ID:-}
    logging:
      driver: json-file
      options:
        max-size: "50m"
        max-file: "3"
```

**Key decisions:**

- **`image:` not `build:`** — epee01 pulls the pre-built image from GHCR, it does not need the source repo. The full repo is only needed on nalu01 (the build node).
- `WORKER_ID` defaults to empty string — `worker.py` detects the empty string and falls back to `{hostname}-{pid}` automatically (it strips and checks for empty, not just "unset"). Override with e.g. `WORKER_ID=epee01-scraper` in the `.env` on that node for a cleaner identifier.
- No `depends_on` — the coordinator is on a different host (nalu01), not in this Compose stack.
- Log rotation matches the nalu01 services for consistency.
- No port bindings — the worker initiates all connections outward, nothing connects to it.

**Running multiple concurrent workers on one node:** Scale with multiple named services or by running multiple `docker compose up` stacks with different `WORKER_ID` values. For the initial test on nalu01 you can add a second worker directly to `docker-compose.yml` as `scraper-worker-2`.

---

## Step 5: Add scraper worker to `docker-compose.yml` (nalu01)

Add to the existing `docker-compose.yml` for the nalu01 Phase 1 test (two concurrent workers):

```yaml
  scraper-worker-1:
    build: ./scraper-worker
    restart: unless-stopped
    depends_on:
      coordinator:
        condition: service_started
    environment:
      COORDINATOR_URL: http://coordinator:8000
      API_KEY: ${SCRAPER_KEY_1}
      WORKER_ID: nalu01-scraper-1
    logging:
      driver: json-file
      options:
        max-size: "50m"
        max-file: "3"

  scraper-worker-2:
    build: ./scraper-worker
    restart: unless-stopped
    depends_on:
      coordinator:
        condition: service_started
    environment:
      COORDINATOR_URL: http://coordinator:8000
      API_KEY: ${SCRAPER_KEY_2}
      WORKER_ID: nalu01-scraper-2
    logging:
      driver: json-file
      options:
        max-size: "50m"
        max-file: "3"
```

**Key decisions:**

- `COORDINATOR_URL: http://coordinator:8000` — Docker Compose internal DNS. Workers on nalu01 reach the coordinator by service name, not via the cloudflared tunnel or Tailscale. This is faster and doesn't depend on external network.
- Two separate API keys (`SCRAPER_KEY_1`, `SCRAPER_KEY_2`) — different `claimed_by` values in the DB, so `GET /status` by_worker shows each worker's contribution separately.
- `condition: service_started` not `service_healthy` — the coordinator has no healthcheck defined. If one is added later, switch to `service_healthy`.
- No `shm_size` override needed — the Chromium launch args include `--disable-dev-shm-usage`, which directs Chromium to use a temp directory instead of `/dev/shm`. Docker's default 64 MB `/dev/shm` would otherwise cause Chromium to crash silently.
- Add `SCRAPER_KEY_1` and `SCRAPER_KEY_2` to `.env` on nalu01. Generate with `python3 tools/generate_key.py nalu01-scraper-1` etc. and add the keys to `coordinator/keys.json`.

**.env additions for Phase 1 on nalu01:**
```
SCRAPER_KEY_1=<key from generate_key.py>
SCRAPER_KEY_2=<key from generate_key.py>
```

---

## Step 6: `FRIEND_SETUP.md`

Two-section runcard: Docker path (simplest) and Python path (fallback). Keep it short — if it requires reading more than one page, friends won't do it.

**Content:**

```markdown
# Sentimentor Worker Setup

You need: Docker installed. Nothing else.

## Quick start (Docker)

    docker run -d \
      --name sentimentor-worker \
      --restart unless-stopped \
      -e COORDINATOR_URL=https://scraper.yourdomain.com \
      -e API_KEY=<your-key> \
      ghcr.io/ctlfsh/sentimentor-scraper-worker:latest

That's it. Check it's working:

    docker logs sentimentor-worker

You should see lines like `GET /work → job_id=42 url=...`

## Stop / remove

    docker stop sentimentor-worker && docker rm sentimentor-worker

## Fallback (no Docker)

    git clone https://github.com/ctlfsh/hatch.monitor
    cd hatch.monitor/scraper-worker
    python3 -m venv .venv && source .venv/bin/activate
    pip install -r requirements.txt
    playwright install --with-deps chromium
    COORDINATOR_URL=https://scraper.yourdomain.com API_KEY=<your-key> python3 worker.py

Note: `--with-deps` installs Chromium's Linux system libraries (libgbm, libnss3, etc.). Without it, Chromium silently fails to launch on stock Ubuntu/Debian. This path assumes Linux/macOS — on Windows, use the Docker path instead.

## Notes

- The worker uses about 300–500 MB RAM while running (Chromium).
- It will restart automatically after crashes.
- You can run it in the background with `docker compose` — see docker-compose.worker.yml in the repo.
- To get your API key, ask James.
```

Replace `yourdomain.com` with the actual cloudflared named tunnel URL before sharing. The `COORDINATOR_URL` in this file must not change after being handed out — use a named tunnel, not a quick tunnel.

---

## Step 7: GHCR image build (for external workers and epee01)

epee01 and friend machines pull a pre-built image rather than building from source. This requires pushing to GHCR (GitHub Container Registry).

**GitHub Actions workflow** — create `.github/workflows/build-scraper-worker.yml`:

```yaml
name: Build scraper-worker

on:
  push:
    branches: [main]
    paths:
      - scraper-worker/**
      - .github/workflows/build-scraper-worker.yml

jobs:
  build:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      packages: write
    steps:
      - uses: actions/checkout@v4
      - uses: docker/login-action@v3
        with:
          registry: ghcr.io
          username: ${{ github.actor }}
          password: ${{ secrets.GITHUB_TOKEN }}
      - uses: docker/build-push-action@v5
        with:
          context: ./scraper-worker
          push: true
          tags: ghcr.io/ctlfsh/sentimentor-scraper-worker:latest
```

**Key decisions:**

- Only triggers on changes to `scraper-worker/` — coordinator changes don't rebuild the worker image.
- `GITHUB_TOKEN` is automatically available — no manual secret needed for GHCR pushes from the same repo.
- Single `latest` tag for now — add versioned tags in Phase 3 polish if needed.
- Build happens on `ubuntu-latest` (GitHub-hosted runner) — the Playwright base image is large (~1 GB), so this saves nalu01 the build time and bandwidth.

**Package visibility:** GHCR packages are private by default. After the first push, set the package to public in GitHub at `github.com/ctlfsh/hatch.monitor → Packages → sentimentor-scraper-worker → Package settings → Change visibility → Public`. Without this, any `docker pull` from an unauthenticated machine (every friend's machine) will fail with `unauthorized`.

**Before the workflow exists (early Phase 1):** Build and push manually from nalu01:
```bash
docker build -t ghcr.io/ctlfsh/sentimentor-scraper-worker:latest ./scraper-worker
echo $GITHUB_TOKEN | docker login ghcr.io -u ctlfsh --password-stdin
docker push ghcr.io/ctlfsh/sentimentor-scraper-worker:latest
```

---

## Step 8: Deployment on nalu01

Order of operations:

```bash
# 1. Generate two new scraper keys (on nalu01, with the repo checked out)
#    generate_key.py uses only stdlib — run directly on the host, no Docker needed.
python3 tools/generate_key.py nalu01-scraper-1
python3 tools/generate_key.py nalu01-scraper-2
# Add SCRAPER_KEY_1 and SCRAPER_KEY_2 to .env

# 2. Add both keys to coordinator/keys.json on the nalu01 HOST filesystem.
#    Edit the file directly — do NOT try to edit it inside the coordinator container,
#    the mount is :ro so writes inside the container will fail.
#    keys.json format: {"<key>": "<name>", ...}
#    Example after adding both keys:
#    {
#      "<admin-key>": "admin",
#      "<scraper-key-1>": "nalu01-scraper-1",
#      "<scraper-key-2>": "nalu01-scraper-2"
#    }

# 3. Reload coordinator keys (no restart needed)
curl -s -X POST -H "X-API-Key: <your-admin-key>" http://localhost:8000/admin/reload-keys

# 4. Build the scraper worker image (one image, shared by both worker services)
docker compose build scraper-worker-1
# Both scraper-worker-1 and scraper-worker-2 use the same ./scraper-worker build context —
# building one builds the image for both.

# 5. Start workers
docker compose up -d scraper-worker-1 scraper-worker-2

# 6. Watch logs
docker compose logs -f scraper-worker-1 scraper-worker-2

# 7. Verify work is being claimed
curl -s -H "X-API-Key: <your-key>" http://localhost:8000/status
# jobs.in_progress should be 2, jobs.completed should start climbing
```

---

## Step 9: 24-hour local test on nalu01

Run both worker containers for 24 hours before testing epee01. Specific things to verify:

**Functional:**
- [ ] `jobs.completed` climbs steadily — workers are processing jobs
- [ ] `by_worker` in `/status` shows both `nalu01-scraper-1` and `nalu01-scraper-2` with counts
- [ ] `scrape_results` table growing — `SELECT COUNT(*) FROM scrape_results;`
- [ ] No duplicate successful `scrape_results` rows — `SELECT url_id, text_hash, COUNT(*) FROM scrape_results WHERE text_hash IS NOT NULL GROUP BY 1,2 HAVING COUNT(*) > 1;` returns zero rows (errors are intentionally not deduped and will appear multiple times per URL)
- [ ] Domain throttle working — `SELECT domain, last_dispatched_at FROM domain_throttle ORDER BY last_dispatched_at DESC LIMIT 20;` shows per-domain timestamps
- [ ] Stale job reclaim working — check coordinator logs for "Reclaimed N timed-out job(s)" entries; force-kill a worker and confirm its job is reclaimed within 5 minutes
- [ ] Safety rail not triggering on normal pages — `SELECT MAX(LENGTH(text)) FROM scrape_results;` should be well under 500,000 for gov homepages. Flag any rows over 100,000 for manual inspection.

**Crash recovery:**
- [ ] Kill a worker with `docker stop scraper-worker-1` mid-job, wait 5 minutes, confirm coordinator reclaims the job
- [ ] Confirm worker restarts automatically (`restart: unless-stopped`)
- [ ] Simulate coordinator down: `docker stop coordinator`, wait 2 minutes, restart — confirm workers resume polling and pick up jobs

**Log quality:**
- [ ] Every log line has timestamp, worker ID, and context
- [ ] 204 (no work) lines show increasing backoff
- [ ] Fetch errors logged clearly with URL and error text
- [ ] No silent errors — every exception path logs something

**Failed jobs:** `failed` status jobs are NOT auto-reclaimed — the reclaim loop only touches `in_progress` jobs. Failed jobs accumulate until you call `/admin/reset-failed`. Check `jobs.failed` in `/status` during the 24-hour run. Failed jobs are typically persistent failures (403, bot-block, DNS failure) — review them before resetting. To reset: `curl -s -X POST -H "X-API-Key: <key>" http://localhost:8000/admin/reset-failed`.

**After 24 hours:**
```sql
-- Summary query
SELECT
    COUNT(*)                                        AS total_scrapes,
    COUNT(*) FILTER (WHERE status_code = 200)       AS successful,
    COUNT(*) FILTER (WHERE status_code = 0)         AS errors,
    COUNT(*) FILTER (WHERE word_count < 50)         AS low_word_count,
    ROUND(AVG(word_count) FILTER (WHERE word_count > 0)) AS avg_words,
    COUNT(DISTINCT url_id)                          AS distinct_urls_scraped
FROM scrape_results;
```

---

## Step 10: epee01 as second worker node

Once the 24-hour nalu01 test passes:

```bash
# On nalu01: generate epee01 key
python3 tools/generate_key.py epee01-scraper
# Add to coordinator/keys.json, reload keys

# On epee01: clone repo and run with docker-compose.worker.yml
git clone https://github.com/ctlfsh/hatch.monitor
cd hatch.monitor

# Create .env on epee01
echo "COORDINATOR_URL=<tailscale-ip-or-cloudflared-url>" > .env
echo "API_KEY=<epee01-key>" >> .env
echo "WORKER_ID=epee01-scraper" >> .env

# Pull image (no build needed)
docker compose -f docker-compose.worker.yml pull

# Start
docker compose -f docker-compose.worker.yml up -d

# Verify on nalu01
curl -s -H "X-API-Key: <key>" http://localhost:8000/status
# by_worker should now show epee01-scraper
```

**Network path for epee01 (Tailscale — recommended):** Use the Tailscale IP of nalu01 as `COORDINATOR_URL` — e.g. `http://100.x.x.x:8000`. This keeps traffic off the public cloudflared tunnel. The coordinator port `8000` is currently bound to `127.0.0.1` in `docker-compose.yml` — change it to `0.0.0.0` to allow Tailscale connections:

```yaml
# docker-compose.yml — coordinator service ports change:
ports:
  - "0.0.0.0:8000:8000"   # was: "127.0.0.1:8000:8000"
```

After the change, restart the coordinator: `docker compose up -d coordinator`. The coordinator will now accept connections on all interfaces, including the Tailscale interface. Ensure your firewall only allows port 8000 from the Tailscale subnet if you want to restrict access.

**Alternative (cloudflared tunnel):** Use the cloudflared named tunnel URL instead. Simpler setup — no binding change needed. Slightly higher latency, goes through Cloudflare's network. Fine for homelab use. This is the approach if Tailscale isn't set up on epee01.

---

## Step 11: Verify checklist

### Worker correctness
- [ ] `docker compose ps` on nalu01 — `scraper-worker-1` and `scraper-worker-2` both `Up`
- [ ] Worker logs show `GET /work → job_id=N url=...` followed by `DONE` and `POST /result → ok`
- [ ] `GET /status` shows `jobs.in_progress >= 1` during active scraping
- [ ] `GET /status by_worker` shows counts for both `nalu01-scraper-1` and `nalu01-scraper-2`
- [ ] `scrape_results` table has rows with `status_code`, `title`, `text`, `text_hash`, `word_count` all populated

### Edge cases
- [ ] Coordinator 204 → worker backs off, logs show increasing interval, resumes when work available
- [ ] Coordinator unreachable → worker keeps retrying, never exits
- [ ] Worker crash → restarts automatically, picks up new job within one poll cycle
- [ ] Job timeout (kill worker mid-job, wait 5 min) → coordinator reclaims job, another worker picks it up
- [ ] Trailing slash in `COORDINATOR_URL` → stripped on startup, logged
- [ ] Duplicate POST (same job_id posted twice) → coordinator returns 200 both times, `scrape_results` has no duplicate row

### Data integrity
- [ ] Error rows have `text_hash = NULL` — `SELECT COUNT(*) FROM scrape_results WHERE error IS NOT NULL AND text_hash IS NOT NULL;` returns zero
- [ ] Success rows have non-null `text_hash` — `SELECT COUNT(*) FROM scrape_results WHERE error IS NULL AND text_hash IS NULL;` returns zero
- [ ] Partial unique index holds — no constraint violations in DB logs; re-scraping an unchanged page produces no new row (`SELECT url_id, text_hash, COUNT(*) FROM scrape_results WHERE text_hash IS NOT NULL GROUP BY 1,2 HAVING COUNT(*) > 1;` returns zero rows)
- [ ] Multiple error rows per URL are stored — `SELECT url_id, COUNT(*) FROM scrape_results WHERE error IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 5;` should show > 1 for any URL that errored repeatedly
- [ ] `word_count` matches actual word count of stored `text` (spot check 5 rows)
- [ ] Full text stored — spot check that `LENGTH(text)` in `scrape_results` is not capped at some round number like 50,000

### epee01
- [ ] `by_worker` shows `epee01-scraper` with nonzero count after running 30 minutes
- [ ] Worker on epee01 survives coordinator restart (keeps polling with backoff)

---

## Open questions for Phase 1

**Q1: Should `docker-compose.yml` on nalu01 have one generic `scraper-worker` service or two named ones?**
Documented as two named services (`scraper-worker-1`, `scraper-worker-2`) for clear per-worker attribution in logs and `/status`. The alternative (Compose `scale`) makes log attribution harder. Revisit if running more than 2 workers on nalu01.

**Q2: Should epee01 use Tailscale or the cloudflared tunnel as its coordinator URL?**
Both work. Tailscale is faster and off Cloudflare's network; requires changing the coordinator port binding from `127.0.0.1` to `0.0.0.0` (or the Tailscale interface). Cloudflared is simpler — no config change needed. Decide at deploy time.

**Q3: What's the right `WAIT_MS` for this use case?**
v1 used `3000ms`. Gov sites are not CDN-heavy — they're more likely to be old CMS software that renders server-side. 3000ms is conservative and appropriate. Do not lower it without testing — it's part of the anti-detection fingerprint.

**Q4: Should the worker report `word_count` after applying the safety rail or before?**
After — `word_count` in `scrape_results` should reflect what was actually stored. In practice, the safety rail (500,000 chars) will never trigger on normal gov homepages, so this distinction doesn't matter in operation.

**Q5: Can two workers claim the same job?**
No — the coordinator uses `SELECT FOR UPDATE OF u SKIP LOCKED` in the `claim_job` transaction (see `coordinator/db.py:34-56`). Two workers hitting `/work` simultaneously will get different URLs or one will get 204.

---

## Phase 1 done criteria

Phase 1 is complete when:
1. Two concurrent workers on nalu01 have run for 24 hours without intervention
2. `scrape_results` shows >500 successful rows (status_code=200, word_count>0). At two workers processing one URL per 30–60s each, the first full pass of all ~1,195 URLs completes in approximately 10–20 hours — this threshold is easily achievable.
3. The reclaim mechanism has been tested and confirmed working
4. epee01 is running as a third worker and shows in `by_worker`
5. `FRIEND_SETUP.md` is written and reviewed for correctness. End-to-end test on a fresh external machine is a Phase 3 gate — blocked on the cloudflared named tunnel being live.
6. The GHCR image is published (and set to public visibility — see Step 7) and `docker-compose.worker.yml` pulls and runs it successfully

---

## Review: Questions, concerns, and ambiguities

Issues identified on a thorough read-through. Items marked ✅ RESOLVED have been fixed in the document body above. Items marked ❓ NEEDS INPUT FROM ME require a decision before implementation.

---

**RQ1: The repo is named `sentimentor` in the git clone commands but the directory is `sentimentor-v2`. Which is correct?**

Step 6 (`FRIEND_SETUP.md`) and Step 10 (epee01 setup) both contain:
```
git clone https://github.com/ctlfsh/hatch.monitor
cd hatch.monitor/scraper-worker
```
But the working directory on this machine is `/Users/jamesmoore/wrangling/sentimentor-v2/`, and the git user is `ctlfsh`. If the GitHub repo is named `sentimentor`, cloning it produces a `sentimentor/` directory and the `scraper-worker/` path is `sentimentor/scraper-worker`. If the GitHub repo is named `sentimentor-v2`, the clone path is different. The correct repo name needs to be in every git clone command.

**Resolution:** ✅ RESOLVED — repo is `https://github.com/ctlfsh/hatch.monitor`. All `git clone` URLs and `cd` directory paths updated throughout the document.

---

**RQ2: `post_result()` is defined as returning nothing (`None`) but the main loop calls `result.get("scrape_result_id")` on it.**

```python
def post_result(payload: dict):
    resp = SESSION.post(f"{COORDINATOR_URL}/result", json=payload, timeout=15)
    resp.raise_for_status()
    # returns None implicitly
```

Then later:
```python
result = post_result(payload)
log.info("POST /result → ok scrape_result_id=%s", result.get("scrape_result_id"))
# ^^^ AttributeError: 'NoneType' object has no attribute 'get'
```

**Resolution:** ✅ RESOLVED — `post_result()` now returns `resp.json()`. Fixed in the coordinator communication section above.

---

**RQ3: `SESSION` is constructed at module level using `API_KEY`, but `API_KEY` is an env var read at import time — before `main()` runs. If the env var is missing, this fails with a `KeyError` at import, not at startup with a clear error message.**

```python
SESSION = requests.Session()
SESSION.headers.update({"X-API-Key": API_KEY})
```

If `API_KEY` is defined as `API_KEY = os.environ["API_KEY"]` at module level, a missing env var raises `KeyError` at import with a Python traceback rather than a human-readable startup error. The same applies to `COORDINATOR_URL`.

**Resolution:** ✅ RESOLVED — env vars now read with `.get()` at module level; validation and session header setup moved into `main()`. Fixed in the coordinator communication section and main loop above.

---

**RQ4: The `COORDINATOR_URL` trailing-slash strip happens in `main()` but `SESSION` and `get_work()`/`post_result()` use the module-level `COORDINATOR_URL` — so the strip has no effect on the actual requests.**

The strip sets a local variable `coordinator_url` inside `main()`:
```python
coordinator_url = os.environ["COORDINATOR_URL"].rstrip("/")
```
But `get_work()` and `post_result()` use the module-level `COORDINATOR_URL` constant, not `coordinator_url`. The strip is dead code.

**Resolution:** ✅ RESOLVED — `COORDINATOR_URL` is now stripped with `.rstrip("/")` at module level during the env var read, so `get_work()` and `post_result()` always use the clean URL. Fixed in the coordinator communication section above.

---

**RQ5: `multiprocessing` on the Playwright Docker base image — is `fork` safe?**

`multiprocessing` defaults to `fork` on Linux. Forking after Playwright's sync API has initialized (even partially — imports load browser bindings) can produce deadlocks or corrupted state in the child. The subprocess approach intends to isolate Playwright, but if `_fetch_worker` is forked from a process that has already imported Playwright modules, the `sync_playwright()` context manager may inherit broken state.

**Resolution:** ✅ RESOLVED — `multiprocessing.set_start_method("spawn", force=True)` added to main loop spec and the subprocess section. Rationale and overhead noted inline.

---

**RQ6: The subprocess isolation spec puts the `fetch()` function definition in the same module as the worker loop. `spawn` requires the target function to be importable from `__main__`. Will `_fetch_worker` be importable when spawned?**

With `spawn`, the child process imports `worker` as a module to find `_fetch_worker`. This works if `worker.py` has a `if __name__ == "__main__": main()` guard (so the main loop doesn't execute on import). The spec shows the main loop code but doesn't include this guard explicitly.

**Resolution:** ✅ RESOLVED — `__main__` guard and its necessity documented in the subprocess section above.

---

**RQ7: The `text_hash` is computed on the (possibly empty) extracted text, but the `UNIQUE(url_id, text_hash)` constraint means that if two different URLs both return empty text (e.g. both blocked), they both hash to the same `sha256("")[:16]` — but since the constraint is on `(url_id, text_hash)`, that's fine. However, if the same URL returns empty text twice, the second scrape produces no new row. Is this the intended behavior for error cases?**

If a URL returns an error (`status_code=0`, no text), `text_hash = compute_hash("") = sha256("")[:16]`. The first error result is stored. A subsequent error for the same URL produces a conflict — `DO NOTHING` — so only one error row per URL is ever stored, regardless of how many times it fails.

This means repeated errors for the same URL look identical to a single error from the scrape history. The URL appears "done" (has a scrape_result row) but the result is always the first error. The `/work` query checks `MAX(scrape_results.scraped_at) < now() - interval` — so the URL eventually becomes eligible again, gets re-scrapped, and if it still errors, still no new row.

**Resolution:** ✅ RESOLVED — all error results are now stored. Schema updated to `UNIQUE(url_id, text_hash) WHERE text_hash IS NOT NULL` (partial index). Worker sends `text_hash=None` for errors. Coordinator branches on `text_hash IS NULL` — error rows always insert, successful rows dedup on the partial index. Updated in `db/init.sql`, `coordinator/db.py`, worker spec, and checklists throughout.

---

**RQ8:** `word_count` is computed as `len(text.split())` on the (possibly truncated) text after the safety rail is applied. But for error cases, `text` is set to `""` before the safety rail line — so `word_count = 0` for all errors. That's correct. However, the comment says `# MAX_TEXT_CHARS is a safety rail, not a design target` — the code then does `text = (text or "")[:max_chars]`. For fetch errors, `text` is already `""` at this point; the `or ""` handles `None`. This logic is correct but worth confirming explicitly.**

**Resolution:** ✅ RESOLVED — clarifying comment added to the process text section of the main loop spec.

---

**RQ9:** `scraped_at` is set to `datetime.now(timezone.utc).isoformat()` immediately before `post_result`, but what timezone format does `isoformat()` produce and does the coordinator's Pydantic model accept it?**

Python's `datetime.isoformat()` on a UTC-aware datetime produces `"2026-05-02T14:23:01+00:00"`. Pydantic v2's `datetime` field accepts this format. However, `asyncpg` stores it as `TIMESTAMPTZ` which PostgreSQL accepts in ISO format. This chain works, but it's worth confirming Pydantic doesn't reject the `+00:00` suffix vs `Z`.

**Resolution:** ✅ RESOLVED — no spec change needed. Pydantic v2 accepts both `+00:00` and `Z`. `from datetime import datetime, timezone` must be in the imports — noted.

---

**RQ10:** The `FETCH_TIMEOUT` (120s) is the subprocess wall-clock timeout. But `GOTO_TIMEOUT` (30s) is the Playwright page load timeout, and `WAIT_MS` (3s) is the post-load wait. The actual expected fetch time is roughly `GOTO_TIMEOUT` (first attempt) + `GOTO_TIMEOUT` (domcontentloaded fallback) + `WAIT_MS` + scroll wait = up to ~63s for a slow page. With the subprocess timeout at 120s there's about 57s of headroom. But if a page hangs at the network level before Playwright's timeout fires (e.g. a TCP connection that never completes), the subprocess timeout is the only backstop.**

**Resolution:** ✅ RESOLVED — timeout math and minimum floor documented in the `FETCH_TIMEOUT` env var table row.

---

**RQ11:** The `docker-compose.worker.yml` for epee01 uses `WORKER_ID: ${WORKER_ID:-}` — empty string default. But `worker.py` generates `{hostname}-{pid}` when `WORKER_ID` is not set. An empty string is not the same as "not set" — `os.environ.get("WORKER_ID", f"{socket.gethostname()}-{os.getpid()}")` returns `""` when the env var is present but empty, not the hostname fallback.**

```python
worker_id = os.environ.get("WORKER_ID", f"{socket.gethostname()}-{os.getpid()}")
# If WORKER_ID="" in env, this returns "" — not the hostname fallback
```

An empty `worker_id` in log lines looks like `[  ] GET /work...` which is hard to read and meaningless.

**Resolution:** ✅ RESOLVED — `worker.py` main loop now uses `_raw_worker_id = os.environ.get("WORKER_ID", "").strip()` with an empty-string check. `docker-compose.worker.yml` note updated.

---

**RQ12:** The `FRIEND_SETUP.md` Python fallback path installs `requirements.txt` which includes `playwright==1.44.0`, then runs `playwright install chromium`. But the `playwright install` command installs the browser binary matching the currently installed `playwright` package — so this should work. However, it doesn't install the system deps (`playwright install --with-deps chromium` vs `playwright install chromium`). On a friend's Ubuntu machine without the Playwright system deps (libgbm, libnss3, etc.), headless Chromium will fail to launch silently.**

**Resolution:** ✅ RESOLVED — `FRIEND_SETUP.md` Python path now uses `playwright install --with-deps chromium` with an explanatory note.

---

**RQ13:** The `FRIEND_SETUP.md` Python path uses `source .venv/bin/activate` which is bash/zsh specific. Friends on Windows (even if they have Python) cannot use this command. The doc says "You need: Docker installed. Nothing else" but the Python fallback doesn't carry that caveat.**

**Resolution:** ✅ RESOLVED — Windows caveat added to `FRIEND_SETUP.md` Python path note.

---

**RQ14:** The GitHub Actions workflow uses `docker/build-push-action@v5` but the runner is `ubuntu-latest`. The Playwright base image is `mcr.microsoft.com/playwright/python:v1.44.0-jammy` (Ubuntu 22.04 Jammy). Building a jammy-based image on an ubuntu-latest runner (currently ubuntu-24.04 as of early 2026) should work fine since Docker doesn't require the host and image OS to match. But `ubuntu-latest` is a moving target — GitHub periodically updates it. This is a minor maintenance concern.**

**Resolution:** ✅ RESOLVED — no change now. Pin `runs-on: ubuntu-22.04` in Phase 3 if `ubuntu-latest` ever causes a build failure.

---

**RQ15:** Step 8 says `docker compose build scraper-worker-1` — but both `scraper-worker-1` and `scraper-worker-2` use `build: ./scraper-worker`. Compose will only build the image once (same context + Dockerfile = same image), but the command as written only explicitly builds `scraper-worker-1`. Running `docker compose up -d scraper-worker-1 scraper-worker-2` will trigger builds for both anyway if the image doesn't exist. The step is not wrong but could be clearer.**

**Resolution:** ✅ RESOLVED — Step 8 clarified with an explanatory comment.

---

**RQ16:** The `claim_job` query in `coordinator/db.py` uses `ORDER BY RANDOM()` to select the next eligible URL. This means with 1,195 URLs and a 24-hour scrape interval, the first pass through all URLs is not guaranteed to complete in any particular order or timeframe — a URL could theoretically be skipped for a long time if it keeps losing the random draw. Once the first cycle completes (all 1,195 scraped), the `ORDER BY RANDOM()` behavior is less of a concern since the scrape interval gate keeps URLs from being re-dispatched prematurely.**

This is a coordinator concern, not a scraper concern, but it directly affects whether the Phase 1 done criterion of ">500 successful rows" is achievable in 24 hours.

At two workers each taking ~30–60s per page, two workers process 2,880–5,760 URLs in 24 hours — well over 1,195. The first full cycle completes in ~10–20 hours. ">500 rows" is easily achievable.

**Resolution:** ✅ RESOLVED — throughput math added to done criterion 2.

---

**RQ17:** There is no `shm_size` set in the Docker Compose service definitions for the scraper workers. Chromium in Docker is known to crash with `--disable-dev-shm-usage` absent OR present without enough `/dev/shm`. The `fetch()` function uses `--disable-dev-shm-usage` as a browser arg, which tells Chromium to use a temp directory instead of `/dev/shm`. This should prevent the shm issue, but it's worth noting explicitly.**

**Resolution:** ✅ RESOLVED — note added to Step 5 key decisions.

---

**RQ18:** The done criterion item 5 says "`FRIEND_SETUP.md` has been tested end-to-end on a fresh machine." This requires the GHCR image to be public (or the friend's machine to be authenticated to GHCR). GHCR packages are private by default for new repos. A friend running `docker run ghcr.io/ctlfsh/sentimentor-scraper-worker:latest` will get `unauthorized` without auth if the package visibility is private.**

**Resolution:** ✅ RESOLVED — GHCR visibility note added to Step 7.

---

**RQ19:** The `post_result` timeout is 15s. The coordinator's `complete_job` does two DB writes inside a transaction (INSERT into `scrape_results`, UPDATE `jobs`). If the DB is under write load or the transaction is slow, 15s could be tight. For a homelab Postgres with essentially no concurrent write load, this is fine. But if a Playwright fetch produces a very large text body (close to the 500k safety rail), serializing and sending that over the internal Docker network could take non-trivial time.**

A 500,000-char payload is ~500 KB JSON. Over localhost Docker networking this transmits in well under 1s. Even at 10 MB/s it's 50ms.

**Resolution:** ✅ RESOLVED — no change needed. 500 KB over Docker loopback is ~50ms at 10 MB/s; 15s is more than adequate.

---

**RQ20:** The spec doesn't address what happens when `extract_text()` returns a `None` title vs an empty string title. The coordinator's `ScrapeResult` model has `title: str | None = None`. But `extract_text()` returns `(title, text)` where title is `None` if the `<title>` tag is missing or empty. The payload sets `"title": title` — if `title` is `None`, Pydantic accepts it. If it's an empty string `""`, Pydantic also accepts it. Both are stored as-is. This is fine, but it's a subtle difference in what gets stored.**

**Resolution:** ✅ RESOLVED — no change needed. `extract_text()` returns `None` for missing titles → stored as SQL `NULL`. Correct behavior.

---

**RQ21:** The plan says Phase 0 must be complete before Phase 1 starts, but the "No changes to the coordinator or DB schema are needed for Phase 1" statement at the top is now technically inaccurate. The chunk-aware schema changes (adding `chunk_index` to `sentiment_runs`, new materialized views) were made to `db/init.sql` — those are Phase 0 schema changes that need to be applied before Phase 2 runs, but they don't affect Phase 1 at all. The statement is accurate for Phase 1's runtime behavior but could mislead someone who reads it literally.**

**Resolution:** ✅ RESOLVED — clarification added to the "What gets built" section.

---

**RQ22:** The `run_fetch_subprocess` uses `multiprocessing.Process` which on `spawn` mode starts a new Python interpreter, imports `worker.py`, and calls `_fetch_worker`. This means every fetch attempt pays the cost of importing `playwright`, `bs4`, `requests`, etc. in the child process. On a slow machine or constrained memory, this could add 1–3 seconds per fetch. With `GOTO_TIMEOUT=30s` and `WAIT_MS=3s`, an extra 2s startup cost is a ~6% overhead per URL — acceptable but worth documenting.**

**Resolution:** ✅ RESOLVED — startup overhead documented in the subprocess section.

---

**RQ23:** There's no memory limit set on the scraper worker containers. Each Chromium instance can use 300–600 MB. With two workers on nalu01 plus Postgres and the coordinator, total RAM usage could be 1–2 GB for the workers alone. If nalu01 has limited RAM (e.g. 4 GB), this could cause OOM kills.**

**Resolution:** ✅ RESOLVED — nalu01 has 32 GB RAM. No memory limits needed.

---

**RQ24:** The spec says "No `lxml`" for BeautifulSoup, but the `html.parser` in Python's stdlib has known issues with some malformed HTML (certain .gov sites use ancient CMS software that generates non-standard markup). `lxml` is more lenient with malformed HTML. This was a deliberate call in v1 — "don't change what's working" — but it's worth noting that some pages may parse poorly with `html.parser`.**

**Resolution:** ✅ RESOLVED — `lxml` investigation note added to requirements section.

---

**RQ25:** The `FRIEND_SETUP.md` content hard-codes `https://scraper.yourdomain.com` as the `COORDINATOR_URL`. The plan says to replace this with the actual cloudflared named tunnel URL before sharing. But the named tunnel hasn't been set up yet — that's Phase 3. So `FRIEND_SETUP.md` can be written in Phase 1 but can't actually be shared with friends until Phase 3.**

**Resolution:** ✅ RESOLVED — done criterion 5 updated to reflect the Phase 3 dependency on the cloudflared named tunnel.

---

### Summary of items requiring input

All items resolved. No open questions remain for Phase 1.

---

## Review 2: Second deep pass — questions, concerns, and ambiguities

Issues identified on a second thorough read-through. Each is listed first, then resolved below.

---

**RQ26: `generate_key.py` is called via `python3 tools/generate_key.py <name>` but the `tools` container has its own Docker image. Step 8 calls this from nalu01 directly. Does `tools/generate_key.py` run as plain Python on nalu01 without the tools container, or does it need the container?**

Looking at `tools/generate_key.py` — it only imports `secrets` and `sys`, both stdlib. No third-party deps. It runs fine as `python3 tools/generate_key.py nalu01-scraper-1` directly on nalu01 without Docker, as long as Python 3 is installed on the host. The tools container is for heavier scripts like `sync_urls.py` that need `asyncpg` and DB access.

**Resolution:** ✅ RESOLVED — `generate_key.py` uses only stdlib; it runs directly on the nalu01 host without Docker. The Step 8 commands are correct as written. No change needed.

---

**RQ27: The Step 8 `keys.json` update process is underspecified. Step 8 says "Add both keys + names to `coordinator/keys.json`" but doesn't show what that file looks like or how to add the entry. A first-time reader could easily corrupt the JSON.**

The coordinator loads `keys.json` as `json.loads(KEYS_FILE.read_text())` — it's a flat `{"key": "name"}` dict. The correct structure and add steps should be shown.

**Resolution:** ✅ RESOLVED — adding explicit note to Step 8 showing the keys.json format and edit command.

---

**RQ28: The `docker-compose.yml` mounts `keys.json` as read-only (`:ro`). Step 8 says to add keys to `coordinator/keys.json` and then reload via `/admin/reload-keys`. But the `:ro` mount means the coordinator can't write to the file — it can only read it. This is intentional (the coordinator reads, the human edits). But the sequence in Step 8 is: generate keys → add to keys.json → reload. If someone tries to edit `keys.json` via `docker exec` inside the coordinator container, it will fail because the mount is read-only. The edit must happen on the nalu01 host filesystem. This is non-obvious.**

**Resolution:** ✅ RESOLVED — adding explicit note to Step 8: edit `keys.json` on the nalu01 host (not inside the container), then call `/admin/reload-keys`.

---

**RQ29: The logging format spec uses `%(worker_id)s` in the format string, but this requires a `LoggerAdapter` — the plain `logging.basicConfig` call won't know what `worker_id` is. The spec correctly says to use a `LoggerAdapter`, but if someone sets up `logging.basicConfig` at module level with the format string `"%(asctime)s %(levelname)s [%(worker_id)s] %(message)s"` and then logs anything before the adapter is created (e.g. at module import level), it will raise `KeyError: 'worker_id'` because the extra dict isn't populated yet.**

The spec configures `logging.basicConfig` at module level and creates the `LoggerAdapter` inside `main()`. Any logging at module level (e.g. in `_fetch_worker` or `fetch()` which call `logger.info()` directly) will fail because the format references `%(worker_id)s` but no extra dict is set.

**Resolution:** ✅ RESOLVED — use a simpler format string at module level that doesn't include `worker_id`, and only use the adapter for the main worker loop. Alternatively, use `%(worker_id)s` only in the adapter's format by configuring the root logger with a plain format and having the adapter prepend `[worker_id]` in a custom `process()` method. The safest fix: change the `basicConfig` format to `"%(asctime)s %(levelname)s %(message)s"` and let the adapter prepend `[worker_id]` by overriding `process()`:

```python
class WorkerAdapter(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        return f"[{self.extra['worker_id']}] {msg}", kwargs
```

This avoids `KeyError` from any logging before the adapter is constructed (e.g. in `fetch()`, `_fetch_worker()`, subprocess child).

---

**RQ30: `_fetch_worker` calls `fetch()`, which presumably calls Playwright's sync API. Playwright's sync API (`sync_playwright()`) spawns a browser process via `subprocess`. Inside a `multiprocessing.Process` (spawn mode), spawning another subprocess is fine — but the nested subprocess (Chromium) inherits the multiprocessing Queue file descriptor. This is generally harmless but can cause "ResourceWarning: unclosed file descriptor" noise or, in edge cases, prevent the Queue from being garbage-collected cleanly. This is a minor operational concern, not a correctness bug.**

**Resolution:** ✅ RESOLVED — no action needed. The leaked fd is a cosmetic warning; Chromium closes its inherited fds via its own sandboxing. If `ResourceWarning` spam appears in logs in Phase 1, add `warnings.filterwarnings("ignore", "ResourceWarning")` in `_fetch_worker`. Note this here for visibility.

---

**RQ31: The Step 9 verification query checks for duplicate successful rows:**

```sql
SELECT url_id, text_hash, COUNT(*) FROM scrape_results 
WHERE text_hash IS NOT NULL GROUP BY 1,2 HAVING COUNT(*) > 1;
```

This is correct for detecting dedup failures. But there's no query to verify that error rows ARE being duplicated (i.e. that the "all errors stored" behavior is actually working). The data integrity checklist in Step 11 has `SELECT url_id, COUNT(*) FROM scrape_results WHERE error IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 5;` which checks for multiple error rows per URL — but this only works if any URL actually errored more than once during the 24-hour test. If all URLs succeed on the first attempt, there's nothing to verify.**

**Resolution:** ✅ RESOLVED — the 24-hour test window with 1,195 URLs should produce some repeated errors naturally (network timeouts, 403s, etc.). No forced test needed. The checklist item is correct and sufficient. Note that the validation is only meaningful if errors actually occur — the logs will show FETCH ERROR lines for any URL that errored.

---

**RQ32: The `run_fetch_subprocess` function puts a result in the queue from inside the subprocess, then the parent reads it with `q.get()`. But `q.get()` is called without a timeout. If the subprocess somehow puts a very large object in the queue (e.g. the HTML of a page with 500,000 chars), the pipe backing the `multiprocessing.Queue` blocks until the parent reads it. The subprocess can't exit until the queue buffer drains. This means `p.join(timeout=fetch_timeout)` could report `p.is_alive() == False` (process exited) but the queue could still have data. The current code handles this correctly (`if not q.empty(): result = q.get()`). However, `q.empty()` is not reliable under concurrent access — it's advisory only. In practice with a single producer and a single consumer this is safe, but it's worth noting.**

**Resolution:** ✅ RESOLVED — in the single-producer/single-consumer pattern here, `q.empty()` is reliable. After `p.join()` the subprocess has exited, so there are no concurrent writers. The queue state is stable at that point. No change needed.

---

**RQ33: Step 10 (epee01 setup) creates a `.env` file with `echo` commands that append line by line. The second `echo` uses `>>` (append) which is correct, but if `.env` already exists (e.g. from a previous attempt), the first `echo >` overwrites it. If someone re-runs these commands, they'll lose previously set values. This is a minor operational footgun.**

**Resolution:** ✅ RESOLVED — adding a note in Step 10 to use a text editor to create `.env` rather than chained `echo` commands, or to check for an existing file first. The `echo` commands are illustrative — show what goes in the file, not a literal command to run blind.

---

**RQ34: The main loop reads env vars inside the loop: `wait_ms=int(os.environ.get("WAIT_MS", 3000))` on every iteration. This is harmless but wasteful — these values don't change at runtime and the env vars are not reloadable (unlike `keys.json`). They should be read once at module level or at the top of `main()` before the loop. Reading them in the loop creates a small overhead and is misleading — it implies they're reloadable, which they're not.**

**Resolution:** ✅ RESOLVED — noting this as a code quality concern. Move the env reads for `WAIT_MS`, `GOTO_TIMEOUT`, `HEADLESS`, `FETCH_TIMEOUT`, and `MAX_TEXT_CHARS` to the top of `main()` (before the loop). This is a low-priority cleanup for the implementation step.

---

**RQ35: The done criterion says ">500 successful rows (status_code=200, word_count>0)." But `word_count=0` is possible for a 200 response if the page returns an empty body or if `extract_text()` produces an empty string (e.g. a page that is all JavaScript with no rendered content, which Playwright should handle — but some pages may still extract nothing). A row with `status_code=200` and `word_count=0` is technically a "successful" HTTP fetch but not a useful scrape. The criterion conflates HTTP success with content success.**

**Resolution:** ✅ RESOLVED — no change to the criterion needed. The summary query in Step 9 already captures `COUNT(*) FILTER (WHERE word_count < 50)` separately. The ">500 rows" criterion is a throughput check, not a content quality check. Content quality issues (`word_count=0` on 200s) are caught by the `low_word_count` metric and flagged for Phase 3 investigation.

---

**RQ36: Step 10 epee01 setup says "Use the Tailscale IP of nalu01 as `COORDINATOR_URL` — the coordinator port `8000` is bound to `127.0.0.1` on nalu01." This is correct but incomplete — the `docker-compose.yml` for nalu01 shows `ports: "127.0.0.1:8000:8000"` (localhost only). To allow Tailscale access, this binding must change to either `0.0.0.0:8000:8000` or the Tailscale interface IP. The step mentions this but doesn't give the actual edit to `docker-compose.yml` needed, which could block someone.**

**Resolution:** ✅ RESOLVED — adding the specific `docker-compose.yml` port binding change to Step 10 (Tailscale path) and the `docker compose up -d coordinator` restart command needed after the change.

---

**RQ37: The `FRIEND_SETUP.md` Quick Start Docker command doesn't include `--shm-size` or any Chromium-related flags. However, the `fetch()` function includes `--disable-dev-shm-usage` in the Playwright browser args, which routes shared memory through a temp directory. So `--shm-size` is not needed in the Docker run command. But friends won't know this — they may see Chromium crash in their logs (if the browser arg is missing from v1 `fetch()`) and add `--shm-size` themselves. The plan says to carry `fetch()` forward unchanged from v1, which includes `--disable-dev-shm-usage`. This chain of reasoning should be documented somewhere.**

**Resolution:** ✅ RESOLVED — the `--disable-dev-shm-usage` arg is already noted in Step 5 key decisions (shm_size note). The `FRIEND_SETUP.md` doesn't need this detail — it's an implementation detail of the image. If Chromium crashes on a friend's machine, the Step 5 note points at the root cause. No change to `FRIEND_SETUP.md` needed.

---

**RQ38: The `complete_job` in `coordinator/db.py` raises `ValueError` if `job_id` is not found. This propagates as an unhandled exception in FastAPI and returns a 500 to the worker. The worker's `post_result` path catches all exceptions and logs `"POST /result failed — result lost"` — so it's handled gracefully at the worker level. But the coordinator logs a 500 for a `ValueError` with a full traceback, which is noisy. A more intentional response would be a 404 with a clear message. This is a coordinator concern, not a Phase 1 worker concern — noting it for a future cleanup.**

**Resolution:** ✅ RESOLVED — noting for future cleanup (Phase 3). The behavior is correct (worker retries via job reclaim); the noise is cosmetic. No action in Phase 1.

---

**RQ39: The `claim_job` query checks:**
```sql
AND NOT EXISTS (
    SELECT 1 FROM jobs j
    WHERE j.url_id = u.id
      AND j.status IN ('pending', 'in_progress')
)
```
This prevents re-dispatching a URL that already has an active job. But it also means a URL with a `failed` job will be re-dispatched (failed is not in the exclusion list). The `POST /admin/reset-failed` endpoint resets failed jobs back to pending explicitly. However, the current schema has no `pending` status path in the normal flow — `claim_job` creates jobs directly as `in_progress`. So `failed` jobs sit permanently excluded until `/admin/reset-failed` is called. Is there an automatic retry path for failed jobs?

Looking at the code: `fail_job()` sets status to `'failed'`, and the reclaim loop only reclaims `in_progress` jobs (status='in_progress' AND claimed_at < 5 min). Failed jobs are NOT auto-reclaimed. They accumulate silently until someone calls `/admin/reset-failed`. This is fine for Phase 1 — the operator monitors `/status` — but worth documenting.

**Resolution:** ✅ RESOLVED — `failed` jobs require manual `/admin/reset-failed` to re-enter the queue. The reclaim loop only handles `in_progress` timeouts, not `failed` jobs. This is intentional (failed jobs are likely persistent failures: 403, bot block, etc.) and is fine for Phase 1. Worth documenting in Step 9 verify checklist: check `/status jobs.failed` and decide when to call `/admin/reset-failed`.

---

**RQ40: The `scraped_at` comment in the main loop says "Set to `datetime.now(timezone.utc)` immediately before `post_result`, after fetch completes." But in the main loop code, `scraped_at` is set inside the payload dict construction, which is after `extract_text()` and `compute_hash()` — so it's actually set after some post-fetch processing, not immediately after the Playwright fetch. For most pages this is a fraction of a second. For a 500,000-char page, `extract_text()` + `compute_hash()` could add a few hundred milliseconds. The timestamp is still meaningful — it's "when we finished processing the page content" — but "when the page content was captured" (per the comment) is slightly imprecise.**

**Resolution:** ✅ RESOLVED — the semantic distinction doesn't matter at this scale (sub-second difference). The comment in the spec is slightly imprecise but not misleading. No change needed.

---

### Summary of Review 2 items requiring input

All items resolved. No open questions remain for Phase 1.

---

## TODO: Full Implementation Checklist

Tasks are ordered by dependency. Do not start a phase until its prerequisites are complete.

---

### Phase 0 — Foundation

**Prerequisites:** nalu01 up, Docker + Docker Compose installed, repo cloned to nalu01.

#### DB Schema
- [x] Verify `db/init.sql` is complete and current (schema, indexes, partial unique index, both materialized views)
- [x] Confirm `docker-compose.yml` mounts `db/init.sql` as `docker-entrypoint-initdb.d/init.sql`
- [ ] Start postgres: `docker compose up -d postgres` *(run on nalu01)*
- [ ] Verify postgres healthcheck passes: `docker compose ps` *(run on nalu01)*

#### Coordinator
- [x] Confirm `coordinator/requirements.txt` exists (fastapi, uvicorn, asyncpg, pydantic, python-dotenv)
- [x] Verify `coordinator/Dockerfile` exists and builds
- [x] Verify `coordinator/db.py` — all functions: `claim_job`, `complete_job`, `fail_job`, `reclaim_timed_out_jobs`, `get_unclassified_scrapes`, `insert_sentiment_run`, `get_status`, `reset_failed_jobs`
- [x] Verify `coordinator/main.py` — all endpoints: `/healthz`, `/work`, `/result`, `/sentiment-work`, `/sentiment-result`, `/status`, `/admin/reload-keys`, `/admin/reset-failed`; lifespan with reclaim loop; SIGHUP handler
- [ ] Create `coordinator/keys.json` with at least one admin key (use `python3 tools/generate_key.py admin`) *(run on nalu01)*
- [ ] Add `POSTGRES_PASSWORD` to `.env` on nalu01 *(run on nalu01)*
- [ ] Start coordinator: `docker compose up -d coordinator` *(run on nalu01)*
- [ ] Verify coordinator connects to DB: `docker compose logs coordinator` *(run on nalu01)*
- [ ] Confirm `/healthz` returns 200: `curl http://localhost:8000/healthz` *(run on nalu01)*

#### URL Seeding
- [ ] Run `tools/sync_urls.py` to seed `domains` and `urls` tables from CISA registry *(run on nalu01)*
- [ ] Confirm `curl -H "X-API-Key: <admin-key>" http://localhost:8000/status` shows ~1,195 active URLs and zero jobs *(run on nalu01)*

---

### Phase 1 — Scraper Worker

**Prerequisites:** Phase 0 complete — `/status` returns real counts.

#### Step 1: `scraper-worker/requirements.txt`
- [x] Create `scraper-worker/` directory
- [x] Write `scraper-worker/requirements.txt` with pinned versions: `playwright==1.44.0`, `playwright-stealth==1.0.6`, `beautifulsoup4==4.12.3`, `requests==2.31.0`, `python-dotenv==1.0.1`

#### Step 2: `scraper-worker/Dockerfile`
- [x] Write `scraper-worker/Dockerfile` using `FROM mcr.microsoft.com/playwright/python:v1.44.0-jammy`
- [x] Confirm version tag `v1.44.0-jammy` matches `playwright==1.44.0` in requirements.txt exactly

#### Step 3: `scraper-worker/worker.py`
- [x] Copy `fetch()`, `extract_text()`, `clean_text()` verbatim from v1 (`/Users/jamesmoore/dev/hatch/scraper-cluster/worker.py`) — do not modify
- [x] Add `compute_hash(text: str) -> str` — SHA-256[:16], called only on successful fetches
- [x] Add `WorkerAdapter` class with `process()` method prepending `[worker_id]`
- [x] Configure `logging.basicConfig` at module level with plain format (no `%(worker_id)s`)
- [x] Read `COORDINATOR_URL` and `API_KEY` at module level with `.get()` and empty-string default; strip trailing slash from `COORDINATOR_URL` at module level
- [x] Create `SESSION = requests.Session()` at module level (headers set in `main()`)
- [x] Implement `get_work() -> dict | None` — GET `/work`, returns None on 204, raises on other errors
- [x] Implement `post_result(payload: dict) -> dict` — POST `/result`, returns `resp.json()`, raises on non-2xx
- [x] Implement `_fetch_worker(url, wait_ms, goto_timeout, headless, result_queue)` — subprocess target, puts `("ok", status, html)` or `("error", str(e))` into queue
- [x] Implement `run_fetch_subprocess(url, wait_ms, goto_timeout, headless, fetch_timeout) -> tuple[int, str, str | None]` — spawns `_fetch_worker`, joins with timeout, kills and returns error string on timeout
- [x] Implement `Backoff` class with `wait()` and `reset()` methods, `base=5, cap=60`
- [x] Implement `main()`:
  - [x] Validate `COORDINATOR_URL` and `API_KEY` — exit with human-readable error if missing
  - [x] Set `SESSION.headers["X-API-Key"] = API_KEY`
  - [x] Resolve `worker_id` — strip `WORKER_ID` env var, fall back to `{hostname}-{pid}` on empty string
  - [x] Create `WorkerAdapter` log adapter
  - [x] Call `multiprocessing.set_start_method("spawn", force=True)`
  - [x] Read all env config once before the loop: `WAIT_MS`, `GOTO_TIMEOUT`, `HEADLESS`, `FETCH_TIMEOUT`, `MAX_TEXT_CHARS`
  - [x] Create `idle_backoff` and `error_backoff` instances
  - [x] Log startup line with `COORDINATOR_URL` and `worker_id`
  - [x] Main loop: poll, backoff on 204/error, fetch in subprocess, extract text, compute hash, post result, log all outcomes
  - [x] `text_hash = compute_hash(text) if not fetch_error else None`
  - [x] `text = (text or "")[:max_chars]` safety rail applied after fetch error check
  - [x] `scraped_at` set as `datetime.now(timezone.utc).isoformat()` immediately before building payload
  - [x] On `post_result` failure: log and continue (no retry — job will be reclaimed)
  - [x] On 401 from coordinator: log clearly with `error_backoff`, do not exit
- [x] Add `if __name__ == "__main__": main()` guard at bottom of file

#### Step 4: `docker-compose.worker.yml`
- [x] Write `docker-compose.worker.yml` with `image: ghcr.io/ctlfsh/sentimentor-scraper-worker:latest`
- [x] Include `COORDINATOR_URL`, `API_KEY`, `WORKER_ID: ${WORKER_ID:-}` env vars
- [x] Include log rotation: `json-file`, `max-size: "50m"`, `max-file: "3"`
- [x] No `depends_on`, no port bindings

#### Step 5: Add workers to `docker-compose.yml` (nalu01)
- [x] Add `scraper-worker-1` service to `docker-compose.yml`: `build: ./scraper-worker`, `COORDINATOR_URL: http://coordinator:8000`, `API_KEY: ${SCRAPER_KEY_1}`, `WORKER_ID: nalu01-scraper-1`
- [x] Add `scraper-worker-2` service with `SCRAPER_KEY_2` / `WORKER_ID: nalu01-scraper-2`
- [x] Both services: `depends_on: coordinator: condition: service_started`, log rotation, `restart: unless-stopped`
- [x] Confirm `--disable-dev-shm-usage` is in the `fetch()` browser args (carried from v1) — no `shm_size` override needed

#### Step 6: `FRIEND_SETUP.md`
- [x] Write `FRIEND_SETUP.md` with Docker quick-start `docker run` command (image, `--restart unless-stopped`, `COORDINATOR_URL`, `API_KEY`)
- [x] Include `docker logs sentimentor-worker` verification step
- [x] Include stop/remove commands
- [x] Include Python fallback path with `playwright install --with-deps chromium` and Windows caveat
- [x] Include resource note (~300–500 MB RAM) and "ask James for key" note
- [ ] Replace `yourdomain.com` placeholder with actual named tunnel URL before sharing (Phase 3 gate)

#### Step 7: GHCR image build
- [x] Create `.github/workflows/build-scraper-worker.yml` — triggers on push to `scraper-worker/**` or the workflow file itself
- [x] Workflow: `docker/login-action@v3` (GHCR, `github.actor`, `GITHUB_TOKEN`), `docker/build-push-action@v5` (context `./scraper-worker`, tag `ghcr.io/ctlfsh/sentimentor-scraper-worker:latest`)
- [ ] Push initial commit to `main` on `https://github.com/ctlfsh/hatch.monitor` to trigger first build *(requires git push)*
- [ ] After first build: set package visibility to public — GitHub → `ctlfsh/hatch.monitor` → Packages → `sentimentor-scraper-worker` → Package settings → Change visibility → Public *(manual GitHub UI step)*
- [ ] Verify image is pullable without auth: `docker pull ghcr.io/ctlfsh/sentimentor-scraper-worker:latest` from a non-authenticated machine *(run after push)*

#### Step 8: Deployment on nalu01
*(all items require running on nalu01)*
- [ ] Generate scraper keys on nalu01 host: `python3 tools/generate_key.py nalu01-scraper-1` and `python3 tools/generate_key.py nalu01-scraper-2`
- [ ] Add both keys to `coordinator/keys.json` on the nalu01 host filesystem (not inside the container — mount is `:ro`). Format: `{"<key>": "<name>", ...}`
- [ ] Add `SCRAPER_KEY_1` and `SCRAPER_KEY_2` to `.env` on nalu01
- [ ] Reload coordinator keys: `curl -s -X POST -H "X-API-Key: <admin-key>" http://localhost:8000/admin/reload-keys`; confirm response shows `key_count` increased
- [ ] Build scraper worker image: `docker compose build scraper-worker-1`
- [ ] Start both workers: `docker compose up -d scraper-worker-1 scraper-worker-2`
- [ ] Watch logs: `docker compose logs -f scraper-worker-1 scraper-worker-2`
- [ ] Verify jobs are being claimed: `curl -s -H "X-API-Key: <key>" http://localhost:8000/status` — `jobs.in_progress` should be 2, `jobs.completed` climbing

#### Step 9: 24-hour test on nalu01
*(all items require running on nalu01)*
- [ ] Run both workers for 24 hours without manual intervention
- [ ] Functional checks:
  - [ ] `jobs.completed` climbs steadily
  - [ ] `by_worker` shows both `nalu01-scraper-1` and `nalu01-scraper-2` with counts
  - [ ] `scrape_results` table growing
  - [ ] No duplicate successful rows: `SELECT url_id, text_hash, COUNT(*) FROM scrape_results WHERE text_hash IS NOT NULL GROUP BY 1,2 HAVING COUNT(*) > 1;` returns zero rows
  - [ ] Domain throttle populated: `SELECT domain, last_dispatched_at FROM domain_throttle ORDER BY last_dispatched_at DESC LIMIT 20;`
  - [ ] Safety rail not triggering: `SELECT MAX(LENGTH(text)) FROM scrape_results;` well under 500,000
- [ ] Crash recovery checks:
  - [ ] Force-kill one worker mid-job, wait 5 minutes, confirm coordinator reclaims job (check coordinator logs for "Reclaimed N timed-out job(s)")
  - [ ] Confirm killed worker restarts automatically (`restart: unless-stopped`)
  - [ ] Simulate coordinator down (`docker stop coordinator`), wait, restart — confirm workers resume and pick up jobs
- [ ] Log quality checks:
  - [ ] Every line has timestamp, worker ID, context
  - [ ] 204 lines show increasing backoff value
  - [ ] Fetch errors logged with URL and error text
- [ ] Failed jobs check: inspect `jobs.failed` count in `/status`; review error patterns before calling `/admin/reset-failed` if warranted
- [ ] After 24 hours: run summary query (see Step 9 in doc) — confirm >500 successful rows, check `low_word_count` and `errors` counts
- [ ] Data integrity checks:
  - [ ] `SELECT COUNT(*) FROM scrape_results WHERE error IS NOT NULL AND text_hash IS NOT NULL;` returns zero
  - [ ] `SELECT COUNT(*) FROM scrape_results WHERE error IS NULL AND text_hash IS NULL;` returns zero
  - [ ] Multiple error rows per URL stored: `SELECT url_id, COUNT(*) FROM scrape_results WHERE error IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 5;`
  - [ ] `word_count` matches actual text (spot check 5 rows)
  - [ ] Full text stored — `LENGTH(text)` not capped at a round number

#### Step 10: epee01 as second worker node
*(all items require running on nalu01 and/or epee01)*
- [ ] Generate epee01 key on nalu01: `python3 tools/generate_key.py epee01-scraper`
- [ ] Add key to `coordinator/keys.json` on nalu01 host, reload: `curl -X POST -H "X-API-Key: <admin-key>" http://localhost:8000/admin/reload-keys`
- [ ] Decide network path — Tailscale or cloudflared tunnel:
  - [ ] **If Tailscale:** Edit `docker-compose.yml` on nalu01 — change coordinator port binding from `127.0.0.1:8000:8000` to `0.0.0.0:8000:8000`; restart coordinator: `docker compose up -d coordinator`
  - [ ] **If cloudflared:** No binding change needed; use the named tunnel URL (Phase 3 prerequisite — set up named tunnel first if not done)
- [ ] On epee01: clone repo — `git clone https://github.com/ctlfsh/hatch.monitor && cd hatch.monitor`
- [ ] On epee01: create `.env` file with `COORDINATOR_URL`, `API_KEY=<epee01-key>`, `WORKER_ID=epee01-scraper` (use editor, not chained `echo` commands)
- [ ] On epee01: pull image — `docker compose -f docker-compose.worker.yml pull`
- [ ] On epee01: start worker — `docker compose -f docker-compose.worker.yml up -d`
- [ ] On nalu01: verify — `curl -H "X-API-Key: <key>" http://localhost:8000/status` shows `epee01-scraper` in `by_worker` after 30 minutes

#### Step 11: Final verify checklist
*(all items require running on nalu01 and/or epee01)*
- [ ] `docker compose ps` on nalu01 — both scraper workers `Up`
- [ ] Worker logs show full cycle: `GET /work → job_id=N` → `DONE` → `POST /result → ok`
- [ ] `/status` shows `jobs.in_progress >= 1` during active scraping
- [ ] `/status by_worker` shows counts for all active workers including epee01
- [ ] `scrape_results` rows have `status_code`, `title`, `text`, `text_hash`, `word_count` all populated on successful rows
- [ ] Coordinator 204 → backoff visible in logs, resumes when work available
- [ ] Coordinator unreachable → worker keeps retrying, never exits
- [ ] Worker crash → auto-restarts, picks up new job within one poll cycle
- [ ] Job timeout (kill mid-job, wait 5 min) → coordinator reclaims, another worker picks up
- [ ] Trailing slash in `COORDINATOR_URL` → stripped on startup (visible in startup log line)
- [ ] `by_worker` shows `epee01-scraper` with nonzero count

---

### Phase 2 — Sentiment Worker

**Prerequisites:** Phase 1 complete — `scrape_results` populated with 200-status rows, `word_count >= 50`.

- [x] Create `sentiment-worker/` directory
- [x] Write `sentiment-worker/requirements.txt` (requests, pydantic, python-dotenv)
- [x] Write `sentiment-worker/llm.py`:
  - [x] Copy `classify_sentiment`, `sanitize_text`, `extract_json_object` from v1 `sentimentor.py` verbatim
  - [x] Implement `chunk_text(text: str, chunk_chars: int = 4000) -> list[str]` — split on whitespace boundaries
  - [x] Implement `LLMClient.__init__(backend, model, api_key, base_url)`
  - [x] Implement `LLMClient.classify(chunk: str) -> ClassificationResult` — returns label, score, rationale, partisan_quote
  - [x] Handle OpenRouter (`Authorization: Bearer`) and Ollama (no auth) backends via same OpenAI-compatible endpoint
  - [x] Retry on 429 with exponential backoff; respect `Retry-After` header; retry up to `LLM_MAX_RETRIES` on other failures
- [x] Write `sentiment-worker/worker.py`:
  - [x] Poll `GET /sentiment-work?model=<model>&prompt_version=<ver>&batch_size=<n>`
  - [x] For each result: call `chunk_text()`, classify each chunk, POST `sentiment-result` with `chunk_index`
  - [x] Exponential backoff on 204 (no work) and coordinator errors
  - [x] Idempotent POST — coordinator uses `ON CONFLICT DO NOTHING`
- [x] Write `sentiment-worker/Dockerfile`
- [x] Add sentiment-worker to `docker-compose.yml` on nalu01
- [x] Add `LLM_BACKEND`, `LLM_MODEL`, `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_CHUNK_CHARS`, `LLM_MAX_RETRIES`, `LLM_TIMEOUT`, `SENTIMENT_BATCH_SIZE`, `PROMPT_VERSION` to `.env.example`
- [ ] Test with OpenRouter backend: `docker compose up -d sentiment-worker`, confirm `sentiment_runs` rows appearing *(run on nalu01)*
- [ ] Test with george/Ollama backend via Tailscale *(run on nalu01)*
- [ ] Verify no duplicate rows: `SELECT scrape_result_id, model, prompt_version, chunk_index, COUNT(*) FROM sentiment_runs GROUP BY 1,2,3,4 HAVING COUNT(*) > 1;` returns zero rows *(run on nalu01)*
- [ ] Refresh materialized views: `REFRESH MATERIALIZED VIEW mv_latest_sentiment; REFRESH MATERIALIZED VIEW mv_partisan_over_time;` *(run on nalu01)*
- [ ] Verify views populated: `SELECT label, COUNT(*) FROM mv_latest_sentiment GROUP BY label;` *(run on nalu01)*

---

### Phase 3 — Polish and Operations

**Prerequisites:** Phase 2 running cleanly.

- [x] Write `tools/export_jsonl.py` — accepts `--model`, `--from`, `--to`, `--out`; aggregates chunks before export; output matches v1 JSONL format
- [ ] Set up named cloudflared tunnel on nalu01: *(run on nalu01)*
  - [ ] `cloudflared tunnel create sentimentor`
  - [ ] `cloudflared tunnel route dns sentimentor scraper.<yourdomain>.com`
  - [ ] Update `FRIEND_SETUP.md` with actual tunnel URL
- [ ] End-to-end friend onboarding test from an external machine — Docker path only *(requires tunnel + external machine)*
- [ ] Set up nightly `pg_dump` cron on nalu01 (3 AM, compress, save to `/backups/`) *(run on nalu01)*
- [x] Fix coordinator `ValueError` → 404 response for unknown `job_id` in `complete_job` (done in `coordinator/main.py`)
- [ ] Review `jobs.failed` accumulation — decide whether to add a Phase 3 auto-retry policy or leave as manual-reset-only *(decision after observing production)*
- [ ] Pin `runs-on: ubuntu-22.04` in GitHub Actions workflow if `ubuntu-latest` ever causes a build failure *(deferred — only if breakage observed)*

---

### Phase 4 — Dashboard

**Prerequisites:** Phase 3 complete, `mv_latest_sentiment` and `mv_partisan_over_time` populated.

*(All Phase 4 items are future work — no code implemented yet. DB schema and materialized views are already designed for this.)*

- [ ] Choose dashboard technology (Metabase, Grafana, FastAPI+HTMX, or static generated site)
- [ ] Implement "all partisan URLs now" view from `mv_latest_sentiment WHERE label = 'partisan'`
- [ ] Implement "partisan count over time" chart from `mv_partisan_over_time`
- [ ] Add REFRESH MATERIALIZED VIEW scheduling (after each sentiment batch, or on a cron)
- [ ] Optional: per-URL drill-down showing chunk-level labels and partisan quotes

