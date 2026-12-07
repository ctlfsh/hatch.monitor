# Feature: Enhanced System Status

## Goal

Enrich the status modal on hatch.watch with:
1. **Last scrape / Next run timestamps** — when the most recent scrape happened and when the next scheduler run is
2. **Per-worker current activity** — what URL each scraper is currently working on
3. **Classifier status** — what the sentiment worker is currently analyzing, or "waiting"

---

## Overview of Changes

### Backend (coordinator)
- Add a `/heartbeat` POST endpoint — workers call this to report their current activity
- Hold heartbeat state in memory (no DB needed)
- Read `SCHEDULE_HOUR` env var (default 13) so `next_run_at` stays in sync with the scheduler
- Extend `/public/status` to include:
  - `last_scrape_at` — timestamp of most recent scrape result (`MAX(scraped_at)` from `scrape_results`)
  - `next_run_at` — next occurrence of `SCHEDULE_HOUR`:00 UTC
  - `workers[]` — add `current_url` and `action` fields per worker

### Backend (scraper worker)
- POST to `/heartbeat` at the start of each fetch with `{worker_id, url, action: "scraping"}`
- POST to `/heartbeat` when idle with `{worker_id, url: null, action: "waiting"}`

### Backend (sentiment worker)
- POST to `/heartbeat` **per item inside the batch loop** with `{worker_id, url, action: "analyzing"}`
- POST to `/heartbeat` when idle (no work) with `{worker_id, url: null, action: "waiting"}`
- Add `WORKER_ID` env var; code reads it with `os.environ.get("WORKER_ID", socket.gethostname())`

### Frontend (index.html)
- Show `Last scrape: <timestamp>` and `Next run: <timestamp>` in the modal header area
- Worker table: add "Current activity" column — "scraping url", "analyzing url", or "waiting"
- Classifier appears as a normal row in the worker table; "Jobs completed" shows "—" (inferred from worker ID containing "sentiment")

### Repo config
- `docker-compose.yml` — pass `SCHEDULE_HOUR` to coordinator so `next_run_at` stays in sync
- `.env.example` — add `nalu01-sentiment-1` example to `WORKER_LOCATIONS`

---

## Detailed Implementation

### 1. Coordinator — in-memory heartbeat store

In `coordinator/main.py`, add a module-level dict and schedule hour:

```python
_worker_state: dict = {}
# Structure: { worker_id: { "url": str|None, "action": str, "updated_at": datetime } }

_schedule_hour: int = int(os.environ.get("SCHEDULE_HOUR", 13))
```

### 2. Coordinator — Heartbeat request model

```python
class HeartbeatPayload(BaseModel):
    worker_id: str
    url: str | None = None
    action: str  # "scraping", "analyzing", "waiting"
```

### 3. Coordinator — POST /heartbeat endpoint

```python
@app.post("/heartbeat")
async def post_heartbeat(
    payload: HeartbeatPayload,
    worker_name: str = Depends(require_api_key),
):
    _worker_state[payload.worker_id] = {
        "url": payload.url,
        "action": payload.action,
        "updated_at": datetime.utcnow(),
    }
    return {"ok": True}
```

- Requires API key (same auth as other endpoints) — intentional, no public writes
- Updates in-memory state only — no DB write
- `updated_at` used to detect stale workers (>180s = probably crashed, show as "waiting")
- State is lost on coordinator restart but recovers within one scrape cycle (~5–10s)

### 4. Coordinator — GET /public/status changes

#### Add `last_scrape_at` query to `db.get_status()`

In `coordinator/db.py`, add to `get_status()`:

```python
last_scrape_at = await conn.fetchval(
    "SELECT MAX(scraped_at) FROM scrape_results"
)
```

Return it in the status dict:
```python
'last_scrape_at': last_scrape_at.isoformat() if last_scrape_at else None,
```

#### Compute `next_run_at` in `main.py`

