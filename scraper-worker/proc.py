"""Subprocess runner with a hard deadline.

Reads the result queue BEFORE joining. Joining first deadlocks whenever the
child's payload exceeds the OS pipe buffer (~64 KB): the child can't exit
until its queue feeder thread flushes, and nothing reads the pipe.
See bugfixes-updates-dec.md §2.1.
"""
import multiprocessing
import os
import queue
import signal
import time
from collections.abc import Callable
from multiprocessing.process import BaseProcess


def run_in_subprocess(target: Callable[..., None], args: tuple[object, ...], timeout: float,
                      grace: float = 5.0) -> tuple[dict[str, object] | None, str, int | None, float]:
    """Run target(*args, result_queue) in a fresh spawned process.

    Returns (result, outcome, pid, elapsed) where outcome is one of
    "ok" | "timeout" | "no_result".
    """
    ctx = multiprocessing.get_context("spawn")
    q = ctx.Queue()
    p = ctx.Process(target=target, args=(*args, q))
    p.start()
    pid = p.pid
    t0 = time.monotonic()
    deadline = t0 + timeout
    result: dict[str, object] | None = None
    outcome = "timeout"

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            result = q.get(timeout=min(1.0, remaining))
            outcome = "ok"
            break
        except queue.Empty:
            if not p.is_alive():
                try:
                    result = q.get(timeout=1.0)
                    outcome = "ok"
                except queue.Empty:
                    outcome = "no_result"
                break

    p.join(timeout=0 if outcome == "timeout" else grace)
    if p.is_alive():
        _kill_tree(p)
    q.close()
    return result, outcome, pid, round(time.monotonic() - t0, 1)


def _kill_tree(p: BaseProcess) -> None:
    """SIGKILL the child's whole process group (Chromium included), then the child."""
    if p.pid is not None:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    p.kill()
    p.join()


BLOCKED_STATUSES = frozenset({401, 403, 429})
BROWSER_ERROR_URL_PREFIXES = ("chrome-error://", "about:neterror")


def is_browser_error_url(url: str) -> bool:
    return url.startswith(BROWSER_ERROR_URL_PREFIXES)


def classify_outcome(fetch_error: str | None, status_code: int | None,
                     word_count: int, load_timed_out: bool) -> tuple[str | None, str | None]:
    """Return (error, warning). error is not None → stored as an error row and retried."""
    if fetch_error:
        return fetch_error, None
    if status_code in BLOCKED_STATUSES:
        return f"blocked: HTTP {status_code}", None
    if status_code is not None and status_code >= 400:
        return f"HTTP {status_code}", None
    if word_count == 0:
        return "empty page (0 words extracted)", None
    if load_timed_out:
        return None, "load event timed out; content may be partial"
    return None, None
