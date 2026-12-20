import logging
import os
import socket
import sys
import time
from dataclasses import dataclass, replace

import requests
from dotenv import load_dotenv

from llm import (ClassificationResult, ContentCheckResult, LLMClient, LLMContentError, LLMRejectedError, LLMSystemError,
                 checked_quote, chunk_text)
from slogans import VERSION as SLOGANS
from slogans import ChunkLabel, slogan_hits, with_slogans

load_dotenv()

# ---------------------------------------------------------------------------
# Module-level config
# ---------------------------------------------------------------------------

COORDINATOR_URL = os.environ.get("COORDINATOR_URL", "").rstrip("/")
API_KEY         = os.environ.get("API_KEY", "")

SESSION = requests.Session()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("sentiment-worker")


# ---------------------------------------------------------------------------
# Backoff
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# Coordinator calls
# ---------------------------------------------------------------------------

def get_sentiment_work(model: str, prompt_version: str, batch_size: int) -> list[dict] | None:
    resp = SESSION.get(
        f"{COORDINATOR_URL}/sentiment-work",
        params={"model": model, "prompt_version": prompt_version, "batch_size": batch_size},
        timeout=15,
    )
    if resp.status_code == 204:
        return None
    resp.raise_for_status()
    return resp.json()


def post_sentiment_batch(payload: dict[str, object]) -> dict[str, object]:
    resp = SESSION.post(f"{COORDINATOR_URL}/sentiment-result-batch", json=payload, timeout=30)
    resp.raise_for_status()
    return resp.json()


def get_check_work(model: str, check_version: str, batch_size: int) -> list[dict] | None:
    resp = SESSION.get(
        f"{COORDINATOR_URL}/content-check-work",
        params={"model": model, "check_version": check_version, "batch_size": batch_size},
        timeout=15,
    )
    if resp.status_code == 204:
        return None
    resp.raise_for_status()
    return resp.json()


def post_check_batch(payload: dict[str, object]) -> dict[str, object]:
    resp = SESSION.post(f"{COORDINATOR_URL}/content-check-batch", json=payload, timeout=30)
    resp.raise_for_status()
    return resp.json()


def report_failure(scrape_result_id: int, model: str, prompt_version: str, error: str):
    try:
        SESSION.post(
            f"{COORDINATOR_URL}/sentiment-failure",
            json={"scrape_result_id": scrape_result_id, "model": model,
                  "prompt_version": prompt_version, "error": error[:1000]},
            timeout=10,
        )
    except Exception as e:
        log.warning("POST /sentiment-failure failed scrape_result_id=%d: %s", scrape_result_id, e)


def post_heartbeat(worker_id: str, url: str | None, action: str):
    try:
        SESSION.post(
            f"{COORDINATOR_URL}/heartbeat",
            json={"worker_id": worker_id, "url": url, "action": action},
            timeout=5,
        )
    except Exception:
        pass  # heartbeat is best-effort, never block the worker


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_thinking(value: str) -> bool | None:
    v = value.strip().lower()
    if v in {"", "default"}:
        return None
    if v in {"on", "true", "1"}:
        return True
    if v in {"off", "false", "0"}:
        return False
    sys.exit(f"ERROR: LLM_THINKING must be on, off or unset, got {value!r}")


def is_outage(e: Exception, llm: LLMClient) -> bool:
    """An unreadable reply is the page's doing. A refusal or a timeout is too, if the server still answers others.
    Rate limiting never is: the probe often gets through once the limit window has passed."""
    if isinstance(e, LLMSystemError) and e.rate_limited:
        return True
    if isinstance(e, (LLMRejectedError, LLMSystemError)):
        return not llm.answers()
    return not isinstance(e, LLMContentError)


def check_items(batch: list[dict[str, object]], llm: LLMClient, model: str, check_version: str) -> str:
    """Check what kind of page each scrape captured and store the results in one POST. Returns
    "ok" | "system_error" (the checks done so far are stored, the rest re-served) | "post_error"."""
    checks: list[dict[str, object]] = []
    outage = False
    for item in batch:
        raw_id = item["scrape_result_id"]
        scrape_result_id = raw_id if isinstance(raw_id, int) else int(str(raw_id))
        text = item.get("text")
        try:
            result = llm.check(text if isinstance(text, str) else "")
        except Exception as e:
            if is_outage(e, llm):
                log.error("LLM unavailable during content check (%s: %s) — backing off", type(e).__name__, e)
                outage = True
                break
            result = ContentCheckResult(kind="content", reason=f"check failed, kept as content: {e}"[:400])
        if result.kind != "content":
            log.info("scrape_result_id=%d url=%s not content: %s (%s)",
                     scrape_result_id, item.get("url", ""), result.kind, result.reason)
        checks.append({"scrape_result_id": scrape_result_id, "kind": result.kind, "reason": result.reason})
    if not checks:
        return "system_error"
    try:
        resp = post_check_batch({"model": model, "check_version": check_version, "checks": checks})
    except Exception as e:
        log.error("POST /content-check-batch failed: %s", e)
        return "post_error"
    log.info("content checks=%d not_content=%d inserted=%s",
             len(checks), sum(c["kind"] != "content" for c in checks), resp.get("inserted"))
    return "system_error" if outage else "ok"


