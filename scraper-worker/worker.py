import logging
import os
import random
import shutil
import socket
import sys
import tempfile
import time
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import Browser, Response

from proc import (BLOCKED_STATUSES, classify_outcome, clean_final_url, is_browser_error_url, is_private_address,
                  no_website_error, run_in_subprocess, should_try_www, write_result, www_url)

# ---------------------------------------------------------------------------
# Module-level config — read with .get() so missing vars don't crash on import.
# Validation happens in main() with a human-readable error.
# ---------------------------------------------------------------------------

COORDINATOR_URL = os.environ.get("COORDINATOR_URL", "").rstrip("/")
API_KEY = os.environ.get("API_KEY", "")

SESSION = requests.Session()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)


class WorkerAdapter(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        worker_id = self.extra.get("worker_id") if self.extra else None
        return f"[{worker_id}] {msg}", kwargs


# ---------------------------------------------------------------------------
# Core scraping
# ---------------------------------------------------------------------------

def clean_text(text: str) -> str:
    lines = [ln.strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    return "\n".join(lines)


def extract_text(html: str):
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    title = soup.title.string.strip() if soup.title and soup.title.string else None
    text = soup.get_text(separator="\n")
    return title, clean_text(text)


class NavigationError(Exception):
    pass


NO_ANSWER = "fetch timed out: no answer"


def _user_agent(browser: Browser) -> str:
    major = browser.version.split(".")[0]
    return ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36")


def fetch(url: str, wait_ms: int = 3000, goto_timeout: int = 30000, headless: bool = True,
          logs: list[str] | None = None, engine: str = "chromium") -> tuple[int | None, str, bool, str]:
    """Returns (status_or_None, html, load_timed_out, final_url). Raises NavigationError if the page never loaded.

    engine "chromium" runs Chromium's new headless mode (the old one is refused by Akamai-fronted
    sites); "firefox" is the fallback for pages that still answer 401/403/429."""
    logs = logs if logs is not None else []
    log = logs.append

    with sync_playwright() as p:
        if engine == "firefox":
            browser = p.firefox.launch(headless=headless)
        else:
            # channel "chromium" is the full browser in its new headless mode, not the headless shell
            browser = p.chromium.launch(
                channel="chromium", headless=headless, chromium_sandbox=True,
                args=["--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage"])
        try:
            context = browser.new_context(
                viewport={"width": 1920, "height": 1080},
                user_agent=_user_agent(browser) if engine != "firefox" else None,
                locale="en-US",
                timezone_id="America/New_York",
            )
            page = context.new_page()

            # The page's own responses, redirects included: the last one gives the status even if the
            # load event never fires, and the server that really answered.
            documents: list[Response] = []

            def remember(r: Response) -> None:
                if r.request.is_navigation_request() and r.frame == page.main_frame:
                    documents.append(r)

            page.on("response", remember)
            load_timed_out = False

            # Primary strategy: load — fires on the browser's real load event, equivalent
            # content to networkidle, faster, and not subject to heuristic-based timeout
            # failures caused by analytics/beacon scripts keeping the network perpetually busy.
            t0 = time.time()
            log(f"GOTO START url={url} engine={engine} strategy=load")
            try:
                page.goto(url, wait_until="load", timeout=goto_timeout)
                log(f"GOTO OK url={url} strategy=load elapsed={time.time()-t0:.1f}s")
            except PlaywrightTimeoutError:
                if not documents:
                    raise NavigationError(f"{NO_ANSWER} within {goto_timeout // 1000}s")
                # The load event never fired, but the page is there: don't navigate again.
                load_timed_out = True
                log(f"GOTO TIMEOUT url={url} strategy=load elapsed={time.time()-t0:.1f}s — continuing with page as-is")
            except Exception as e:
                log(f"GOTO ERROR url={url} strategy=load error={e} elapsed={time.time()-t0:.1f}s — trying domcontentloaded fallback")
                t1 = time.time()
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=goto_timeout)
                    log(f"GOTO FALLBACK OK url={url} strategy=domcontentloaded elapsed={time.time()-t1:.1f}s")
                except Exception as e2:
                    log(f"GOTO FALLBACK FAIL url={url} strategy=domcontentloaded error={e2} elapsed={time.time()-t1:.1f}s")
                    raise NavigationError(str(e2).splitlines()[0][:300]) from e2

            random_wait = wait_ms + random.randint(-500, 1000)
            page.wait_for_timeout(max(1000, random_wait))

            try:
                page.evaluate("window.scrollTo(0, document.body.scrollHeight / 4)")
                page.wait_for_timeout(random.randint(200, 500))
            except Exception:
                pass

            if is_browser_error_url(page.url):
                raise NavigationError(f"browser error page ({page.url.split('#')[0][:60]})")

            last = documents[-1] if documents else None
            server = last.server_addr() if last else None
            if server and is_private_address(server["ipAddress"]):
                raise NavigationError("the site leads to a private address")
            html = page.content()
            log(f"PAGE CONTENT url={url} chars={len(html)} status={last.status if last else '?'}")
            return (last.status if last else None), html, load_timed_out, page.url
        finally:
            browser.close()


# ---------------------------------------------------------------------------
# Subprocess isolation — Playwright crash or hang stays in the child, not the worker loop
# ---------------------------------------------------------------------------

def _fetch_worker(url, wait_ms, goto_timeout, headless, max_chars, engine, tmpdir, result_path):
    os.setpgrp()
    os.environ["TMPDIR"] = tmpdir
    logs: list[str] = []
    try:
        status, html, load_timed_out, final_url = fetch(url, wait_ms=wait_ms, goto_timeout=goto_timeout,
                                                        headless=headless, logs=logs, engine=engine)
        title, text = extract_text(html)
        write_result(result_path, {
            "status": "ok",
            "status_code": status,
            "title": title,
            "text": text[:max_chars],
            "truncated": len(text) > max_chars,
            "html_chars": len(html),
            "load_timed_out": load_timed_out,
            "final_url": final_url,
            "logs": logs,
        })
    except Exception as e:
        error = str(e) if isinstance(e, NavigationError) else f"{type(e).__name__}: {e}"
        write_result(result_path, {"status": "error", "error": error, "logs": logs})


def run_fetch_subprocess(url: str, wait_ms: int, goto_timeout: int, headless: bool, fetch_timeout: int,
                         max_chars: int, job_id: int | None = None,
                         engine: str = "chromium") -> tuple[dict[str, object], list[str]]:
    """Returns (result, logs). result has "error" on failure, else the child's payload."""
    tmpdir = tempfile.mkdtemp(prefix="fetch-")
    try:
        result, outcome, pid, elapsed = run_in_subprocess(
            _fetch_worker, (url, wait_ms, goto_timeout, headless, max_chars, engine, tmpdir),
            timeout=fetch_timeout)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    logs = [f"SUBPROCESS START job_id={job_id} url={url} pid={pid}"]
    if outcome == "timeout" or result is None:
        if outcome == "timeout":
            logs.append(f"SUBPROCESS TIMEOUT job_id={job_id} url={url} pid={pid} elapsed={elapsed}s fetch_timeout={fetch_timeout}s")
            return {"error": f"fetch timed out after {fetch_timeout}s"}, logs
        logs.append(f"SUBPROCESS NO RESULT job_id={job_id} url={url} pid={pid} elapsed={elapsed}s — subprocess exited with no output")
        return {"error": "fetch subprocess exited with no result"}, logs
    child_logs = result.get("logs")
    if isinstance(child_logs, list):
        logs += [str(line) for line in child_logs]
    if result.get("status") == "error":
        logs.append(f"SUBPROCESS ERROR job_id={job_id} url={url} pid={pid} elapsed={elapsed}s error={result.get('error')}")
        return {"error": str(result.get("error"))}, logs
    logs.append(f"SUBPROCESS OK job_id={job_id} url={url} pid={pid} elapsed={elapsed}s")
    return result, logs


class FetchAttempt:
    def __init__(self, res: dict[str, object], error: str | None, warning: str | None):
        self.res = res
        raw_status = res.get("status_code")
        self.status_code = raw_status if isinstance(raw_status, int) else None
        raw_title = res.get("title")
        self.title = raw_title if isinstance(raw_title, str) else None
        raw_text = res.get("text")
        self.text = raw_text if isinstance(raw_text, str) else ""
        self.word_count = len(self.text.split())
        raw_final = res.get("final_url")
        self.final_url = clean_final_url(raw_final) if isinstance(raw_final, str) else None
        self.error = error
        self.warning = warning


def sweep_stale_tmp() -> int:
    """Remove browser profiles and fetch dirs left in /tmp by earlier runs of this container."""
    root = tempfile.gettempdir()
    removed = 0
    for name in os.listdir(root):
        if name.startswith(("fetch-", "result-", "playwright_", "playwright-artifacts-")):
            shutil.rmtree(os.path.join(root, name), ignore_errors=True)
            removed += 1
    return removed


def fetch_attempt(log: WorkerAdapter, url: str, job_id: int, wait_ms: int, goto_timeout: int,
                  headless: bool, fetch_timeout: int, max_chars: int, engine: str) -> FetchAttempt:
    res, subprocess_logs = run_fetch_subprocess(
        url,
        wait_ms=wait_ms,
        goto_timeout=goto_timeout,
        headless=headless,
        fetch_timeout=fetch_timeout,
        max_chars=max_chars,
        job_id=job_id,
        engine=engine,
    )
    for line in subprocess_logs:
        log.info("[subprocess] %s", line)
    attempt = FetchAttempt(res, None, None)
    fetch_error = res.get("error")
    attempt.error, attempt.warning = classify_outcome(
        str(fetch_error) if fetch_error else None, attempt.status_code, attempt.word_count,
        res.get("load_timed_out") is True,
    )
    return attempt


# ---------------------------------------------------------------------------
# Coordinator HTTP calls
# ---------------------------------------------------------------------------

def fetch_with_retries(log: WorkerAdapter, url: str, job_id: int, wait_ms: int, goto_timeout: int,
                       headless: bool, fetch_timeout: int, max_chars: int) -> FetchAttempt:
    """Chromium, then firefox if blocked; then the www. host if the bare domain gave no HTTP answer."""
    def fetch_with_fallback(target: str, timeout: int) -> FetchAttempt:
        first = fetch_attempt(log, target, job_id, wait_ms, goto_timeout, headless, timeout, max_chars, "chromium")
        if first.status_code not in BLOCKED_STATUSES:
            return first
        log.info("job_id=%d url=%s got HTTP %d; retrying with firefox", job_id, target, first.status_code)
        retry = fetch_attempt(log, target, job_id, wait_ms, goto_timeout, headless, timeout, max_chars, "firefox")
        if retry.error is not None:
            return first
        retry.warning = "; ".join(w for w in (retry.warning, "fetched with firefox after chromium was blocked") if w)
        return retry

    attempt = fetch_with_fallback(url, fetch_timeout)
    alt = www_url(url)
    if alt is not None and should_try_www(attempt.error, attempt.status_code):
        log.info("job_id=%d url=%s failed (%s); retrying at %s", job_id, url, attempt.error, alt)
        bare_timed_out = (attempt.error or "").startswith("fetch timed out")
        retry = fetch_with_fallback(alt, max(fetch_timeout // 2, 15) if bare_timed_out else fetch_timeout)
        if retry.error is None:
            attempt = retry
            attempt.warning = "; ".join(w for w in (attempt.warning, f"fetched from {alt}") if w)
        elif retry.status_code is not None:
            attempt = retry
        else:
            host = url.partition("://")[2].split("/")[0]
            attempt.error = no_website_error(attempt.error, retry.error, host) or attempt.error
    return attempt


def post_heartbeat(worker_id: str, url: str | None, action: str):
    try:
        SESSION.post(
            f"{COORDINATOR_URL}/heartbeat",
            json={"worker_id": worker_id, "url": url, "action": action},
            timeout=5,
        )
    except Exception:
        pass  # heartbeat is best-effort, never block the worker


def get_work() -> dict | None:
    """Returns {job_id, url} or None on 204. Raises on any other status."""
    resp = SESSION.get(f"{COORDINATOR_URL}/work", timeout=10)
    if resp.status_code == 204:
        return None
    resp.raise_for_status()
    return resp.json()


def post_result(payload: dict) -> dict:
    """Raises on non-2xx. Returns parsed JSON response."""
    resp = SESSION.post(f"{COORDINATOR_URL}/result", json=payload, timeout=15)
    resp.raise_for_status()
    return resp.json()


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
# Main
# ---------------------------------------------------------------------------

def main():
    if not COORDINATOR_URL:
        sys.exit("ERROR: COORDINATOR_URL env var is required")
    if not API_KEY:
        sys.exit("ERROR: API_KEY env var is required")
    SESSION.headers.update({"X-API-Key": API_KEY})

    _raw_worker_id = os.environ.get("WORKER_ID", "").strip()
    worker_id = _raw_worker_id if _raw_worker_id else f"{socket.gethostname()}-{os.getpid()}"
    log = WorkerAdapter(logging.getLogger("worker"), {"worker_id": worker_id})

    # Read all env config once — these don't change at runtime
    wait_ms       = int(os.environ.get("WAIT_MS", 3000))
    goto_timeout  = int(os.environ.get("GOTO_TIMEOUT", 30000))
    headless      = os.environ.get("HEADLESS", "1") != "0"
    fetch_timeout = int(os.environ.get("FETCH_TIMEOUT", 60))
    max_chars     = int(os.environ.get("MAX_TEXT_CHARS", 500000))

    idle_backoff  = Backoff(base=5, cap=60)
    error_backoff = Backoff(base=5, cap=60)

    log.info("Starting. coordinator=%s worker_id=%s", COORDINATOR_URL, worker_id)
    log.info("removed %d stale temp dirs", sweep_stale_tmp())
    log.info("config wait_ms=%d goto_timeout=%d fetch_timeout=%d headless=%s max_chars=%d",
             wait_ms, goto_timeout, fetch_timeout, headless, max_chars)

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
            post_heartbeat(worker_id, None, "waiting")
            log.info("No work available. Backoff %ds", idle_backoff._current)
            idle_backoff.wait()
            continue

        idle_backoff.reset()
        job_id = job["job_id"]
        url = job["url"]
        log.info("GET /work → job_id=%d url=%s", job_id, url)

        # --- fetch ---
        post_heartbeat(worker_id, url, "scraping")
        fetch_start = time.time()
        attempt = fetch_with_retries(log, url, job_id, wait_ms, goto_timeout, headless, fetch_timeout, max_chars)
        fetch_elapsed = round(time.time() - fetch_start, 1)
        res, status_code, title, text, word_count = (
            attempt.res, attempt.status_code, attempt.title, attempt.text, attempt.word_count)
        error, warning = attempt.error, attempt.warning

        log.info(
            "DONE job_id=%d url=%s status=%s words=%d chars=%d html_chars=%s truncated=%s error=%s warning=%s elapsed=%.1fs",
            job_id, url, status_code, word_count, len(text), res.get("html_chars"),
            res.get("truncated"), error, warning, fetch_elapsed,
        )

        # --- post result ---
        payload = {
            "job_id": job_id,
            # real HTTP status when known; 200 for a success with unknown status (load
            # timeout); 0 when there was no response at all
            "status_code": status_code if status_code is not None else (200 if error is None else 0),
            "title": title,
            "text": text if error is None else None,
            "word_count": word_count if error is None else 0,
            "scraped_at": datetime.now(timezone.utc).isoformat(),
            "error": error,
            "warning": warning,
            "final_url": attempt.final_url if error is None else None,
        }

        try:
            result = post_result(payload)
            log.info("POST /result → ok scrape_result_id=%s", result.get("scrape_result_id"))
        except Exception as e:
            log.error("POST /result failed job_id=%d url=%s error=%s — result lost", job_id, url, e)
            # No retry. The URL will be re-scraped when the job is reclaimed after 5 minutes.
        post_heartbeat(worker_id, None, "waiting")


if __name__ == "__main__":
    main()
