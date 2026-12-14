"""Subprocess runner with a hard deadline.

The child hands its result over in a file, renamed into place once written. A queue or pipe can block
the parent past its deadline: on a large payload, or when the child is killed halfway through one.
"""
import ipaddress
import json
import multiprocessing
import os
import signal
import tempfile
import time
from collections.abc import Callable
from multiprocessing.process import BaseProcess


def write_result(path: str, result: dict[str, object]) -> None:
    with open(f"{path}.partial", "w") as f:
        json.dump(result, f)
    os.replace(f"{path}.partial", path)


def run_in_subprocess(target: Callable[..., None], args: tuple[object, ...],
                      timeout: float) -> tuple[dict[str, object] | None, str, int | None, float]:
    """Run target(*args, result_path) in a fresh spawned process; it stores its result with write_result.

    Returns (result, outcome, pid, elapsed) where outcome is one of
    "ok" | "timeout" | "no_result".
    """
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="result-", ignore_cleanup_errors=True) as folder:
        path = os.path.join(folder, "result.json")
        p = multiprocessing.get_context("spawn").Process(target=target, args=(*args, path))
        p.start()
        pid = p.pid
        p.join(timeout)
        outcome = "timeout" if p.is_alive() else "no_result"
        _kill_tree(p)
        try:
            with open(path) as f:
                result: dict[str, object] = json.load(f)
        except FileNotFoundError:
            return None, outcome, pid, round(time.monotonic() - t0, 1)
    return result, "ok", pid, round(time.monotonic() - t0, 1)


def _kill_tree(p: BaseProcess) -> None:
    """SIGKILL the child's whole process group (Chromium included), then the child."""
    if p.pid is not None:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    p.kill()
    p.join()


def is_private_address(ip: str) -> bool:
    """Not on the public internet: this machine, its containers or the home network."""
    return not ipaddress.ip_address(ip.partition("%")[0]).is_global


BLOCKED_STATUSES = frozenset({401, 403, 429})
BROWSER_ERROR_URL_PREFIXES = ("chrome-error://", "about:neterror")


def is_browser_error_url(url: str) -> bool:
    return url.startswith(BROWSER_ERROR_URL_PREFIXES)


# Fast failures where the www. name often works: no DNS for the bare domain, a certificate issued
# only for www., or nothing listening on the bare name. Timeouts are left out: a retry costs a minute.
NO_DNS_ERRORS = ("ERR_NAME_NOT_RESOLVED", "NS_ERROR_UNKNOWN_HOST")
NO_WEBSITE_PREFIX = "no website: "


def www_url(url: str) -> str | None:
    """https://example.gov/path -> https://www.example.gov/path; None if already www. or not http(s)."""
    scheme, sep, rest = url.partition("://")
    if not sep or scheme not in ("http", "https") or not rest or rest.startswith("www."):
        return None
    return f"{scheme}://www.{rest}"


MAX_FINAL_URL_CHARS = 2000


def clean_final_url(url: str) -> str | None:
    """The address the browser ended on after redirects; None for about:blank and the like."""
    return url[:MAX_FINAL_URL_CHARS] if url.startswith(("http://", "https://")) else None


def should_try_www(error: str | None, status_code: int | None) -> bool:
    """The bare domain gave no HTTP answer (DNS, certificate, connection or timeout failure)."""
    return error is not None and status_code is None


def no_website_error(bare_error: str | None, www_error: str | None, host: str) -> str | None:
    """Neither the domain nor www. resolves: the domain is registered but has no website."""
    if bare_error and www_error and any(c in bare_error for c in NO_DNS_ERRORS) \
            and any(c in www_error for c in NO_DNS_ERRORS):
        return f"{NO_WEBSITE_PREFIX}neither {host} nor www.{host} resolves"
    return None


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