Reads `_schedule_hour` so it stays in sync with the scheduler's `SCHEDULE_HOUR` env var. The schedule is 13:00 UTC (3:00 AM HST):

```python
def next_run_utc() -> str:
    now = datetime.now(timezone.utc)
    target = now.replace(hour=_schedule_hour, minute=0, second=0, microsecond=0)
    if now >= target:
        target += timedelta(days=1)
    return target.isoformat()
```

#### Merge heartbeat state into workers list

In `get_public_status()`, merge heartbeat state into the workers list. Stale threshold is 180 seconds (3 minutes) — buffer beyond the 120s fetch timeout so a slow-URL scrape doesn't falsely appear as "waiting":

```python
all_worker_ids = set(by_worker.keys()) | set(_worker_state.keys())

workers = []
for worker_id in all_worker_ids:
    completed = by_worker.get(worker_id, 0)
    entry = {"id": worker_id, "completed": completed}

    loc = _worker_locations.get(worker_id)
    if loc:
        entry["lat"] = loc["lat"]
        entry["lon"] = loc["lon"]
        entry["label"] = loc.get("label", worker_id)

    state = _worker_state.get(worker_id)
    if state:
        age = (datetime.utcnow() - state["updated_at"]).total_seconds()
        if age < 180:  # stale after 3 minutes
            entry["current_url"] = state["url"]
            entry["action"] = state["action"]
        else:
            entry["current_url"] = None
            entry["action"] = "waiting"
    else:
        entry["current_url"] = None
        entry["action"] = "waiting"

    workers.append(entry)
```

Full updated response:
```python
return {
    "jobs": status["jobs"],
    "scrape_results": status["scrape_results"],
    "sentiment_runs": status["sentiment_runs"],
    "last_scrape_at": status["last_scrape_at"],
    "next_run_at": next_run_utc(),
    "workers": workers,
}
```

#### Pass `SCHEDULE_HOUR` to coordinator in `docker-compose.yml`

```yaml
coordinator:
  environment:
    SCHEDULE_HOUR: ${SCHEDULE_HOUR:-13}
```

---

### 5. Scraper worker — heartbeat calls

In `scraper-worker/worker.py`, add a `post_heartbeat()` function:

```python
def post_heartbeat(worker_id: str, url: str | None, action: str):
    try:
        SESSION.post(
            f"{COORDINATOR_URL}/heartbeat",
            json={"worker_id": worker_id, "url": url, "action": action},
            timeout=5,
        )
    except Exception:
        pass  # heartbeat is best-effort, never block the worker
```

Call it in the main loop:

- Before `run_fetch_subprocess()`:
  ```python
  post_heartbeat(worker_id, url, "scraping")
  ```
- After posting result (about to poll again):
  ```python
  post_heartbeat(worker_id, None, "waiting")
  ```
- When `get_work()` returns None (no work):
  ```python
  post_heartbeat(worker_id, None, "waiting")
  ```

---

### 6. Sentiment worker — heartbeat calls

In `sentiment-worker/worker.py`, add the same `post_heartbeat()` function.

Add `worker_id` to `main()`:
```python
import socket
worker_id = os.environ.get("WORKER_ID", socket.gethostname())
```

Call heartbeat **per item inside the batch loop** so the displayed URL stays current as the worker moves through each item. The heartbeat fires before the LLM call so the URL is shown while the model is running:

```python
for item in batch:
    url = item.get("url", "")
    post_heartbeat(worker_id, url, "analyzing")
    # ... existing classify logic ...
```

After the batch finishes or when there is no work:
```python
post_heartbeat(worker_id, None, "waiting")
```

Add `WORKER_ID` to sentiment worker environment in `docker-compose.yml`:
```yaml
WORKER_ID: nalu01-sentiment-1
```

Add `nalu01-sentiment-1` to `WORKER_LOCATIONS` in `.env` on nalu01 (manual step — not in repo):
```json
"nalu01-sentiment-1": {"lat": 21.3364, "lon": -158.0654, "label": "Kapolei"}
```

