import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TypedDict

import requests

from cycle_report import close_cycle, last_finished, unreported_cycle
from notify import log, notify

SCHEDULE_HOUR = int(os.environ.get("SCHEDULE_HOUR", "13"))
SCHEDULE_INTERVAL_HOURS = os.environ.get("SCHEDULE_INTERVAL_HOURS")
CYCLE_URL_LIMIT = os.environ.get("CYCLE_URL_LIMIT")
COORDINATOR_URL = os.environ["COORDINATOR_URL"]
ADMIN_KEY = os.environ["ADMIN_KEY"]
HEALTHCHECK_PING_URL = os.environ.get("HEALTHCHECK_PING_URL")
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "")
STALL_MINUTES = int(os.environ.get("STALL_MINUTES", 45))
CHECK_EVERY_SECONDS = int(os.environ.get("SCHEDULER_CHECK_SECONDS", 300))
MIN_CYCLE_GAP = timedelta(hours=6)  # closer together can get us blocked; the coordinator refuses it too
STEP_TIMEOUT_SECONDS = 1800
SITE_DATA = Path(__file__).resolve().parent.parent / "web" / "site" / "data.json"
SITE_MAX_AGE = timedelta(hours=36)


def run_step(name: str, cmd: list[str]) -> bool:
    log(f"Running {name} ...")
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=STEP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        notify(f"Step failed: {name}", f"Stopped after {STEP_TIMEOUT_SECONDS // 60} minutes.", "high", repeat=False)
        return False
    except Exception as e:
        notify(f"Step failed: {name}", f"Could not start: {e}", "high", repeat=False)
        return False
    for line in result.stdout.splitlines():
        log(f"  [{name}] {line}")
    for line in result.stderr.splitlines():
        log(f"  [{name}] STDERR: {line}")
    if result.returncode != 0:
        notify(f"Step failed: {name}", f"Exit code {result.returncode}. Details are in the scheduler log.", "high",
               repeat=False)
        return False
    log(f"{name} complete.")
    return True


def start_cycle() -> None:
    log("Starting new scrape cycle ...")
    params = {"started_by": "scheduler"}
    if SCHEDULE_INTERVAL_HOURS:
        params["force"] = "true"
    if CYCLE_URL_LIMIT:
        params["limit"] = CYCLE_URL_LIMIT
    resp = requests.post(
        f"{COORDINATOR_URL}/admin/start-cycle",
        params=params,
        headers={"X-API-Key": ADMIN_KEY},
        timeout=30,
    )
    resp.raise_for_status()
    body = resp.json()
    log(f"Cycle started: {body['urls_activated']} URL(s) activated, "
        f"{body.get('urls_paused', 0)} long-blocked URL(s) left for their weekly check.")


def report_cycle(*flags: str) -> bool:
    return run_step("cycle_report", [sys.executable, "tools/cycle_report.py", *flags])


def update_site() -> bool:
    """Missing traffic only leaves visits a day older, so the site is rebuilt either way."""
    run_step("fetch_traffic", [sys.executable, "tools/fetch_traffic.py"])
    return run_step("build_site", [sys.executable, "tools/build_site.py"])


def site_built_at() -> datetime | None:
    try:
        return datetime.fromisoformat(json.loads(SITE_DATA.read_text())["built_at"])
    except (OSError, ValueError, KeyError):
        return None


def daily_run(scraping_done: bool = False) -> None:
    ok = run_step("refresh_views", [sys.executable, "tools/refresh_views.py"])
    if unreported_cycle() is not None:
        close_cycle(complete=scraping_done)
        report_cycle("--unfinished")
    ok = run_step("sync_urls", [sys.executable, "tools/sync_urls.py"]) and ok
    try:
        start_cycle()
    except Exception as e:
        ok = False
        notify("Scrape cycle did not start", f"{type(e).__name__}: {e}. Retrying every "
               f"{CHECK_EVERY_SECONDS // 60} minutes.", "high", repeat=False)
    if ok and HEALTHCHECK_PING_URL:
        try:
            requests.get(HEALTHCHECK_PING_URL, timeout=10)
        except Exception as e:
            log(f"healthcheck ping failed: {type(e).__name__}")
    log("=== Daily run complete ===")


def most_recent_target(now: datetime) -> datetime:
    t = now.replace(hour=SCHEDULE_HOUR, minute=0, second=0, microsecond=0)
    return t if now >= t else t - timedelta(days=1)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def scan_is_due(now: datetime, last: datetime | None) -> bool:
    """The day's scan hasn't run, counting one started by hand shortly before it. Catching up late is
    skipped when the next scan is close: the gap keeps the sites from blocking us."""
    if last is None:
        return True
    target = most_recent_target(now)
    return last < target - MIN_CYCLE_GAP and target + timedelta(days=1) - now >= MIN_CYCLE_GAP


class PublicStatus(TypedDict):
    jobs: dict[str, int]
    urls_awaiting: int
    sentiment_runs: dict[str, int]
    last_scrape_at: str | None
    cycle_started_at: str | None


def public_status() -> PublicStatus:
    resp = requests.get(f"{COORDINATOR_URL}/public/status", timeout=15)
    resp.raise_for_status()
    return resp.json()


