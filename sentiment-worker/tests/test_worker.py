import pytest

import worker
from llm import (ClassificationResult, ContentCheckResult, Finding, LLMClient, LLMContentError, LLMRejectedError,
                 LLMSystemError, checked_quote)

ITEM: dict[str, object] = {"scrape_result_id": 7, "url": "https://x.gov", "text": "word " * 2000}


class FakeLLM(LLMClient):
    def __init__(self, outcomes: list[ClassificationResult | Exception]):
        super().__init__("openrouter", "m", "k", "http://x")
        self.outcomes = outcomes
        self.calls = 0
        self.up = False

    def answers(self) -> bool:
        return self.up

    def classify(self, chunk: str) -> ClassificationResult:
        o = self.outcomes[min(self.calls, len(self.outcomes) - 1)]
        self.calls += 1
        if isinstance(o, Exception):
            raise o
        return o


NEUTRAL = ClassificationResult(label="neutral", score=0.0, rationale="r", partisan_quote=None)
PARTISAN = ClassificationResult(label="partisan", score=1.0, rationale="r", partisan_quote="q")


@pytest.fixture
def sink(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[object]]:
    out: dict[str, list[object]] = {"batches": [], "failures": []}

    def post_batch(payload: dict[str, object]) -> dict[str, object]:
        out["batches"].append(payload)
        return {"ok": True, "inserted": 3}

    def failure(sid: int, model: str, pv: str, error: str) -> None:
        out["failures"].append((sid, error))

    monkeypatch.setattr(worker, "post_sentiment_batch", post_batch)
    monkeypatch.setattr(worker, "report_failure", failure)
    return out


def test_all_chunks_one_batch(sink: dict[str, list[object]]):
    llm = FakeLLM([NEUTRAL, PARTISAN, NEUTRAL])
    assert worker.process_item(ITEM, llm, "m", "v1", 4000) == "ok"
    assert llm.calls == 3 and sink["failures"] == []
    (payload,) = sink["batches"]
    assert isinstance(payload, dict)
    assert [c["chunk_index"] for c in payload["chunks"]] == [0, 1, 2]
    assert [c["label"] for c in payload["chunks"]] == ["neutral", "partisan", "neutral"]


def test_content_error_mid_item_posts_nothing(sink: dict[str, list[object]]):
    llm = FakeLLM([NEUTRAL, LLMContentError("bad")])
    assert worker.process_item(ITEM, llm, "m", "v1", 4000) == "failed"
    assert sink["batches"] == [] and len(sink["failures"]) == 1


@pytest.mark.parametrize("exc", [LLMSystemError("down"), RuntimeError("surprise")])
def test_system_error_blames_nothing(sink: dict[str, list[object]], exc: Exception):
    llm = FakeLLM([NEUTRAL, exc])
    assert worker.process_item(ITEM, llm, "m", "v1", 4000) == "system_error"
    assert sink["batches"] == [] and sink["failures"] == []


def test_empty_text_is_failure(sink: dict[str, list[object]]):
    llm = FakeLLM([NEUTRAL])
    assert worker.process_item({"scrape_result_id": 8, "text": None}, llm, "m", "v1", 4000) == "failed"
    assert llm.calls == 0 and sink["failures"] == [(8, "empty text")]


def test_post_error(monkeypatch: pytest.MonkeyPatch, sink: dict[str, list[object]]):
    def boom(_p: dict[str, object]) -> dict[str, object]:
        raise RuntimeError("503")
    monkeypatch.setattr(worker, "post_sentiment_batch", boom)
    assert worker.process_item(ITEM, FakeLLM([NEUTRAL]), "m", "v1", 4000) == "post_error"
    assert sink["failures"] == []


class FakeChecker(LLMClient):
    def __init__(self, outcomes: list[ContentCheckResult | Exception]):
        super().__init__("openai", "m", "k", "http://x")
        self.outcomes = outcomes
        self.calls = 0

    def check(self, text: str) -> ContentCheckResult:
        o = self.outcomes[min(self.calls, len(self.outcomes) - 1)]
        self.calls += 1
        if isinstance(o, Exception):
            raise o
        return o


