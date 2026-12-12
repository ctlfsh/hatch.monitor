"""Send notifications to ALERT_WEBHOOK_URL (an ntfy topic). Unset: log only.

  docker compose exec scheduler python tools/notify.py        # send a test message
"""
import os
import time
from datetime import datetime, timezone
from typing import Literal

import requests

Priority = Literal["low", "default", "high"]
MAX_BODY_BYTES = 3500  # ntfy turns anything over 4096 bytes into an attachment
REPEAT_SECONDS = 6 * 3600
_last_sent: dict[str, float] = {}


def log(msg: str) -> None:
    print(f"{datetime.now(timezone.utc).isoformat()} {msg}", flush=True)


def notify(title: str, body: str, priority: Priority = "default", repeat: bool = True) -> None:
    """title must be ASCII (it is sent as a header). repeat=False drops a title already sent by this
    process in the last 6 hours, for problems that are re-detected on every check."""
    log(f"NOTIFY [{priority}] {title}: {body}")
    if not repeat and time.monotonic() - _last_sent.get(title, -REPEAT_SECONDS) < REPEAT_SECONDS:
        return
    _last_sent[title] = time.monotonic()
    url = os.environ.get("ALERT_WEBHOOK_URL")
    if not url:
        return
    data = body.encode()[:MAX_BODY_BYTES].decode(errors="ignore").encode()
    for attempt in range(3):
        try:
            requests.post(url, data=data, headers={"Title": title, "Priority": priority},
                          timeout=10).raise_for_status()
            return
        except requests.RequestException as e:
            # The address is the only thing protecting the topic: keep it out of the log.
            log(f"notify failed (try {attempt + 1} of 3): {type(e).__name__}")
            time.sleep(5 * attempt)


if __name__ == "__main__":
    notify("hatch.watch test", "Notifications are working.")
