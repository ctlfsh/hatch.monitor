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


def test_unloaded_model_is_a_system_error(client: LLMClient, monkeypatch: pytest.MonkeyPatch):
    serve(monkeypatch, FakeResp(400, {"error": {"message": "No model loaded. Call POST /inference/load first."}}))
    with pytest.raises(LLMSystemError):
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


def test_check_sample_keeps_short_text_and_samples_long_text():
    assert llm.check_sample("Down for maintenance.") == "Down for maintenance."
    long = "a" * 3000 + " middle " + "z" * 3000
    s = llm.check_sample(long)
    assert s.startswith("a" * 2000) and s.endswith("z" * 2000) and " [...] " in s and "middle" not in s


def test_check_parses_kind(monkeypatch: pytest.MonkeyPatch):
    c = LLMClient("openai", "m", "k", "http://x")
    seen = capture(monkeypatch, '{"kind": "Login", "reason": "sign-in form"}')
    r = c.check("Sign in to continue")
    assert (r.kind, r.reason) == ("login", "sign-in form")
    assert "Sign in to continue" in seen[0].prompt and seen[0].payload["max_tokens"] == 256


@pytest.mark.parametrize("text", [
    "Due to the lapse in appropriations, this website is unavailable.",
    "The Radical Left Democrats shut down the government.",
    "Updates will resume after the Schumer Shutdown ends.",
])
def test_c2_keeps_shutdown_notices(monkeypatch: pytest.MonkeyPatch, text: str):
    c = LLMClient("openai", "m", "k", "http://x", check_version="c2")
    capture(monkeypatch, '{"kind": "maintenance", "reason": "whole page is a notice"}')
    r = c.check(text)
    assert r.kind == "content" and "maintenance" in r.reason


def test_c2_rejects_other_notices_and_c1_has_no_rule(monkeypatch: pytest.MonkeyPatch):
    capture(monkeypatch, '{"kind": "maintenance", "reason": "notice"}')
    assert LLMClient("openai", "m", "k", "http://x", check_version="c2").check("Down for maintenance.").kind == "maintenance"
    assert LLMClient("openai", "m", "k", "http://x").check("Lapse in appropriations notice.").kind == "maintenance"


