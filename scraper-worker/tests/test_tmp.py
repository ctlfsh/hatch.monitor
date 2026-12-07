import os
import tempfile
from pathlib import Path

import pytest

import worker


def test_sweep_stale_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    for name in ("fetch-abc", "playwright_chromiumdev_profile-x", "playwright-artifacts-y", "keep-me"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "f").write_text("x")
    assert worker.sweep_stale_tmp() == 3
    assert sorted(os.listdir(tmp_path)) == ["keep-me"]
