import logging
import os
import socket
import sys
import time

import requests
from dotenv import load_dotenv

from llm import LLMClient, LLMContentError, chunk_text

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


def process_item(item: dict[str, object], llm: LLMClient, model: str, prompt_version: str,
                 chunk_chars: int) -> str:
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
    except LLMContentError as e:
        log.warning("scrape_result_id=%d unclassifiable: %s", scrape_result_id, e)
        report_failure(scrape_result_id, model, prompt_version, str(e))
        return "failed"
    except Exception as e:
        log.error("LLM unavailable (%s: %s) — abandoning batch, backing off", type(e).__name__, e)
        return "system_error"

    payload: dict[str, object] = {
        "scrape_result_id": scrape_result_id,
        "model":            model,
        "prompt_version":   prompt_version,
        "chunks": [
            {"chunk_index": i, "label": r.label, "score": r.score,
             "rationale": r.rationale, "partisan_quote": r.partisan_quote}
            for i, r in enumerate(results)
        ],
    }
    try:
        resp = post_sentiment_batch(payload)
    except Exception as e:
        # Single transaction on the coordinator: nothing written, re-served next poll.
        log.error("POST /sentiment-result-batch failed scrape_result_id=%d error=%s", scrape_result_id, e)
        return "post_error"
    log.info("scrape_result_id=%d labels=%s inserted=%s", scrape_result_id,
             "".join("P" if r.label == "partisan" else "p" if r.score > 0 else "." for r in results), resp.get("inserted"))
    return "ok"


def main():
    if not COORDINATOR_URL:
        sys.exit("ERROR: COORDINATOR_URL env var is required")
    if not API_KEY:
        sys.exit("ERROR: API_KEY env var is required")

    SESSION.headers.update({"X-API-Key": API_KEY})

    worker_id = os.environ.get("WORKER_ID", socket.gethostname())

    model         = os.environ.get("LLM_MODEL", "google/gemma-4-31b-it")
    prompt_version = os.environ.get("PROMPT_VERSION", "v1")
    batch_size    = int(os.environ.get("SENTIMENT_BATCH_SIZE", 20))
    chunk_chars   = int(os.environ.get("LLM_CHUNK_CHARS", 4000))

    llm = LLMClient(
        backend     = os.environ.get("LLM_BACKEND", "openrouter"),
        model       = model,
        api_key     = os.environ.get("LLM_API_KEY", ""),
        base_url    = os.environ.get("LLM_BASE_URL", "https://openrouter.ai/api/v1"),
        max_retries = int(os.environ.get("LLM_MAX_RETRIES", 3)),
        timeout     = int(os.environ.get("LLM_TIMEOUT", 120)),
        prompt_version = prompt_version,
        thinking    = parse_thinking(os.environ.get("LLM_THINKING", "")),
    )

    idle_backoff  = Backoff(base=5, cap=60)
    error_backoff = Backoff(base=5, cap=60)

    log.info("Starting. coordinator=%s model=%s prompt_version=%s", COORDINATOR_URL, model, prompt_version)

    while True:
        # --- poll for work ---
        try:
            batch = get_sentiment_work(model, prompt_version, batch_size)
            error_backoff.reset()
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
            post_heartbeat(worker_id, None, "waiting")
            log.info("No work available. Backoff %ds", idle_backoff._current)
            idle_backoff.wait()
            continue

        idle_backoff.reset()
        log.info("Got batch of %d scrape result(s)", len(batch))

        for item in batch:
            post_heartbeat(worker_id, item.get("url") or None, "analyzing")
            if process_item(item, llm, model, prompt_version, chunk_chars) == "system_error":
                # Nothing was written for this item, so the batch is re-served on the next poll.
                error_backoff.wait()
                break

        post_heartbeat(worker_id, None, "waiting")


if __name__ == "__main__":
    main()
