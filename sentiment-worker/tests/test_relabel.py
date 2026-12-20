import json
from pathlib import Path

import pytest

import relabel_archive
from llm import ClassificationResult, ContentCheckResult, Finding, LLMClient


class FakeLLM(LLMClient):
    def __init__(self, result: ClassificationResult):
        super().__init__("openai", "m", "k", "http://x")
        self.result = result

    def check(self, text: str) -> ContentCheckResult:
        return ContentCheckResult("content", "ok")

    def classify(self, chunk: str) -> ClassificationResult:
        return self.result

    def extract(self, chunk: str, level: str, flagged_quote: str | None = None) -> list[Finding]:
        return [Finding(quote="Democrats have shut down the government", type="party")]


def test_a_paraphrased_quote_is_replaced_by_one_on_the_page():
    text = "Notice: Democrats have shut down the government. Services continue."
    r = ClassificationResult("partisan", 1.0, "r", "The Democrats closed the government")
    out = relabel_archive.label("h", text, FakeLLM(r), 4000)
    assert out["partisan_quote"] == "Democrats have shut down the government"


def test_a_cut_off_last_line_is_dropped(tmp_path: Path):
    path = tmp_path / "out.jsonl"
    path.write_text(json.dumps({"text_hash": "a"}) + "\n" + '{"text_hash": "b", "lab', encoding="utf-8")
    assert [r["text_hash"] for r in relabel_archive.read_done(path)] == ["a"]
    assert path.read_text(encoding="utf-8") == json.dumps({"text_hash": "a"}) + "\n"


def test_a_bad_line_in_the_middle_is_an_error(tmp_path: Path):
    path = tmp_path / "out.jsonl"
    path.write_text('{"text_hash": "a"\n' + json.dumps({"text_hash": "b"}) + "\n", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        relabel_archive.read_done(path)


def test_missing_output_means_nothing_done(tmp_path: Path):
    assert relabel_archive.read_done(tmp_path / "none.jsonl") == []