def chunk_label(r: ClassificationResult) -> ChunkLabel:
    return {"label": r.label, "score": r.score, "rationale": r.rationale, "partisan_quote": r.partisan_quote,
            "findings": None if r.findings is None else [{"quote": f.quote, "type": f.type} for f in r.findings]}


def parse_slogans(value: str) -> bool:
    v = value.strip().lower()
    if v not in {"", "off", SLOGANS}:
        sys.exit(f"ERROR: SLOGANS_VERSION must be off or {SLOGANS}, got {value!r}")
    return v == SLOGANS


def reported_prompt_version(prompt_version: str, thinking: bool | None, findings_version: str | None = None,
                            slogans_on: bool = False) -> str:
    """Thinking, findings extraction and the slogan list change what is stored, so each mode gets its own version."""
    v = f"{prompt_version}+think" if thinking else prompt_version
    v = f"{v}+{findings_version}" if findings_version else v
    return f"{v}+{SLOGANS}" if slogans_on else v


def with_findings(chunk: str, r: ClassificationResult, llm: LLMClient) -> ClassificationResult:
    """Typed phrases for a flagged chunk; a neutral chunk gets []. An unreadable list keeps the label with
    findings None, so the page is still stored. Raises like classify for system errors and refusals."""
    if r.score == 0 and r.label != "partisan":
        return replace(r, findings=[])
    try:
        return replace(r, findings=llm.extract(chunk, "partisan" if r.label == "partisan" else "promotional",
                                               r.partisan_quote))
    except LLMRejectedError:
        raise
    except LLMContentError as e:
        log.warning("findings unreadable, label kept without them: %s", str(e)[:200])
        return replace(r, findings=None)


def process_item(item: dict[str, object], llm: LLMClient, model: str, prompt_version: str,
                 chunk_chars: int, findings_on: bool = False, slogans_on: bool = False) -> str:
    """Classify every chunk, then store them in one POST. Returns
    "ok" | "failed" (recorded against the item) | "system_error" (not the item's fault) | "post_error"."""
    raw_id = item["scrape_result_id"]
    scrape_result_id = raw_id if isinstance(raw_id, int) else int(str(raw_id))
    text = item.get("text")
    text = text if isinstance(text, str) else ""

    chunks = chunk_text(text, chunk_chars=chunk_chars)
    if not chunks:
        report_failure(scrape_result_id, model, prompt_version, "empty text")
        return "failed"
    log.info("scrape_result_id=%d url=%s chunks=%d", scrape_result_id, item.get("url", ""), len(chunks))

    try:
        results = [llm.classify(c) for c in chunks]
        if findings_on:
            results = [with_findings(c, r, llm) for c, r in zip(chunks, results)]
        results = [replace(r, partisan_quote=checked_quote(c, r)) for c, r in zip(chunks, results)]
    except Exception as e:
        if is_outage(e, llm):
            log.error("LLM unavailable (%s: %s) — abandoning batch, backing off", type(e).__name__, e)
            return "system_error"
        log.warning("scrape_result_id=%d unclassifiable: %s", scrape_result_id, e)
        report_failure(scrape_result_id, model, prompt_version, str(e))
        return "failed"

    labels = [chunk_label(r) for r in results]
    if slogans_on:
        labels = [with_slogans(c, hits) for c, hits in zip(labels, slogan_hits(chunks))]
    payload: dict[str, object] = {
        "scrape_result_id": scrape_result_id,
        "model":            model,
        "prompt_version":   prompt_version,
        "chunks": [{"chunk_index": i, **c} for i, c in enumerate(labels)],
    }
    try:
        resp = post_sentiment_batch(payload)
    except Exception as e:
        # Single transaction on the coordinator: nothing written, re-served next poll.
        log.error("POST /sentiment-result-batch failed scrape_result_id=%d error=%s", scrape_result_id, e)
        return "post_error"
    log.info("scrape_result_id=%d labels=%s inserted=%s", scrape_result_id,
             "".join("P" if c["label"] == "partisan" else "p" if c["score"] > 0 else "." for c in labels), resp.get("inserted"))
    return "ok"


@dataclass
class OutageSuspect:
    """The page whose processing last ended in an outage. A page whose abandoned requests keep the server busy
    looks like an outage every time and is served first again, so the queue would never move past it."""
    scrape_result_id: int | None = None


