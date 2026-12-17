from pathlib import Path

import pytest

from llm import chunk_text
from slogans import ChunkLabel, Hit, slogan_hits, with_slogans

ROOT = Path(__file__).resolve().parents[2]
NEUTRAL: ChunkLabel = {"label": "neutral", "score": 0.0, "rationale": "r", "partisan_quote": None, "findings": []}


def test_the_tools_copy_is_identical():
    assert (ROOT / "tools" / "slogans.py").read_bytes() == (ROOT / "sentiment-worker" / "slogans.py").read_bytes()


@pytest.mark.parametrize("text", [
    "HHS Launches MAHA Action Plan to Curb Psychiatric Overprescribing",
    "America First Seafood Strategy",
    "MAKING AMERICA SAFE AGAIN",
    "Make America\nHealthy Again",
    "Make America Beautiful Again Commission",
    "Promises Made,\n Promises Kept",
    "Build Back Better Regional Challenge",
    "Yes, we did. Yes, we can.",
    "We’re not going back!",
    "Join the MAGA movement",
])
def test_slogans_of_any_party_count_in_names_too(text: str):
    assert slogan_hits([text])[0]


@pytest.mark.parametrize("text", [
    "President Hubert Maga of Dahomey",
    "Yes, we can help you apply for benefits",
    "We're not going back to paper forms",
    "Petition of America First Legal Foundation for Rulemaking",
    "EPA Finalizes Phase 1 of Agency Reconsideration of the Flawed Biden-era Plan",
    "Making America stronger",
])
def test_other_text_is_left_to_the_model(text: str):
    assert slogan_hits([text]) == [[]]


def test_a_slogan_cut_by_the_chunking_counts_once():
    text = "word " * 797 + "Make America Healthy Again " + "word " * 100
    chunks = chunk_text(text)
    assert not any("Make America Healthy Again" in c for c in chunks)
    assert [len(h) for h in slogan_hits(chunks)] == [1, 0]


def test_the_quote_is_the_line_or_the_words_around():
    assert slogan_hits(["Home\nHHS Launches MAHA Plan\nContact"])[0] == [Hit("MAHA", "HHS Launches MAHA Plan")]
    long = "alpha " * 100 + "MAHA " + "omega " * 100
    (hit,) = slogan_hits([long])[0]
    assert "MAHA" in hit.quote and hit.quote in long and len(hit.quote) <= 200


def test_a_neutral_chunk_becomes_partisan():
    got = with_slogans(NEUTRAL, [Hit("MAHA", "The MAHA Report")])
    assert (got["label"], got["partisan_quote"], got["findings"]) == \
        ("partisan", "The MAHA Report", [{"quote": "The MAHA Report", "type": "slogan"}])
    assert with_slogans(NEUTRAL, []) is NEUTRAL


def test_what_the_model_found_is_kept():
    attack: ChunkLabel = {"label": "partisan", "score": 1.0, "rationale": "Attacks the press.", "partisan_quote": "q",
                          "findings": [{"quote": str(i), "type": "inflammatory"} for i in range(10)]}
    got = with_slogans(attack, [Hit("MAHA", "The MAHA Report")] * 2)
    assert (got["score"], got["rationale"], got["partisan_quote"]) == (1.0, "Attacks the press.", "q")
    assert got["findings"] is not None and len(got["findings"]) == 10
    assert got["findings"][-1] == {"quote": "The MAHA Report", "type": "slogan"}