---

### 7. Frontend — modal updates

#### Schedule row (above the stats grid)

Add a small schedule info bar inside the modal, between the `<h2>` and the stats grid:

```html
<div id="status-schedule">
  <span id="stat-lastrun">Last scrape: —</span>
  <span id="stat-nextrun">Next run: —</span>
</div>
```

CSS:
```css
#status-schedule {
  display: flex;
  gap: 2rem;
  font-size: 0.8rem;
  color: #666;
  margin-bottom: 1.25rem;
}
```

#### Worker table — add Current Activity column

The worker table shows all active workers — both scrapers and the classifier — in a single unified table. The classifier appears as its own row, identical format to scrapers.

Update the table header:
```html
<tr><th>Worker</th><th>Location</th><th>Jobs completed</th><th>Current activity</th></tr>
```

In `fetchStatus()`, update the row builder. For the "Jobs completed" cell, infer from the worker ID: if it contains `"sentiment"`, show "—" instead of a number:

```javascript
const action = w.action || 'waiting';
const activity = action === 'waiting'
  ? '<span style="color:#aaa">waiting</span>'
  : `${action} <span style="font-size:0.8em;color:#555">${escHtml(w.current_url || '')}</span>`;
const jobsCell = w.id.includes('sentiment') ? '—' : w.completed.toLocaleString();
tr.innerHTML = `<td>${escHtml(w.id)}</td><td>${escHtml(w.label || '—')}</td><td>${jobsCell}</td><td>${activity}</td>`;
```

#### Populate schedule fields in fetchStatus()

```javascript
if (d.last_scrape_at) {
  document.getElementById('stat-lastrun').textContent =
    'Last scrape: ' + new Date(d.last_scrape_at).toLocaleString();
}
if (d.next_run_at) {
  document.getElementById('stat-nextrun').textContent =
    'Next run: ' + new Date(d.next_run_at).toLocaleString();
}
```

---

## Files Changed

| File | Change |
|------|--------|
| `coordinator/main.py` | Add `_worker_state`, `_schedule_hour`, `HeartbeatPayload`, `POST /heartbeat`, `next_run_utc()`, update `get_public_status()` |
| `coordinator/db.py` | Add `last_scrape_at` query to `get_status()` |
| `scraper-worker/worker.py` | Add `post_heartbeat()`, call before fetch and after posting result |
| `sentiment-worker/worker.py` | Add `worker_id`, add `post_heartbeat()`, call per item and when idle |
| `docker-compose.yml` | Add `SCHEDULE_HOUR` to coordinator env; add `WORKER_ID: nalu01-sentiment-1` to sentiment worker |
| `.env.example` | Add `nalu01-sentiment-1` example to `WORKER_LOCATIONS` comment |
| `index.html` (epee01/archive) | Add schedule bar, Current Activity column, "—" for sentiment jobs count, populate in `fetchStatus()` |

---

## Todo

### Phase 1 — Coordinator: heartbeat infrastructure
- [x] `coordinator/main.py` — add `_worker_state: dict = {}` module-level dict
- [x] `coordinator/main.py` — add `_schedule_hour: int = int(os.environ.get("SCHEDULE_HOUR", 13))` module-level var
- [x] `coordinator/main.py` — add `HeartbeatPayload` Pydantic model (`worker_id`, `url`, `action`)
- [x] `coordinator/main.py` — add `POST /heartbeat` endpoint: write to `_worker_state`, require API key, return `{"ok": True}`

### Phase 2 — Coordinator: public status extensions
- [x] `coordinator/db.py` — add `last_scrape_at = await conn.fetchval("SELECT MAX(scraped_at) FROM scrape_results")` to `get_status()`
- [x] `coordinator/db.py` — return `last_scrape_at` in the status dict
- [x] `coordinator/main.py` — add `next_run_utc()` helper that computes next occurrence of `_schedule_hour`:00 UTC
- [x] `coordinator/main.py` — update `get_public_status()`: replace current worker-building loop with merged heartbeat+by_worker loop (stale threshold 180s)
- [x] `coordinator/main.py` — update `get_public_status()` return value to include `last_scrape_at` and `next_run_at`

