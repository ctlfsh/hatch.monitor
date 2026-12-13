import pytest
from fastapi.testclient import TestClient

import main

KEYS = {
    "scraper-key": main.Caller(name="scraper-1", role="scraper"),
    "admin-key": main.Caller(name="admin", role="admin"),
}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(main, "api_keys", KEYS)
    return TestClient(main.app)


def test_healthz_needs_no_key(client: TestClient) -> None:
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
