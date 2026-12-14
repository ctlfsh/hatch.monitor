import sys
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import notify  # noqa: E402
import sync_urls  # noqa: E402


def test_a_failed_alert_is_sent_again(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    online = False

    def post(url: str, **_: object) -> requests.Response:
        calls.append(url)
        if not online:
            raise requests.ConnectionError
        response = requests.Response()
        response.status_code = 200
        return response

    monkeypatch.setenv("ALERT_WEBHOOK_URL", "http://x")
    monkeypatch.setattr(notify.requests, "post", post)
    monkeypatch.setattr(notify.time, "sleep", lambda _: None)
    monkeypatch.setattr(notify, "_last_sent", {})
    assert notify.notify("t", "b", repeat=False) is False
    online = True
    assert notify.notify("t", "b", repeat=False) is True
    assert notify.notify("t", "b", repeat=False) is True
    assert len(calls) == 4


def test_a_renamed_domain_type_stops_the_sync() -> None:
    rows = [{"Domain type": "Federal Executive"}] * 1300
    with pytest.raises(SystemExit):
        sync_urls.filter_rows(rows, "Federal - Executive", False)
    assert len(sync_urls.filter_rows(rows, "Federal Executive", False)) == 1300