### Phase 3 — Config: docker-compose + env example
- [x] `docker-compose.yml` — add `SCHEDULE_HOUR: ${SCHEDULE_HOUR:-13}` to coordinator environment block
- [x] `docker-compose.yml` — add `WORKER_ID: nalu01-sentiment-1` to sentiment worker environment block
- [x] `.env.example` — update the `WORKER_LOCATIONS` comment to include `nalu01-sentiment-1` as an example entry

### Phase 4 — Scraper worker: heartbeat calls
- [x] `scraper-worker/worker.py` — add `post_heartbeat(worker_id, url, action)` function (fire-and-forget, swallows exceptions)
- [x] `scraper-worker/worker.py` — call `post_heartbeat(worker_id, url, "scraping")` before `run_fetch_subprocess()`
- [x] `scraper-worker/worker.py` — call `post_heartbeat(worker_id, None, "waiting")` after posting result
- [x] `scraper-worker/worker.py` — call `post_heartbeat(worker_id, None, "waiting")` when `get_work()` returns None

### Phase 5 — Sentiment worker: worker_id + heartbeat calls
- [x] `sentiment-worker/worker.py` — add `import socket` at top
- [x] `sentiment-worker/worker.py` — add `worker_id = os.environ.get("WORKER_ID", socket.gethostname())` in `main()`
- [x] `sentiment-worker/worker.py` — add `post_heartbeat(worker_id, url, action)` function (same pattern as scraper)
- [x] `sentiment-worker/worker.py` — call `post_heartbeat(worker_id, url, "analyzing")` per item at top of `for item in batch` loop
- [x] `sentiment-worker/worker.py` — call `post_heartbeat(worker_id, None, "waiting")` after batch finishes
- [x] `sentiment-worker/worker.py` — call `post_heartbeat(worker_id, None, "waiting")` when no work available

### Phase 6 — Frontend: modal updates
- [x] `index.html` — add `#status-schedule` CSS block (flex, gap, font-size, color, margin-bottom)
- [x] `index.html` — add schedule bar HTML (`<div id="status-schedule">`) between modal `<h2>` and stats grid
- [x] `index.html` — update worker table header to add "Current activity" column (4 columns total)
- [x] `index.html` — update `fetchStatus()` row builder: add `jobsCell` logic ("—" if worker ID contains "sentiment"), add `activity` cell
- [x] `index.html` — update `fetchStatus()` to populate `stat-lastrun` from `d.last_scrape_at`
- [x] `index.html` — update `fetchStatus()` to populate `stat-nextrun` from `d.next_run_at`

### Phase 7 — Deploy
- [ ] Commit all changed files: `coordinator/main.py`, `coordinator/db.py`, `scraper-worker/worker.py`, `sentiment-worker/worker.py`, `docker-compose.yml`, `.env.example`
- [ ] Push to git remote
- [ ] On nalu01: `git pull`
- [ ] On nalu01 (manual): add `nalu01-sentiment-1` entry to `WORKER_LOCATIONS` in `.env` — this file is gitignored and must be edited by hand
- [ ] On nalu01: `docker compose up -d --force-recreate coordinator scraper-worker-1 scraper-worker-2 sentiment-worker`
- [ ] Copy updated `index.html` to epee01 at `/home/wikiwiki/wrangling/sentimentor-web/site/`
- [ ] Verify: open status modal, confirm "Last scrape" and "Next run" timestamps appear
- [ ] Verify: confirm scraper rows show "scraping url" activity
- [ ] Verify: confirm sentiment worker row appears with "analyzing url" or "waiting"
- [ ] Verify: confirm sentiment worker "Jobs completed" shows "—"