def model_server_note() -> str:
    if not LLM_BASE_URL:
        return ""
    try:
        requests.get(f"{LLM_BASE_URL.rstrip('/')}/models", timeout=10)
    except requests.RequestException:
        return " The model server is not answering."
    return " The model server answers, so check the sentiment worker."


class Watch:
    """Notifies once when a problem has lasted `checks` checks in a row, and once when it clears.
    Counting checks, not clock time, so a sleeping Mac doesn't look like a stall when it wakes."""

    def __init__(self, title: str, checks: int) -> None:
        self.title, self.checks, self.bad = title, checks, 0

    def update(self, bad: bool, body: Callable[[], str]) -> None:
        if bad:
            self.bad += 1
            if self.bad == self.checks:
                notify(self.title, body(), "high")
        else:
            if self.bad >= self.checks:
                notify(f"Resolved: {self.title}", "Working again.")
            self.bad = 0


class CycleMonitor:
    def __init__(self) -> None:
        stalled = max(1, STALL_MINUTES * 60 // CHECK_EVERY_SECONDS)
        self.scraping = Watch("Scraping has stalled", stalled)
        self.sentiment = Watch("Sentiment analysis has stalled", stalled)
        self.site = Watch("The site is out of date", 1)
        self.last_scrape: str | None = None
        self.last_sentiment_total = -1
        self.idle_checks = 0
        self.report_failures: dict[datetime, int] = {}
        self.build_failures = 0

    def check(self, s: PublicStatus) -> None:
        awaiting, unclassified = s["urls_awaiting"], s["sentiment_runs"]["unclassified"]
        total = s["sentiment_runs"]["total"]
        self.scraping.update(
            awaiting > 0 and s["last_scrape_at"] == self.last_scrape,
            lambda: f"{awaiting} URLs are waiting, but nothing was scraped for {STALL_MINUTES} minutes.")
        self.sentiment.update(
            unclassified > 0 and total == self.last_sentiment_total,
            lambda: f"{unclassified} pages are waiting, but none were classified for {STALL_MINUTES} minutes."
                    + model_server_note())
        self.last_scrape, self.last_sentiment_total = s["last_scrape_at"], total

        self.keep_site_current()

        done = awaiting == 0 and unclassified == 0 and s["jobs"]["in_progress"] == 0
        self.idle_checks = self.idle_checks + 1 if done else 0
        cycle = unreported_cycle()
        if cycle is None:
            return
        if self.idle_checks >= 2 and self.report_failures.get(cycle, 0) < 3:
            log("Cycle finished; reporting")
            close_cycle(complete=True)
            if not (run_step("refresh_views", [sys.executable, "tools/refresh_views.py"]) and report_cycle()):
                self.report_failures[cycle] = self.report_failures.get(cycle, 0) + 1
            self.keep_site_current()

    def keep_site_current(self) -> None:
        """Rebuild whenever a cycle ended after the last build: also after a failed report, a failed build,
        a restart, or a cycle that was cut short. After 3 failures, only once an hour."""
        built, finished = site_built_at(), last_finished()
        if finished is not None and (built is None or built < finished):
            if self.build_failures < 3 or self.build_failures % (3600 // CHECK_EVERY_SECONDS) == 0:
                run_step("refresh_views", [sys.executable, "tools/refresh_views.py"])
                self.build_failures = 0 if update_site() else self.build_failures + 1
            else:
                self.build_failures += 1
        built = site_built_at()
        self.site.update(built is None or utc_now() - built > SITE_MAX_AGE,
                         lambda: f"It was last rebuilt {built:%b %d, %H:%M} UTC." if built else "It was never built.")


def main() -> None:
    if SCHEDULE_INTERVAL_HOURS:
        log(f"Scheduler started in TEST MODE. Interval: every {SCHEDULE_INTERVAL_HOURS}h. "
            f"URL limit: {CYCLE_URL_LIMIT or 'all'}.")
        while True:
            time.sleep(float(SCHEDULE_INTERVAL_HOURS) * 3600)
            log("=== Test-interval run starting ===")
            daily_run()

    log(f"Scheduler started. Daily at {SCHEDULE_HOUR:02d}:00 UTC; checking every {CHECK_EVERY_SECONDS}s "
        "and catching up if the last scheduled run was missed.")
    coordinator = Watch("Coordinator is down", 3)
    monitor = CycleMonitor()
    while True:
        now = utc_now()
        target = most_recent_target(now)
        try:
            status = public_status()
        except Exception as e:
            log(f"coordinator unreachable ({e}); retrying in {CHECK_EVERY_SECONDS}s")
            coordinator.update(True, lambda: "The scheduler can't reach it, so nothing can be scraped or classified.")
            time.sleep(CHECK_EVERY_SECONDS)
            continue
        coordinator.update(False, str)
        started = status["cycle_started_at"]
        last = datetime.fromisoformat(started) if started else None
        try:
            if scan_is_due(now, last):
                late = (now - target).total_seconds() / 60
                log(f"=== Daily run starting (scheduled {target.isoformat()}, {late:.0f} min late) ===")
                daily_run(scraping_done=status["urls_awaiting"] == 0)
            else:
                monitor.check(status)
        except Exception as e:
            log(f"scheduler check failed: {type(e).__name__}: {e}")
            notify("Scheduler check failed", f"{type(e).__name__}. Details are in the scheduler log.", "high", repeat=False)
        time.sleep(CHECK_EVERY_SECONDS)


if __name__ == "__main__":
    main()
