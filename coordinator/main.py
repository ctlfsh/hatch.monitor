import asyncio
import hashlib
import json
import logging
import os
import signal
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Annotated, Literal

import asyncpg
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, BaseModel, Field, field_validator

import db

_worker_locations: dict[str, dict[str, object]] = json.loads(os.environ.get("WORKER_LOCATIONS", "{}"))
_schedule_hour: int = int(os.environ.get("SCHEDULE_HOUR", 13))
MAX_SCRAPE_ATTEMPTS: int = int(os.environ.get("MAX_SCRAPE_ATTEMPTS", 3))
MIN_CYCLE_GAP_HOURS: float = float(os.environ.get("MIN_CYCLE_GAP_HOURS") or 6)
_raw_cycle_limit = os.environ.get("CYCLE_URL_LIMIT")
_cycle_url_limit: int | None = int(_raw_cycle_limit) if _raw_cycle_limit else None
SENTIMENT_MODEL: str = os.environ.get("SENTIMENT_MODEL", "google/gemma-4-31b-it")
CONTENT_CHECK_VERSION: str = os.environ.get("CONTENT_CHECK_VERSION", "off").strip()
MAX_BODY_BYTES = 8_000_000  # a page of MAX_TEXT_CHARS, escaped
MAX_CLOCK_DRIFT = timedelta(minutes=10)
MAX_SENTIMENT_ATTEMPTS: int = int(os.environ.get("MAX_SENTIMENT_ATTEMPTS", 5))
STATUS_CACHE_SECONDS: float = float(os.environ.get("STATUS_CACHE_SECONDS", 10))
JOB_TIMEOUT_SECONDS: int = int(os.environ.get("JOB_TIMEOUT_SECONDS", 300))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("coordinator")

KEYS_FILE = Path(os.environ.get("KEYS_FILE", "/app/keys.json"))
VALID_ROLES = {"admin", "scraper", "sentiment"}


def stored_prompt_version(prompt_version: str, thinking: str, findings_version: str, slogans_version: str = "") -> str:
    """The version the sentiment worker reports with these settings (reported_prompt_version in its worker.py)."""
    v = f"{prompt_version}+think" if thinking.strip().lower() in {"on", "true", "1"} else prompt_version
    added = (findings_version.strip(), slogans_version.strip().lower())  # the worker lowercases the slogan list
    return "+".join([v, *(part for part in added if part.lower() not in {"", "off"})])


SENTIMENT_VERSION = stored_prompt_version(os.environ.get("PROMPT_VERSION", "v1"), os.environ.get("LLM_THINKING", ""),
                                          os.environ.get("FINDINGS_VERSION", "off"),
                                          os.environ.get("SLOGANS_VERSION", "off"))


@dataclass(frozen=True)
class Caller:
    name: str
    role: str


@dataclass
class WorkerState:
    url: str | None
    action: str
    updated_at: datetime


api_keys: dict[str, Caller] = {}
_worker_state: dict[str, WorkerState] = {}


def _normalize_entry(value: object) -> Caller | None:
    if isinstance(value, str):
        role = "admin" if value == "admin" else "sentiment" if value.startswith("sentiment") else "scraper"
        log.warning("keys.json legacy entry for %r — inferred role=%s; migrate to {name, role}", value, role)
        return Caller(name=value, role=role)
    if isinstance(value, dict):
        name, role = value.get("name"), value.get("role")
        if isinstance(name, str) and name and role in VALID_ROLES:
            return Caller(name=name, role=str(role))
    log.error("keys.json: invalid entry %r — skipped", value)
    return None


def reload_keys(*_: object) -> None:
    global api_keys
    raw: dict[str, object] = json.loads(KEYS_FILE.read_text()) if KEYS_FILE.exists() else {}
    loaded: dict[str, Caller] = {}
    for key, value in raw.items():
        if not key.strip():  # a request without the header would match it
            log.error("keys.json: empty key for %r — skipped", value)
            continue
        caller = _normalize_entry(value)
        if caller is not None:
            loaded[key] = caller
    api_keys = loaded
    log.info("Keys reloaded: %d key(s) %s", len(api_keys),
             sorted(f"{c.name}:{c.role}" for c in api_keys.values()))