@pytest.fixture
def check_sink(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []

    def post(payload: dict[str, object]) -> dict[str, object]:
        out.append(payload)
        return {"ok": True, "inserted": 2}

    monkeypatch.setattr(worker, "post_check_batch", post)
    return out


def test_check_items_posts_one_batch(check_sink: list[dict[str, object]]):
    llm = FakeChecker([ContentCheckResult("maintenance", "down"), LLMContentError("garbled")])
    batch: list[dict[str, object]] = [ITEM, {"scrape_result_id": "8", "url": "https://y.gov", "text": "hi"}]
    assert worker.check_items(batch, llm, "m", "c1") == "ok"
    (payload,) = check_sink
    checks = payload["checks"]
    assert isinstance(checks, list)
    assert [(c["scrape_result_id"], c["kind"]) for c in checks] == [(7, "maintenance"), (8, "content")]


def test_check_items_system_error_posts_nothing(check_sink: list[dict[str, object]]):
    llm = FakeChecker([LLMSystemError("down")])
    assert worker.check_items([ITEM], llm, "m", "c1") == "system_error"
    assert check_sink == []


def test_reported_prompt_version():
    assert worker.reported_prompt_version("v2", None) == "v2"
    assert worker.reported_prompt_version("v2", False) == "v2"
    assert worker.reported_prompt_version("v2", True) == "v2+think"
    assert worker.reported_prompt_version("v2", True, "x1") == "v2+think+x1"
    assert worker.reported_prompt_version("v2", True, "x1", True) == "v2+think+x1+s1"


def test_findings_only_extracted_for_flagged_chunks(sink: dict[str, list[object]]):
    promo = ClassificationResult(label="neutral", score=0.5, rationale="r", partisan_quote="p")
    llm = FakeLLM([NEUTRAL, PARTISAN, promo])
    levels: list[str] = []
    flagged: list[str | None] = []

    def extract(chunk: str, level: str, flagged_quote: str | None = None) -> list[Finding]:
        levels.append(level)
        flagged.append(flagged_quote)
        return [Finding(quote="q", type="praise")]

    llm.extract = extract
    assert worker.process_item(ITEM, llm, "m", "v2+x1", 4000, findings_on=True) == "ok"
    assert levels == ["partisan", "promotional"]
    assert flagged == [PARTISAN.partisan_quote, "p"]
    (payload,) = sink["batches"]
    assert isinstance(payload, dict)
    assert [c["findings"] for c in payload["chunks"]] == [[], [{"quote": "q", "type": "praise"}],
                                                          [{"quote": "q", "type": "praise"}]]


def test_chunk_label_carries_findings():
    assert worker.chunk_label(NEUTRAL)["findings"] is None
    r = ClassificationResult(label="partisan", score=1.0, rationale="r", partisan_quote="q",
                             findings=[Finding(quote="q", type="slogan")])
    assert worker.chunk_label(r)["findings"] == [{"quote": "q", "type": "slogan"}]


@pytest.mark.parametrize("on, label", [(True, "partisan"), (False, "neutral")])
def test_slogans_count_only_when_turned_on(sink: dict[str, list[object]], on: bool, label: str):
    item = ITEM | {"text": "HHS Launches MAHA Action Plan"}
    assert worker.process_item(item, FakeLLM([NEUTRAL]), "m", "v", 4000, slogans_on=on) == "ok"
    (payload,) = sink["batches"]
    assert isinstance(payload, dict)
    assert [c["label"] for c in payload["chunks"]] == [label]


def test_parse_slogans():
    assert worker.parse_slogans("s1") and not worker.parse_slogans("off") and not worker.parse_slogans("")
    with pytest.raises(SystemExit):
        worker.parse_slogans("s9")


def test_a_page_that_always_times_out_is_recorded_if_the_server_is_up(sink: dict[str, list[object]]):
    llm = FakeLLM([LLMSystemError("timed out")])
    assert worker.process_item(ITEM, llm, "m", "v1", 4000) == "system_error" and sink["failures"] == []
    llm.up = True
    assert worker.process_item(ITEM, llm, "m", "v1", 4000) == "failed" and len(sink["failures"]) == 1


def test_a_server_that_refuses_everything_is_not_blamed_on_the_page(sink: dict[str, list[object]]):
    llm = FakeLLM([LLMRejectedError("HTTP 400: The model has crashed")])
    assert worker.process_item(ITEM, llm, "m", "v1", 4000) == "system_error" and sink["failures"] == []
    llm.up = True
    assert worker.process_item(ITEM, llm, "m", "v1", 4000) == "failed"


def test_one_bad_page_does_not_lose_the_other_checks(monkeypatch: pytest.MonkeyPatch):
    posted: list[list[dict[str, object]]] = []

    def post(payload: dict[str, object]) -> dict[str, object]:
        checks = payload["checks"]
        assert isinstance(checks, list)
        posted.append(checks)
        return {"inserted": len(checks)}

    class Checks(FakeLLM):
        def check(self, text: str) -> ContentCheckResult:
            if text == "bad":
                raise LLMSystemError("timed out")
            return ContentCheckResult("error", "r")

    monkeypatch.setattr(worker, "post_check_batch", post)
    batch: list[dict[str, object]] = [{"scrape_result_id": i, "text": t} for i, t in enumerate(["a", "bad", "c"])]
    llm = Checks([])
    assert worker.check_items(batch, llm, "m", "c2") == "system_error"
    assert [c["kind"] for c in posted.pop()] == ["error"]
    llm.up = True
    assert worker.check_items(batch, llm, "m", "c2") == "ok"
    assert [c["kind"] for c in posted.pop()] == ["error", "content", "error"]


def test_a_quote_that_is_not_on_the_page_is_replaced():
    chunk = "Thanks to the Secretary. Democrats have\nshut down the government."
    praise, blame = Finding("Thanks to the Secretary", "praise"), Finding("Democrats have shut down", "party")

    def quote(q: str, label: str, findings: list[Finding] | None) -> str | None:
        return checked_quote(chunk, ClassificationResult(label, 1.0, "r", q, findings))

    assert quote("Democrats have shut down the government", "partisan", [blame]) == \
        "Democrats have shut down the government"
    assert quote("The Democrats closed the government", "partisan", [praise, blame]) == "Democrats have shut down"
    assert quote("The Democrats closed the government", "partisan", [praise]) is None
    assert quote("Many thanks", "neutral", [praise]) == "Thanks to the Secretary"
    assert quote("made up", "partisan", None) is None


def test_rate_limit_is_an_outage_even_when_the_probe_gets_through(sink: dict[str, list[object]]):
    llm = FakeLLM([LLMSystemError("429", rate_limited=True)])
    llm.up = True
    assert worker.process_item(ITEM, llm, "m", "v1", 4000) == "system_error"
    assert sink["failures"] == []


def test_unreadable_findings_keep_the_label(sink: dict[str, list[object]]):
    llm = FakeLLM([PARTISAN])

    def extract(chunk: str, level: str, flagged_quote: str | None = None) -> list[Finding]:
        raise LLMContentError("cut off at the token limit")

    llm.extract = extract
    item = ITEM | {"text": "q is on the page"}
    assert worker.process_item(item, llm, "m", "v4+x5", 4000, findings_on=True) == "ok"
    (payload,) = sink["batches"]
    assert isinstance(payload, dict)
    assert [(c["label"], c["findings"], c["partisan_quote"]) for c in payload["chunks"]] == [("partisan", None, "q")]


def test_refused_findings_still_go_to_the_outage_check(sink: dict[str, list[object]]):
    llm = FakeLLM([PARTISAN])

    def extract(chunk: str, level: str, flagged_quote: str | None = None) -> list[Finding]:
        raise LLMRejectedError("HTTP 400: The model has crashed")

    llm.extract = extract
    assert worker.process_item(ITEM, llm, "m", "v4+x5", 4000, findings_on=True) == "system_error"
    assert sink["batches"] == [] and sink["failures"] == []


class StallingLLM(FakeLLM):
    """Times out on every chunk; the probe gets the answers given, one per call."""
    def __init__(self, probes: list[bool]):
        super().__init__([LLMSystemError("timed out")])
        self.probes = probes

    def answers(self) -> bool:
        return self.probes.pop(0)


def test_a_page_that_stalls_the_server_again_once_it_answers_is_failed(sink: dict[str, list[object]]):
    # First try: the probe is stuck behind the page's own abandoned requests. Second try: the server answers
    # before the page is sent, then the page stalls it again.
    llm, suspect = StallingLLM([False, True, False]), worker.OutageSuspect()
    assert worker.run_item(ITEM, llm, "m", "v1", 4000, False, False, suspect) == "system_error"
    assert suspect.scrape_result_id == 7 and sink["failures"] == []
    assert worker.run_item(ITEM, llm, "m", "v1", 4000, False, False, suspect) == "failed"
    assert sink["failures"] == [(7, "brought on an outage again as soon as the server answered")]
    assert suspect.scrape_result_id is None


def test_a_page_is_not_retried_or_blamed_while_the_outage_lasts(sink: dict[str, list[object]]):
    llm, suspect = StallingLLM([False, False, False]), worker.OutageSuspect()
    for _ in range(3):
        assert worker.run_item(ITEM, llm, "m", "v1", 4000, False, False, suspect) == "system_error"
    assert sink["failures"] == [] and llm.probes == [] and suspect.scrape_result_id == 7


def test_a_page_that_goes_through_after_an_outage_is_no_longer_suspect(sink: dict[str, list[object]]):
    llm, suspect = FakeLLM([LLMSystemError("timed out"), NEUTRAL]), worker.OutageSuspect()
    assert worker.run_item(ITEM, llm, "m", "v1", 4000, False, False, suspect) == "system_error"
    llm.up = True
    assert worker.run_item(ITEM, llm, "m", "v1", 4000, False, False, suspect) == "ok"
    assert suspect.scrape_result_id is None and sink["failures"] == [] and len(sink["batches"]) == 1


def test_an_outage_on_another_page_does_not_fail_the_suspect(sink: dict[str, list[object]]):
    llm, suspect = StallingLLM([False, False]), worker.OutageSuspect(scrape_result_id=99)
    assert worker.run_item(ITEM, llm, "m", "v1", 4000, False, False, suspect) == "system_error"
    assert sink["failures"] == [] and suspect.scrape_result_id == 7
