import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("COORDINATOR_URL", "http://coordinator")
os.environ.setdefault("ADMIN_KEY", "k")

import scheduler  # noqa: E402
from scheduler import CycleMonitor, PublicStatus, scan_is_due  # noqa: E402


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)


@pytest.mark.parametrize("now, last, due", [
    (at(14, 13), at(13, 13), True),            # the daily scan
    (at(14, 12, 59), at(13, 13), False),       # not yet
    (at(14, 20), at(13, 13), True),            # the Mac was off at 13:00
    (at(14, 12, 30), at(12, 13), False),       # a day was missed, but the next scan is half an hour away
    (at(14, 13), at(12, 13), True),            # ... and that one runs
    (at(14, 13), at(14, 10), False),           # started by hand three hours earlier
    (at(14, 13), at(14, 6), True),             # by hand, but long enough ago
    (at(14, 12, 30), None, True),              # never scanned
])
def test_scan_is_due(now: datetime, last: datetime | None, due: bool) -> None:
    assert scan_is_due(now, last) is due


class World:
    """The scheduler's surroundings: steps succeed unless listed in failing."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.now, self.steps, self.failing, self.alerts = at(14, 16), list[str](), set[str](), list[str]()
        self.unreported: datetime | None = at(14, 13)
        self.finished: datetime | None = at(13, 16)
        self.closed: list[bool] = []
        self.site = tmp_path / "data.json"
        self.build(at(13, 16, 5))
        monkeypatch.setattr(scheduler, "SITE_DATA", self.site)
        monkeypatch.setattr(scheduler, "run_step", self.run_step)
        monkeypatch.setattr(scheduler, "notify", lambda title, *a, **k: self.alerts.append(title))
        monkeypatch.setattr(scheduler, "unreported_cycle", lambda: self.unreported)
        monkeypatch.setattr(scheduler, "last_finished", lambda: self.finished)
        monkeypatch.setattr(scheduler, "close_cycle", self.close)
        monkeypatch.setattr(scheduler, "start_cycle", lambda: self.steps.append("start_cycle"))
        monkeypatch.setattr(scheduler, "utc_now", lambda: self.now)

    def build(self, when: datetime) -> None:
        self.site.write_text(json.dumps({"built_at": when.isoformat()}))

    def close(self, complete: bool) -> None:
        if not self.closed:
            self.closed.append(complete)
            self.finished = self.now

    def run_step(self, name: str, cmd: list[str]) -> bool:
        self.steps.append(name)
        if name in self.failing:
            return False
        if name == "cycle_report":
            self.unreported = None
        if name == "build_site":
            self.build(self.now + timedelta(seconds=1))
        return True

    def check(self, monitor: CycleMonitor, times: int, unclassified: int = 0) -> list[str]:
        self.steps.clear()
        status: PublicStatus = {"jobs": {"in_progress": 0}, "urls_awaiting": 0, "last_scrape_at": "x",
                                "sentiment_runs": {"total": 5, "unclassified": unclassified}, "cycle_started_at": "x"}
        for _ in range(times):
            self.now += timedelta(minutes=5)
            monitor.check(status)
        return self.steps


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> World:
    return World(monkeypatch, tmp_path)


def test_a_finished_cycle_is_reported_and_published_once(world: World) -> None:
    monitor = CycleMonitor()
    steps = world.check(monitor, 6)
    assert steps.count("cycle_report") == 1 and steps.count("build_site") == 1
    assert world.closed == [True]


def test_a_failed_report_does_not_freeze_the_site(world: World) -> None:
    world.failing = {"cycle_report"}
    steps = world.check(CycleMonitor(), 10)
    assert steps.count("cycle_report") == 3 and steps.count("build_site") == 1


def test_a_failed_build_is_retried(world: World) -> None:
    monitor = CycleMonitor()
    world.failing = {"build_site"}
    assert world.check(monitor, 4).count("build_site") == 3
    assert world.check(monitor, 24).count("build_site") == 2
    world.failing = set()
    assert world.check(monitor, 24).count("build_site") == 1


def test_a_cycle_that_never_finished_still_updates_the_site(world: World) -> None:
    monitor = CycleMonitor()
    assert world.check(monitor, 20, unclassified=1) == []
    world.now = at(15, 13)
    scheduler.daily_run(scraping_done=True)
    assert world.closed == [True]
    assert world.steps == ["refresh_views", "cycle_report", "sync_urls", "start_cycle"]
    assert "build_site" in world.check(monitor, 1, unclassified=1)


def test_an_old_site_sends_one_alert(world: World) -> None:
    monitor = CycleMonitor()
    world.finished, world.unreported = None, None
    world.check(monitor, 1)
    assert world.alerts == []
    world.now = at(16, 12)
    world.check(monitor, 3)
    assert world.alerts == ["The site is out of date"]
