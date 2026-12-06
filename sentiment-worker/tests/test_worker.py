import pytest

import worker
from llm import ClassificationResult, LLMClient, LLMContentError, LLMSystemError

ITEM: dict[str, object] = {"scrape_result_id": 7, "url": "https://x.gov", "text": "word " * 2000}


class FakeLLM(LLMClient):
    def __init__(self, outcomes: list[ClassificationResult | Exception]):
        super().__init__("openrouter", "m", "k", "http://x")
        self.outcomes = outcomes
        self.calls = 0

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
