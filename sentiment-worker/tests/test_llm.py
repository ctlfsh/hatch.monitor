import json
from dataclasses import dataclass

import pytest
import requests

import llm
from llm import LLMClient, LLMContentError, LLMSystemError


class FakeResp:
    def __init__(self, status: int, body: object = None, text: str | None = None,
                 headers: dict[str, str] | None = None):
        self.status_code = status
        self._body = body
        self.text = text if text is not None else json.dumps(body)
        self.headers = headers or {}

    def json(self) -> object:
        if self._body is None:
            raise ValueError("not json")
        return self._body


def reply(content: str) -> FakeResp:
    return FakeResp(200, {"choices": [{"message": {"content": content}}]})


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> LLMClient:
    monkeypatch.setattr(llm.time, "sleep", lambda _s: None)
    return LLMClient("openrouter", "m", "k", "http://x", max_retries=2, timeout=1)


def serve(monkeypatch: pytest.MonkeyPatch, *responses: FakeResp | Exception) -> list[int]:
    calls: list[int] = []
    seq = list(responses)

    def post(*_a: object, **_k: object) -> FakeResp:
        calls.append(1)
        r = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(llm.requests, "post", post)
    return calls


def test_parse_ok(client: LLMClient, monkeypatch: pytest.MonkeyPatch):
    serve(monkeypatch, reply('{"label": "Partisan", "rationale": "r", "partisan_quote": "q"}'))
    r = client.classify("text")
    assert (r.label, r.score, r.partisan_quote) == ("partisan", 1.0, "q")


def test_parse_fenced_neutral(client: LLMClient, monkeypatch: pytest.MonkeyPatch):
    serve(monkeypatch, reply('```json\n{"label": "neutral", "rationale": "r"}\n```'))
    r = client.classify("text")
    assert (r.label, r.score, r.partisan_quote) == ("neutral", 0.0, None)


def test_unparseable_retried_once_then_content_error(client: LLMClient, monkeypatch: pytest.MonkeyPatch):
    calls = serve(monkeypatch, reply("I think it's fine"))
    with pytest.raises(LLMContentError):
        client.classify("text")
    assert len(calls) == 2


def test_invalid_label_is_content_error(client: LLMClient, monkeypatch: pytest.MonkeyPatch):
    serve(monkeypatch, reply('{"label": "maybe"}'))
    with pytest.raises(LLMContentError):
        client.classify("text")


def test_400_is_content_error(client: LLMClient, monkeypatch: pytest.MonkeyPatch):
    calls = serve(monkeypatch, FakeResp(400, {"error": "bad"}))
    with pytest.raises(LLMContentError):
        client.classify("text")
    assert len(calls) == 1


@pytest.mark.parametrize("status", [401, 402, 403])
def test_auth_is_system_error_no_retry(client: LLMClient, monkeypatch: pytest.MonkeyPatch, status: int):
    calls = serve(monkeypatch, FakeResp(status, {"error": "x"}))
    with pytest.raises(LLMSystemError):
        client.classify("text")
    assert len(calls) == 1


@pytest.mark.parametrize("resp", [
    FakeResp(200, None, text="<html>gateway</html>"),
    FakeResp(200, {"error": {"message": "upstream"}}),
    FakeResp(200, {"choices": []}),
    FakeResp(200, {"choices": [{"finish_reason": "error"}]}),
    FakeResp(200, {"choices": None}),
])
def test_malformed_200_is_transient_then_system_error(client: LLMClient, monkeypatch: pytest.MonkeyPatch,
                                                      resp: FakeResp):
    calls = serve(monkeypatch, resp)
    with pytest.raises(LLMSystemError):
        client.classify("text")
    assert len(calls) == 3


def test_malformed_then_ok_recovers(client: LLMClient, monkeypatch: pytest.MonkeyPatch):
    serve(monkeypatch, FakeResp(200, {"error": "x"}), reply('{"label": "neutral"}'))
    assert client.classify("text").label == "neutral"


def test_5xx_and_network_errors_are_system_errors(client: LLMClient, monkeypatch: pytest.MonkeyPatch):
    serve(monkeypatch, FakeResp(502, {"error": "x"}), requests.ConnectionError("down"), FakeResp(503, {}))
    with pytest.raises(LLMSystemError):
        client.classify("text")


def test_429_retry_after(client: LLMClient, monkeypatch: pytest.MonkeyPatch):
    serve(monkeypatch, FakeResp(429, {}, headers={"Retry-After": "7"}), reply('{"label": "neutral"}'))
    assert client.classify("text").label == "neutral"


@dataclass
class Sent:
    payload: dict[str, object]
    headers: dict[str, str]
    prompt: str


def capture(monkeypatch: pytest.MonkeyPatch, content: str) -> list[Sent]:
    seen: list[Sent] = []

    def post(_url: str, json: dict[str, object], headers: dict[str, str], timeout: int) -> FakeResp:
        messages = json["messages"]
        assert isinstance(messages, list)
        user = messages[1]
        assert isinstance(user, dict)
        seen.append(Sent(json, headers, str(user["content"])))
        return reply(content)

    monkeypatch.setattr(llm.requests, "post", post)
    return seen


@pytest.mark.parametrize("level,label,score", [
    ("partisan", "partisan", 1.0), ("Promotional", "neutral", 0.5), ("neutral", "neutral", 0.0),
])
def test_v2_level_maps_to_label_and_score(monkeypatch: pytest.MonkeyPatch, level: str, label: str, score: float):
    c = LLMClient("openai", "m", "k", "http://x", prompt_version="v2")
    capture(monkeypatch, json.dumps({"level": level, "label": "partisan", "partisan_quote": "q"}))
    r = c.classify("text")
    assert (r.label, r.score) == (label, score)


def test_v2_invalid_level_is_content_error(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(llm.time, "sleep", lambda _s: None)
    c = LLMClient("openai", "m", "k", "http://x", prompt_version="v2")
    capture(monkeypatch, '{"level": "spicy"}')
    with pytest.raises(LLMContentError):
        c.classify("text")


def test_prompt_version_selects_prompt_and_thinking_flag(monkeypatch: pytest.MonkeyPatch):
    c = LLMClient("openai", "m", "secret", "http://x", prompt_version="v2", thinking=False)
    seen = capture(monkeypatch, '{"level": "neutral"}')
    c.classify("hello world")
    assert seen[0].payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert "promotional" in seen[0].prompt
    assert seen[0].headers["Authorization"] == "Bearer secret"


def test_defaults_send_no_thinking_flag_and_v1_prompt(monkeypatch: pytest.MonkeyPatch):
    c = LLMClient("ollama", "m", "", "http://x")
    seen = capture(monkeypatch, '{"label": "neutral"}')
    c.classify("hello")
    assert "chat_template_kwargs" not in seen[0].payload
    assert seen[0].prompt.startswith("You are a sentiment classifier")
    assert "Authorization" not in seen[0].headers


def test_unknown_prompt_version_rejected():
    with pytest.raises(ValueError):
        LLMClient("openai", "m", "", "http://x", prompt_version="v9")
