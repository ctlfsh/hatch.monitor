import ast
import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import main

KEYS = {
    "scraper-key": main.Caller(name="scraper-1", role="scraper"),
    "sentiment-key": main.Caller(name="sentiment-1", role="sentiment"),
    "admin-key": main.Caller(name="admin", role="admin"),
}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(main, "api_keys", KEYS)
    return TestClient(main.app)


class FakePool:
    async def fetchval(self, sql: str) -> int:
        return 1


def test_healthz_needs_no_key_but_a_database(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main.app.state, "pool", FakePool(), raising=False)
    assert client.get("/healthz").status_code == 200


@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "wrong"}])
def test_unknown_callers_are_refused(client: TestClient, headers: dict[str, str]) -> None:
    assert client.get("/work", headers=headers).status_code == 401


def test_scraper_cannot_call_admin_endpoints(client: TestClient) -> None:
    response = client.post("/admin/reload-keys", headers={"X-API-Key": "scraper-key"})
    assert response.status_code == 403


def test_scraper_cannot_fetch_sentiment_work(client: TestClient) -> None:
    response = client.get("/sentiment-work", headers={"X-API-Key": "scraper-key"})
    assert response.status_code == 403


def test_legacy_key_entries_get_a_role() -> None:
    assert main._normalize_entry("sentiment-1") == main.Caller(name="sentiment-1", role="sentiment")
    assert main._normalize_entry({"name": "x", "role": "nobody"}) is None


def test_results_are_hashed_and_dated_here(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    stored: list[tuple[object, ...]] = []

    async def complete_job(*args: object, **_: object) -> int:
        stored.append(args)
        return 1

    monkeypatch.setattr(main.db, "complete_job", complete_job)
    monkeypatch.setattr(main.app.state, "pool", None, raising=False)
    monkeypatch.setattr(main.app.state, "cycle_started_at", None, raising=False)
    now = datetime.now(timezone.utc)
    body = {"job_id": 1, "status_code": 200, "text": "a\x00b", "text_hash": "someone-elses",
            "scraped_at": (now + timedelta(days=300)).isoformat()}
    assert client.post("/result", json=body, headers={"X-API-Key": "scraper-key"}).status_code == 200
    (_, _, _, _, text, _, text_hash, _, scraped_at) = stored[0]
    assert (text, text_hash) == ("ab", hashlib.sha256(b"ab").hexdigest()[:16])
    assert isinstance(scraped_at, datetime) and abs(scraped_at - now) < timedelta(minutes=1)
    empty = {"job_id": 1, "status_code": 200, "text": "", "scraped_at": now.isoformat()}
    assert client.post("/result", json=empty, headers={"X-API-Key": "scraper-key"}).status_code == 422


def test_only_the_configured_model_may_add_labels_or_checks(client: TestClient) -> None:
    headers = {"X-API-Key": "sentiment-key"}
    check = {"model": main.SENTIMENT_MODEL, "check_version": "c999", "checks": [{"scrape_result_id": 1, "kind": "blocked"}]}
    label = {"scrape_result_id": 1, "model": "invented", "prompt_version": main.SENTIMENT_VERSION,
             "chunks": [{"chunk_index": 0, "label": "neutral", "score": 0, "rationale": ""}]}
    assert client.post("/content-check-batch", json=check, headers=headers).status_code == 409
    assert client.post("/sentiment-result-batch", json=label, headers=headers).status_code == 409
    assert client.get("/sentiment-work", params={"model": "invented", "prompt_version": "v"},
                      headers=headers).status_code == 409


def test_requests_are_refused_before_their_body_is_read(client: TestClient) -> None:
    big = b"x" * (main.MAX_BODY_BYTES + 1)
    assert client.post("/result", content=big, headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.post("/result", content=big, headers={"X-API-Key": "scraper-key"}).status_code == 413


def test_stored_version_matches_the_worker() -> None:
    path = Path(__file__).resolve().parents[2] / "sentiment-worker" / "worker.py"
    node = next(n for n in ast.parse(path.read_text()).body
                if isinstance(n, ast.FunctionDef) and n.name == "reported_prompt_version")
    scope: dict[str, object] = {"SLOGANS": "s1"}
    exec(compile(ast.Module(body=[node], type_ignores=[]), "worker", "exec"), scope)
    worker_version = scope["reported_prompt_version"]
    assert callable(worker_version)
    for thinking, flag in (("on", True), ("off", False), ("", None)):
        for findings, name in (("x5", "x5"), ("off", None)):
            for slogans, on in (("s1", True), ("S1", True), ("off", False), ("", False)):
                assert main.stored_prompt_version("v3", thinking, findings, slogans) == worker_version("v3", flag, name, on)


def test_text_postgres_cannot_take_is_cleaned() -> None:
    assert main.storable("a\ud800b\x00c") == "a?bc"


def test_an_empty_key_is_never_loaded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    keys = tmp_path / "keys.json"
    keys.write_text('{"": {"name": "x", "role": "admin"}, "k": {"name": "y", "role": "scraper"}}')
    monkeypatch.setattr(main, "KEYS_FILE", keys)
    monkeypatch.setattr(main, "api_keys", {})
    main.reload_keys()
    assert list(main.api_keys) == ["k"]