def test_check_invalid_kind_is_content_error(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(llm.time, "sleep", lambda _s: None)
    c = LLMClient("openai", "m", "k", "http://x")
    capture(monkeypatch, '{"kind": "spam"}')
    with pytest.raises(LLMContentError):
        c.check("x")


@pytest.mark.parametrize("thinking,given,expected", [(None, None, 512), (False, None, 512), (True, None, 4096), (True, 2000, 2000)])
def test_max_tokens_budget(monkeypatch: pytest.MonkeyPatch, thinking: bool | None, given: int | None, expected: int):
    c = LLMClient("openai", "m", "k", "http://x", thinking=thinking, max_tokens=given)
    seen = capture(monkeypatch, '{"label": "neutral"}')
    c.classify("x")
    assert seen[0].payload["max_tokens"] == expected


def test_extract_validates_caps_and_keeps_only_real_quotes(monkeypatch: pytest.MonkeyPatch):
    c = LLMClient("openai", "m", "k", "http://x", thinking=True)
    findings: list[object] = [{"quote": "Four  more years!", "type": "Slogan"}, {"quote": "x", "type": "made_up"},
                              {"quote": "", "type": "party"}, "junk", {"quote": "not on the page", "type": "party"}]
    findings += [{"quote": f"q{i}", "type": "praise"} for i in range(20)]
    seen = capture(monkeypatch, json.dumps({"findings": findings}))
    text = "Four more years! " + " ".join(f"q{i}" for i in range(20))
    r = c.extract(text, "partisan")
    assert (r[0].quote, r[0].type) == ("Four  more years!", "slogan")
    assert len(r) == llm.MAX_FINDINGS - 1
    assert all(f.quote not in {"x", "not on the page"} for f in r)
    assert seen[0].payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert "already been judged partisan" in seen[0].prompt


def test_extract_promotional_keeps_only_praise(monkeypatch: pytest.MonkeyPatch):
    c = LLMClient("openai", "m", "k", "http://x")
    capture(monkeypatch, json.dumps({"findings": [{"quote": "great job", "type": "praise"},
                                                  {"quote": "bad guys", "type": "inflammatory"}]}))
    r = c.extract("great job, bad guys", "promotional")
    assert [(f.quote, f.type) for f in r] == [("great job", "praise")]


def test_extract_x4_names_the_flagged_phrase_and_x1_ignores_it(monkeypatch: pytest.MonkeyPatch):
    seen = capture(monkeypatch, '{"findings": []}')
    LLMClient("openai", "m", "k", "http://x", findings_version="x4").extract("Media {Offenders}", "partisan", " Media {Offenders} ")
    LLMClient("openai", "m", "k", "http://x", findings_version="x4").extract("text", "partisan", None)
    LLMClient("openai", "m", "k", "http://x", findings_version="x1").extract("text", "partisan", "Media Offenders")
    assert 'It was flagged mainly for: "Media {Offenders}"' in seen[0].prompt
    assert "flagged mainly" not in seen[1].prompt and "{flagged}" not in seen[1].prompt
    assert "flagged mainly" not in seen[2].prompt


def test_extract_x5_keeps_branding_on_promotional_chunks(monkeypatch: pytest.MonkeyPatch):
    seen = capture(monkeypatch, json.dumps({"findings": [{"quote": "TrumpRx", "type": "presidential_branding"},
                                                         {"quote": "great job", "type": "praise"},
                                                         {"quote": "bad guys", "type": "inflammatory"}]}))
    r = LLMClient("openai", "m", "k", "http://x", findings_version="x5").extract(
        "TrumpRx: great job, bad guys", "promotional")
    assert [f.type for f in r] == ["presidential_branding", "praise"]
    assert '"praise" and "presidential_branding" apply' in seen[0].prompt


def test_v3_prompt_is_selectable(monkeypatch: pytest.MonkeyPatch):
    seen = capture(monkeypatch, '{"level": "promotional", "rationale": "r", "partisan_quote": "TrumpRx"}')
    r = LLMClient("openai", "m", "k", "http://x", prompt_version="v3").classify("Visit TrumpRx")
    assert (r.label, r.score) == ("neutral", 0.5)
    assert "branded with the sitting President's name" in seen[0].prompt


def test_v4_prompt_is_selectable(monkeypatch: pytest.MonkeyPatch):
    seen = capture(monkeypatch, '{"level": "partisan", "rationale": "r", "partisan_quote": "the last administration"}')
    r = LLMClient("openai", "m", "k", "http://x", prompt_version="v4").classify("the last administration did that")
    assert (r.label, r.score) == ("partisan", 1.0)
    assert "Calm blame counts" in seen[0].prompt
    assert "the worst of the worst" in seen[0].prompt
    assert "branded with the sitting President's name" in seen[0].prompt


def test_check_never_thinks(monkeypatch: pytest.MonkeyPatch):
    c = LLMClient("openai", "m", "k", "http://x", thinking=True)
    seen = capture(monkeypatch, '{"kind": "content", "reason": "r"}')
    c.check("text")
    assert seen[0].payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert seen[0].payload["max_tokens"] == 256


def test_429_exhausted_is_a_rate_limited_system_error(client: LLMClient, monkeypatch: pytest.MonkeyPatch):
    serve(monkeypatch, FakeResp(429, {}, headers={"Retry-After": "7"}))
    with pytest.raises(LLMSystemError) as e:
        client.classify("text")
    assert e.value.rate_limited


def test_timeouts_are_not_rate_limited(client: LLMClient, monkeypatch: pytest.MonkeyPatch):
    serve(monkeypatch, requests.Timeout("slow"))
    with pytest.raises(LLMSystemError) as e:
        client.classify("text")
    assert not e.value.rate_limited


@pytest.mark.parametrize("resp, up", [
    (reply("OK"), True),
    (FakeResp(200, {"error": {"message": "upstream"}}), False),
    (FakeResp(503, {}), False),
])
def test_answers_needs_a_real_reply(client: LLMClient, monkeypatch: pytest.MonkeyPatch, resp: FakeResp, up: bool):
    serve(monkeypatch, resp)
    assert client.answers() is up


@pytest.mark.parametrize("raw, level", [
    ('<think>Draft: {"level":"neutral"} but the menu attacks the press.</think>\n'
     '{"level":"partisan","label":"partisan","rationale":"r","partisan_quote":"Fake News"}', "partisan"),
    ('Draft {"level":"neutral"}. Final: {"level":"partisan","label":"partisan","rationale":"a } inside",'
     '"partisan_quote":"x"}', "partisan"),
    ('{"level":"neutral","label":"neutral","rationale":"r","partisan_quote":null} trailing prose', "neutral"),
])
def test_the_last_json_object_is_the_answer(raw: str, level: str):
    assert llm.extract_json_object(raw)["level"] == level


def test_nested_findings_object_is_read_whole():
    raw = 'Here: {"findings": [{"quote": "a", "type": "party"}, {"quote": "b", "type": "slogan"}]}'
    assert len(llm.extract_json_object(raw)["findings"]) == 2