def run_item(item: dict[str, object], llm: LLMClient, model: str, prompt_version: str, chunk_chars: int,
             findings_on: bool, slogans_on: bool, suspect: OutageSuspect) -> str:
    """process_item, except that a page that brings on an outage again as soon as the server answers is failed.
    Until the server answers, the page is not tried: an outage that has not ended is nobody's fault."""
    raw_id = item["scrape_result_id"]
    scrape_result_id = raw_id if isinstance(raw_id, int) else int(str(raw_id))
    again = scrape_result_id == suspect.scrape_result_id
    if again and not llm.answers():
        log.error("LLM still unavailable — backing off before retrying scrape_result_id=%d", scrape_result_id)
        return "system_error"
    outcome = process_item(item, llm, model, prompt_version, chunk_chars, findings_on, slogans_on)
    if outcome == "system_error":
        if again:
            log.warning("scrape_result_id=%d brought on an outage again once the server answered; failing it",
                        scrape_result_id)
            report_failure(scrape_result_id, model, prompt_version,
                           "brought on an outage again as soon as the server answered")
            suspect.scrape_result_id = None
            return "failed"
        suspect.scrape_result_id = scrape_result_id
    elif again and outcome != "post_error":
        suspect.scrape_result_id = None
    return outcome


def main():
    if not COORDINATOR_URL:
        sys.exit("ERROR: COORDINATOR_URL env var is required")
    if not API_KEY:
        sys.exit("ERROR: API_KEY env var is required")

    SESSION.headers.update({"X-API-Key": API_KEY})

    worker_id = os.environ.get("WORKER_ID", socket.gethostname())

    model         = os.environ.get("LLM_MODEL", "google/gemma-4-31b-it")
    base_prompt_version = os.environ.get("PROMPT_VERSION", "v1")
    thinking      = parse_thinking(os.environ.get("LLM_THINKING", ""))
    findings_version = os.environ.get("FINDINGS_VERSION", "off").strip()
    findings_on   = findings_version.lower() not in {"", "off"}
    slogans_on    = parse_slogans(os.environ.get("SLOGANS_VERSION", "off"))
    prompt_version = reported_prompt_version(base_prompt_version, thinking,
                                             findings_version if findings_on else None, slogans_on)
    check_version = os.environ.get("CONTENT_CHECK_VERSION", "off").strip()
    checks_on     = check_version.lower() not in {"", "off"}
    max_tokens    = int(os.environ.get("LLM_MAX_TOKENS") or 0) or None
    batch_size    = int(os.environ.get("SENTIMENT_BATCH_SIZE", 20))
    chunk_chars   = int(os.environ.get("LLM_CHUNK_CHARS", 4000))

    llm = LLMClient(
        backend     = os.environ.get("LLM_BACKEND", "openrouter"),
        model       = model,
        api_key     = os.environ.get("LLM_API_KEY", ""),
        base_url    = os.environ.get("LLM_BASE_URL", "https://openrouter.ai/api/v1"),
        max_retries = int(os.environ.get("LLM_MAX_RETRIES", 3)),
        timeout     = int(os.environ.get("LLM_TIMEOUT", 120)),
        prompt_version = base_prompt_version,
        thinking    = thinking,
        max_tokens  = max_tokens,
        check_version = check_version if checks_on else "c1",
        findings_version = findings_version if findings_on else "x1",
    )

    idle_backoff  = Backoff(base=5, cap=60)
    error_backoff = Backoff(base=5, cap=60)
    suspect       = OutageSuspect()

    log.info("Starting. coordinator=%s model=%s prompt_version=%s content_check=%s",
             COORDINATOR_URL, model, prompt_version, check_version if checks_on else "off")

    while True:
        # --- content checks first: sentiment only runs on scrapes checked as real content ---
        if checks_on:
            try:
                check_batch = get_check_work(model, check_version, batch_size)
            except Exception as e:
                log.error("GET /content-check-work failed: %s. Retrying.", e)
                error_backoff.wait()
                continue
            if check_batch:
                idle_backoff.reset()
                post_heartbeat(worker_id, None, "checking")
                if check_items(check_batch, llm, model, check_version) == "ok":
                    error_backoff.reset()
                else:
                    error_backoff.wait()
                continue

        # --- poll for work ---
        try:
            batch = get_sentiment_work(model, prompt_version, batch_size)
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 401:
                log.error("401 Unauthorized — check API key. Retrying in %ds", error_backoff._current)
            else:
                log.error("GET /sentiment-work HTTP error: %s. Retrying.", e)
            error_backoff.wait()
            continue
        except Exception as e:
            log.error("GET /sentiment-work failed: %s. Retrying.", e)
            error_backoff.wait()
            continue

        if batch is None:
            error_backoff.reset()
            post_heartbeat(worker_id, None, "waiting")
            log.info("No work available. Backoff %ds", idle_backoff._current)
            idle_backoff.wait()
            continue

        idle_backoff.reset()
        log.info("Got batch of %d scrape result(s)", len(batch))

        for item in batch:
            post_heartbeat(worker_id, item.get("url") or None, "analyzing")
            outcome = run_item(item, llm, model, prompt_version, chunk_chars, findings_on, slogans_on, suspect)
            if outcome in {"system_error", "post_error"}:
                # Nothing was written for this item, so the batch is re-served on the next poll.
                error_backoff.wait()
                break
            error_backoff.reset()

        post_heartbeat(worker_id, None, "waiting")


if __name__ == "__main__":
    main()
