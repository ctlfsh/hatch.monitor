"""Campaign slogans, matched by a fixed list instead of the model, so the same words always get the same label.

They count for any party, and inside the names of programs. Names of outside organizations do not count here;
the model still judges those.

tools/slogans.py is a copy of this file (sentiment-worker/tests/test_slogans.py compares them). A change to the
list or the rules needs a new VERSION, so labels made with different lists never mix.
"""
import re
from collections.abc import Sequence
from typing import NamedTuple, TypedDict

VERSION = "s1"
SUFFIX = f"+{VERSION}"

# Below the model's own partisan score, so a page's shown quote is the model's finding when it has one.
SLOGAN_SCORE = 0.9
MAX_FINDINGS = 10
MAX_NEW_FINDINGS = 3
MAX_QUOTE = 200
QUOTE_BEFORE, QUOTE_AFTER = 60, 100


class Slogan(NamedTuple):
    owner: str
    pattern: re.Pattern[str]


def _slogan(owner: str, pattern: str, flags: int = re.IGNORECASE) -> Slogan:
    return Slogan(owner, re.compile(pattern.replace(" ", r"\s+"), flags))


# Acronyms match in capitals only. Everyday phrases match only where no ordinary sentence continues them.
SLOGANS = (
    _slogan("Trump", r"\bmak(?:e|ing) america \w+(?: \w+)? again\b"),
    _slogan("Trump", r"\bMAGA\b", 0),
    _slogan("Trump", r"\bamerica first\b(?! (?:legal|policy institute)\b)"),
    _slogan("Trump", r"\bkeep america great\b"),
    _slogan("Trump", r"\bpromises made[,.]? promises kept\b"),
    _slogan("Kennedy", r"\bMAHA\b", 0),
    _slogan("Biden", r"\bbuild back better\b"),
    _slogan("Obama", r"\b(?:Yes,? [Ww]e [Cc]an|YES,? WE CAN)\b(?! [a-z])", 0),
    _slogan("Harris", r"\b(?:We['’]re [Nn]ot [Gg]oing [Bb]ack|WE['’]RE NOT GOING BACK)\b(?! [a-z])", 0),
)


class Hit(NamedTuple):
    phrase: str
    quote: str


class StoredFinding(TypedDict):
    quote: str
    type: str


class ChunkLabel(TypedDict):
    label: str
    score: float
    rationale: str
    partisan_quote: str | None
    findings: list[StoredFinding] | None


def _squash(s: str) -> str:
    return " ".join(s.split())


def _quote(text: str, start: int, end: int) -> str:
    """The line the slogan is on, or the words around it when that line is long."""
    left = text.rfind("\n", 0, start) + 1
    right = text.find("\n", end)
    right = len(text) if right == -1 else right
    if right - left > MAX_QUOTE:
        if start - left > QUOTE_BEFORE:
            space = text.find(" ", start - QUOTE_BEFORE, start)
            left = start if space == -1 else space
        if right - end > QUOTE_AFTER:
            right = max(text.rfind(" ", end, end + QUOTE_AFTER), end)
    return _squash(text[left:right])


def slogan_hits(chunks: Sequence[str]) -> list[list[Hit]]:
    """For each chunk, the slogans that start in it, in page order. One cut in two by the chunking still counts."""
    out: list[list[Hit]] = []
    for i, chunk in enumerate(chunks):
        text = f"{chunk} {chunks[i + 1][:MAX_QUOTE]}" if i + 1 < len(chunks) else chunk
        found = sorted((m.start(), m.end()) for s in SLOGANS for m in s.pattern.finditer(text) if m.start() < len(chunk))
        out.append([Hit(_squash(text[a:b]), _quote(text, a, b)) for a, b in found])
    return out


def with_slogans(c: ChunkLabel, hits: Sequence[Hit]) -> ChunkLabel:
    """The chunk's label once its slogans are counted. What the model said about a partisan chunk is kept."""
    if not hits:
        return c
    findings = c["findings"]
    if findings is not None and all(f["type"] != "slogan" for f in findings):
        new: list[StoredFinding] = [{"quote": q, "type": "slogan"}
                                    for q in list(dict.fromkeys(h.quote for h in hits))[:MAX_NEW_FINDINGS]]
        findings = [*findings[:MAX_FINDINGS - len(new)], *new]
    if c["label"] == "partisan":
        return {**c, "partisan_quote": c["partisan_quote"] or hits[0].quote, "findings": findings}
    return {"label": "partisan", "score": SLOGAN_SCORE, "rationale": rationale(hits[0]),
            "partisan_quote": hits[0].quote, "findings": findings}


def rationale(hit: Hit) -> str:
    return f'Uses a campaign slogan ("{hit.phrase}").'