def reload_keys_on_signal(*_: object) -> None:
    """SIGHUP runs this in the middle of whatever the server is doing, so no error may escape into it."""
    try:
        reload_keys()
    except Exception:
        log.exception("Keys not reloaded from %s; keeping the %d key(s) loaded before", KEYS_FILE, len(api_keys))


signal.signal(signal.SIGHUP, reload_keys_on_signal)


async def reclaim_loop():
    while True:
        await asyncio.sleep(60)
        try:
            n = await db.reclaim_timed_out_jobs(app.state.pool, JOB_TIMEOUT_SECONDS)
            if n:
                log.warning("Deleted %d timed-out job(s)", n)
        except Exception:
            log.exception("reclaim_loop error")


@asynccontextmanager
async def lifespan(app: FastAPI):
    pool = await db.get_pool()
    app.state.pool = pool
    reload_keys()
    # Invariant: JOB_TIMEOUT_SECONDS must exceed the scrapers' FETCH_TIMEOUT plus ~60s of overhead,
    # or slow but legitimate fetches are reclaimed and their results 404.
    log.info("Job reclaim window: %ds", JOB_TIMEOUT_SECONDS)
    # Only a missing table means no cycle. Any other error stops the start: with no cycle, results would be
    # stored outside it and the scheduler would start another at once.
    try:
        state = await db.get_cycle_state(pool)
    except asyncpg.UndefinedTableError:
        log.warning("cycle_state table not found — cycle_started_at set to None")
        state = None
    app.state.cycle_started_at = state['cycle_started_at'] if state else None
    log.info("Cycle state loaded: cycle_started_at=%s", app.state.cycle_started_at)
    log.info("Accepting labels from model=%s prompt_version=%s content_check=%s",
             SENTIMENT_MODEL, SENTIMENT_VERSION, CONTENT_CHECK_VERSION)
    asyncio.create_task(reclaim_loop())
    yield
    await db.close_pool()


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def check_before_reading(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    """Refuse unknown callers and oversized requests before their body is read."""
    if request.method == "POST":
        if request.headers.get("X-API-Key", "") not in api_keys:
            return JSONResponse({"detail": "Invalid or missing API key"}, status_code=401)
        length = request.headers.get("Content-Length", "0" if "Transfer-Encoding" not in request.headers else "")
        if not length.isdigit() or int(length) > MAX_BODY_BYTES:
            return JSONResponse({"detail": "Request too large, or its size is not given"}, status_code=413)
    return await call_next(request)


def require_role(*roles: str):
    """Dependency: a known key whose role is in roles (admin is always allowed)."""
    async def dep(request: Request) -> Caller:
        caller = api_keys.get(request.headers.get("X-API-Key", ""))
        if caller is None:
            raise HTTPException(status_code=401, detail="Invalid or missing API key")
        if caller.role != "admin" and caller.role not in roles:
            raise HTTPException(status_code=403, detail=f"role '{caller.role}' may not call this endpoint")
        return caller
    return dep


_status_cache: dict[str, float | dict[str, object] | None] = {"at": 0.0, "data": None}
_status_lock = asyncio.Lock()


def _cached() -> dict[str, object] | None:
    data, at = _status_cache["data"], _status_cache["at"]
    if isinstance(data, dict) and isinstance(at, float) and time.monotonic() - at < STATUS_CACHE_SECONDS:
        return data
    return None


async def cached_status() -> dict[str, object]:
    """At most one get_status query per STATUS_CACHE_SECONDS, however many callers."""
    hit = _cached()
    if hit is not None:
        return hit
    async with _status_lock:
        hit = _cached()
        if hit is not None:
            return hit
        data = await db.get_status(
            app.state.pool,
            cycle_started_at=app.state.cycle_started_at,
            max_scrape_attempts=MAX_SCRAPE_ATTEMPTS,
            sentiment_model=SENTIMENT_MODEL,
            sentiment_prompt_version=SENTIMENT_VERSION,
            max_sentiment_attempts=MAX_SENTIMENT_ATTEMPTS,
        )
        _status_cache.update(at=time.monotonic(), data=data)
        return data


def invalidate_status_cache() -> None:
    _status_cache["at"] = 0.0


def next_run_utc() -> str:
    now = datetime.now(timezone.utc)
    target = now.replace(hour=_schedule_hour, minute=0, second=0, microsecond=0)
    if now >= target:
        target += timedelta(days=1)
    return target.isoformat()


def require_configured(model: str, version: str, expected: str) -> None:
    """The site follows the newest labels and checks, so only the configured model and prompt may add any."""
    if (model, version) != (SENTIMENT_MODEL, expected):
        raise HTTPException(status_code=409, detail=f"expected {SENTIMENT_MODEL} {expected}, got {model} {version}")


# ── request / response models ────────────────────────────────────────────────

def storable(s: str) -> str:
    """Postgres cannot store NUL, and a lone surrogate (a page's broken UTF-16) cannot be encoded at all."""
    return s.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


Text = Annotated[str, AfterValidator(storable)]


class HeartbeatPayload(BaseModel):
    worker_id: str | None = None  # ignored: identity is the key's name
    url: str | None = Field(default=None, max_length=500)
    action: Literal["scraping", "analyzing", "checking", "waiting"]

    @field_validator("url")
    @classmethod
    def http_only(cls, v: str | None) -> str | None:
        if v is not None and not v.startswith(("http://", "https://")):
            raise ValueError("url must be http(s)")
        return v


class ScrapeResult(BaseModel):
    job_id: int
    status_code: int
    title: Text | None = None
    text: Text | None = None
    word_count: int = 0
    scraped_at: datetime
    error: Text | None = None
    warning: Text | None = None
    final_url: str | None = Field(default=None, max_length=2000)


class Finding(BaseModel):
    quote: Text = Field(min_length=1, max_length=500)
    type: Literal["party", "slogan", "attack_previous_admin", "attack_opponents_or_press", "inflammatory", "praise",
                  "presidential_branding"]


class ChunkResult(BaseModel):
    chunk_index: int = Field(ge=0)
    label: Literal["partisan", "neutral"]
    score: float
    rationale: Text
    partisan_quote: Text | None = None
    findings: list[Finding] | None = Field(default=None, max_length=10)


class SentimentBatch(BaseModel):
    scrape_result_id: int
    model: str
    prompt_version: str
    chunks: list[ChunkResult] = Field(min_length=1)


class ContentCheck(BaseModel):
    scrape_result_id: int
    kind: Literal["content", "blocked", "error", "maintenance", "login", "archived", "placeholder", "empty"]
    reason: Text = Field(default="", max_length=1000)


class ContentCheckBatch(BaseModel):
    model: str
    check_version: str
    checks: list[ContentCheck] = Field(min_length=1)


class SentimentFailure(BaseModel):
    scrape_result_id: int
    model: str
    prompt_version: str
    error: Text = Field(max_length=1000)


# ── endpoints ─────────────────────────────────────────────────────────────────

@app.get("/healthz")
async def healthz():
    await app.state.pool.fetchval("SELECT count(*) FROM cycle_state")
    return {"ok": True}


@app.get("/public/status")
async def get_public_status(response: Response):
    status = await cached_status()
    raw_by_worker = status["by_worker"]
    by_worker: dict[str, object] = raw_by_worker if isinstance(raw_by_worker, dict) else {}

    now = datetime.now(timezone.utc)
    workers = []
    for worker_id in sorted(set(by_worker.keys()) | set(_worker_state.keys())):
        entry: dict[str, object] = {"id": worker_id, "completed": by_worker.get(worker_id, 0)}

        loc = _worker_locations.get(worker_id)
        if loc:
            entry["lat"] = loc["lat"]
            entry["lon"] = loc["lon"]
            entry["label"] = loc.get("label", worker_id)

        state = _worker_state.get(worker_id)
        if state and (now - state.updated_at).total_seconds() < 180:
            entry["current_url"] = state.url
            entry["action"] = state.action
        else:
            entry["current_url"] = None
            entry["action"] = "waiting"
        workers.append(entry)

    cycle_started_at = app.state.cycle_started_at
    response.headers["Cache-Control"] = f"public, max-age={int(STATUS_CACHE_SECONDS)}"
    return {
        "jobs": status["jobs"],
        "urls_awaiting": status["urls_awaiting"],
        "this_run": status["this_run"],
        "all_time": status["all_time"],
        "scrape_results": status["scrape_results"],
        "sentiment_runs": status["sentiment_runs"],
        "sentiment_failing": status["sentiment_failing"],
        "last_scrape_at": status["last_scrape_at"],
        "cycle_started_at": cycle_started_at.isoformat() if cycle_started_at else None,
        "next_run_at": next_run_utc(),
        "workers": workers,
    }


@app.post("/heartbeat")
async def post_heartbeat(
    payload: HeartbeatPayload,
    caller: Caller = Depends(require_role("scraper", "sentiment")),
):
    _worker_state[caller.name] = WorkerState(url=payload.url, action=payload.action,
                                             updated_at=datetime.now(timezone.utc))
    log.info("worker=%s POST /heartbeat action=%s", caller.name, payload.action)
    return {"ok": True}


@app.get("/work")
async def get_work(
    caller: Caller = Depends(require_role("scraper")),
):
    worker_name = caller.name
    job = await db.claim_job(app.state.pool, worker_name, MAX_SCRAPE_ATTEMPTS)
    if job is None:
        log.info("worker=%s GET /work → 204", worker_name)
        return Response(status_code=204)
    log.info("worker=%s GET /work → job_id=%d url=%s", worker_name, job["job_id"], job["url"])
    return job


@app.post("/result")
async def post_result(
    payload: ScrapeResult,
    caller: Caller = Depends(require_role("scraper")),
):
    worker_name = caller.name
    # Pages with the same hash are merged on the site, so it is worked out here, not taken from the worker.
    text_hash = None
    if payload.error is None:
        if not payload.text:
            raise HTTPException(status_code=422, detail="a result needs a text or an error")
        text_hash = hashlib.sha256(payload.text.encode()).hexdigest()[:16]
    now = datetime.now(timezone.utc)
    scraped_at = payload.scraped_at if payload.scraped_at.tzinfo else payload.scraped_at.replace(tzinfo=timezone.utc)
    if abs(now - scraped_at) > MAX_CLOCK_DRIFT:
        scraped_at = now
    try:
        scrape_result_id = await db.complete_job(
            app.state.pool,
            payload.job_id,
            payload.status_code,
            payload.title,
            payload.text,
            payload.word_count,
            text_hash,
            payload.error,
            scraped_at,
            worker_name=worker_name,
            cycle_started_at=app.state.cycle_started_at,
            warning=payload.warning,
            owner=None if caller.role == "admin" else caller.name,
            final_url=payload.final_url,
        )
    except db.JobOwnershipError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    log.info("worker=%s POST /result job_id=%d scrape_result_id=%s", worker_name, payload.job_id, scrape_result_id)
    return {"ok": True, "scrape_result_id": scrape_result_id}


@app.get("/content-check-work")
async def get_content_check_work(
    model: str,
    check_version: str,
    batch_size: int = 20,
    caller: Caller = Depends(require_role("sentiment")),
):
    require_configured(model, check_version, CONTENT_CHECK_VERSION)
    rows = await db.get_unchecked_scrapes(app.state.pool, model, check_version, batch_size)
    if not rows:
        return Response(status_code=204)
    log.info("worker=%s GET /content-check-work model=%s → %d item(s)", caller.name, model, len(rows))
    return rows


@app.post("/content-check-batch")
async def post_content_check_batch(
    payload: ContentCheckBatch,
    caller: Caller = Depends(require_role("sentiment")),
):
    require_configured(payload.model, payload.check_version, CONTENT_CHECK_VERSION)
    inserted = await db.insert_content_checks(app.state.pool, payload.model, payload.check_version, payload.checks)
    not_content = sum(c.kind != "content" for c in payload.checks)
    log.info("worker=%s POST /content-check-batch checks=%d not_content=%d inserted=%d",
             caller.name, len(payload.checks), not_content, inserted)
    invalidate_status_cache()
    return {"ok": True, "inserted": inserted}


@app.get("/sentiment-work")
async def get_sentiment_work(
    model: str,
    prompt_version: str,
    batch_size: int = 20,
    caller: Caller = Depends(require_role("sentiment")),
):
    worker_name = caller.name
    require_configured(model, prompt_version, SENTIMENT_VERSION)
    rows = await db.get_unclassified_scrapes(app.state.pool, model, prompt_version, batch_size,
                                            max_attempts=MAX_SENTIMENT_ATTEMPTS)
    if not rows:
        log.info("worker=%s GET /sentiment-work model=%s → 204", worker_name, model)
        return Response(status_code=204)
    log.info("worker=%s GET /sentiment-work model=%s → %d item(s)", worker_name, model, len(rows))
    return rows


@app.post("/sentiment-result-batch")
async def post_sentiment_batch(
    payload: SentimentBatch,
    caller: Caller = Depends(require_role("sentiment")),
):
    worker_name = caller.name
    require_configured(payload.model, payload.prompt_version, SENTIMENT_VERSION)
    idx = sorted(c.chunk_index for c in payload.chunks)
    if idx != list(range(len(payload.chunks))):
        raise HTTPException(status_code=422, detail="chunk_index values must be exactly 0..n-1")
    inserted = await db.insert_sentiment_batch(
        app.state.pool, payload.scrape_result_id, payload.model, payload.prompt_version, payload.chunks)
    log.info("worker=%s POST /sentiment-result-batch scrape_result_id=%d chunks=%d inserted=%d",
             worker_name, payload.scrape_result_id, len(payload.chunks), inserted)
    return {"ok": True, "inserted": inserted}


@app.post("/sentiment-failure")
async def post_sentiment_failure(
    payload: SentimentFailure,
    caller: Caller = Depends(require_role("sentiment")),
):
    worker_name = caller.name
    require_configured(payload.model, payload.prompt_version, SENTIMENT_VERSION)
    await db.record_sentiment_failure(
        app.state.pool, payload.scrape_result_id, payload.model, payload.prompt_version, payload.error)
    log.warning("worker=%s POST /sentiment-failure scrape_result_id=%d error=%s",
                worker_name, payload.scrape_result_id, payload.error[:200])
    return {"ok": True}


@app.get("/status")
async def get_status(caller: Caller = Depends(require_role("scraper", "sentiment"))):
    status = await cached_status()
    log.info("worker=%s GET /status", caller.name)
    return status


@app.post("/admin/reload-keys")
async def admin_reload_keys(caller: Caller = Depends(require_role())):
    reload_keys()
    log.info("worker=%s POST /admin/reload-keys key_count=%d", caller.name, len(api_keys))
    return {"ok": True, "key_count": len(api_keys)}


@app.post("/admin/start-cycle")
async def admin_start_cycle(
    limit: int | None = None,
    started_by: str = "manual",
    force: bool = False,
    caller: Caller = Depends(require_role()),
):
    last = app.state.cycle_started_at
    if not force and last is not None:
        hours = (datetime.now(timezone.utc) - last).total_seconds() / 3600
        if hours < MIN_CYCLE_GAP_HOURS:
            raise HTTPException(status_code=409, detail=(
                f"last cycle started {hours:.1f}h ago; cycles under {MIN_CYCLE_GAP_HOURS:g}h apart can get us "
                "blocked by the sites. Add force=true to start anyway."))
    effective_limit = limit if limit is not None else _cycle_url_limit
    count, paused, cycle_started_at = await db.start_cycle(
        app.state.pool, limit=effective_limit, started_by=started_by
    )
    app.state.cycle_started_at = cycle_started_at
    invalidate_status_cache()
    log.info("worker=%s POST /admin/start-cycle urls_activated=%d urls_paused=%d limit=%s started_by=%s",
             caller.name, count, paused, effective_limit, started_by)
    return {"ok": True, "urls_activated": count, "urls_paused": paused}
