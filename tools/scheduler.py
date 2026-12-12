import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import TypedDict

import requests

SCHEDULE_HOUR = int(os.environ.get("SCHEDULE_HOUR", "13"))
SCHEDULE_INTERVAL_HOURS = os.environ.get("SCHEDULE_INTERVAL_HOURS")
CYCLE_URL_LIMIT = os.environ.get("CYCLE_URL_LIMIT")
COORDINATOR_URL = os.environ["COORDINATOR_URL"]
ADMIN_KEY = os.environ["ADMIN_KEY"]
ALERT_WEBHOOK_URL = os.environ.get("ALERT_WEBHOOK_URL")
HEALTHCHECK_PING_URL = os.environ.get("HEALTHCHECK_PING_URL")
ALERT_FAILED_PCT = float(os.environ.get("ALERT_FAILED_PCT", 40))
ALERT_NEW_FAILURES = int(os.environ.get("ALERT_NEW_FAILURES", 25))
ALERT_NEW_BLOCKED = int(os.environ.get("ALERT_NEW_BLOCKED", 3))
ALERT_UNCLASSIFIED = int(os.environ.get("ALERT_UNCLASSIFIED", 200))
CHECK_EVERY_SECONDS = int(os.environ.get("SCHEDULER_CHECK_SECONDS", 300))


def log(msg: str) -> None:
    print(f"{datetime.now(timezone.utc).isoformat()} {msg}", flush=True)


def notify(msg: str) -> None:
    """Log, and POST plain text to ALERT_WEBHOOK_URL (ntfy-compatible) when set. Counts only."""
    log(f"NOTIFY: {msg}")
    if ALERT_WEBHOOK_URL:
        try:
            requests.post(ALERT_WEBHOOK_URL, data=msg.encode(), timeout=10)
        except Exception as e:
            log(f"notify failed: {e}")


def run_step(name: str, cmd: list[str]) -> bool:
    log(f"Running {name} ...")
    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
    except Exception as e:
        notify(f"sentimentor: {name} could not start: {e}")
        return False
    for line in result.stdout.splitlines():
        log(f"  [{name}] {line}")
    for line in result.stderr.splitlines():
        log(f"  [{name}] STDERR: {line}")
    if result.returncode != 0:
        notify(f"sentimentor: {name} failed (exit {result.returncode})")
        return False
    log(f"{name} complete.")
    return True


def start_cycle() -> None:
    log("Starting new scrape cycle ...")
    params = {"started_by": "scheduler", "force": "true"}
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


class CycleSummary(TypedDict):
    this_run: dict[str, int]
    sentiment_runs: dict[str, int]
    newly_blocked_domains: list[str]


def previous_cycle_summary() -> CycleSummary | None:
    try:
        resp = requests.get(f"{COORDINATOR_URL}/status", headers={"X-API-Key": ADMIN_KEY}, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        return {"this_run": data["this_run"], "sentiment_runs": data["sentiment_runs"],
                "newly_blocked_domains": data.get("newly_blocked_domains", [])}
    except Exception as e:
        log(f"could not read previous cycle summary: {e}")
        return None


def summary_message(prev: CycleSummary) -> str:
    t, s = prev["this_run"], prev["sentiment_runs"]
    pct_failed = 100 * t["failed"] / max(t["total"], 1)
    newly = t.get("newly_failed", 0)
    msg = (f"sentimentor daily: last cycle {t['good']}/{t['total']} ok, {t['failed']} failed "
           f"({pct_failed:.0f}%; {newly} newly failing, {t.get('no_website', 0)} no website, "
           f"{t.get('blocked', 0)} blocked), unclassified={s['unclassified']}")
    blocked = prev["newly_blocked_domains"]
    if blocked:
        more = f" and {len(blocked) - 10} more" if len(blocked) > 10 else ""
        msg += f". Newly blocked: {', '.join(blocked[:10])}{more}"
    if (pct_failed > ALERT_FAILED_PCT or newly > ALERT_NEW_FAILURES or len(blocked) >= ALERT_NEW_BLOCKED
            or s["unclassified"] > ALERT_UNCLASSIFIED):
        msg = "⚠ " + msg
    return msg


def daily_run() -> None:
    ok = run_step("refresh_views", [sys.executable, "tools/refresh_views.py"])
    prev = previous_cycle_summary()
    ok = run_step("sync_urls", [sys.executable, "tools/sync_urls.py"]) and ok
    try:
        start_cycle()
    except Exception as e:
        ok = False
        notify(f"sentimentor: start_cycle failed: {e}")
    if prev:
        notify(summary_message(prev))
    if ok and HEALTHCHECK_PING_URL:
        try:
            requests.get(HEALTHCHECK_PING_URL, timeout=10)
        except Exception as e:
            log(f"healthcheck ping failed: {e}")
    log("=== Daily run complete ===")


def most_recent_target(now: datetime) -> datetime:
    t = now.replace(hour=SCHEDULE_HOUR, minute=0, second=0, microsecond=0)
    return t if now >= t else t - timedelta(days=1)


def last_cycle_started() -> datetime | None:
    resp = requests.get(f"{COORDINATOR_URL}/public/status", timeout=15)
    resp.raise_for_status()
    value = resp.json().get("cycle_started_at")
    return datetime.fromisoformat(value) if value else None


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
    while True:
        now = datetime.now(timezone.utc)
        target = most_recent_target(now)
        try:
            last = last_cycle_started()
        except Exception as e:
            log(f"coordinator unreachable ({e}); retrying in {CHECK_EVERY_SECONDS}s")
            time.sleep(CHECK_EVERY_SECONDS)
            continue
        if last is None or last < target:
            late = (now - target).total_seconds() / 60
            log(f"=== Daily run starting (scheduled {target.isoformat()}, {late:.0f} min late) ===")
            daily_run()
        time.sleep(CHECK_EVERY_SECONDS)


if __name__ == "__main__":
    main()
