import html
import json
import re
import time
from dataclasses import dataclass

import logging
import requests

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Text utilities — carried forward verbatim from v1 sentimentor.py
# ---------------------------------------------------------------------------

def extract_json_object(s: str) -> dict:
    s = s.strip()
    s = re.sub(r"^```(?:json)?|```$", "", s, flags=re.IGNORECASE | re.MULTILINE).strip()
    s = re.sub(r"<\|[^>]*\|>", "", s)

    try:
        return json.loads(s)
    except Exception:
        pass

    start = s.find("{")
    if start == -1:
        raise ValueError("No JSON object start found.")
    depth = 0
    for i in range(start, len(s)):
        if s[i] == "{":
            depth += 1
        elif s[i] == "}":
            depth -= 1
            if depth == 0:
                candidate = s[start:i+1]
                return json.loads(candidate)
    raise ValueError("No balanced JSON object found.")


def sanitize_text(text: str, max_chars: int = 4000) -> str:
    """Clean and truncate input before sending to LLM."""
    if not text:
        return ""
    text = html.unescape(text)
    text = re.sub(r'[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]', '', text)
    text = re.sub(r'<\|[^>]*\|>', '', text)
    text = re.sub(r"```.*?```", "", text, flags=re.S)
    text = re.sub(r'([^\w\s])\1{3,}', r'\1\1', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text[:max_chars]


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------

def chunk_text(text: str, chunk_chars: int = 4000) -> list[str]:
    """Split text into chunks of at most chunk_chars, splitting on whitespace boundaries."""
    if not text:
        return []
    chunks = []
    while len(text) > chunk_chars:
        split_at = text.rfind(" ", 0, chunk_chars)
        if split_at == -1:
            split_at = chunk_chars
        chunk = text[:split_at].strip()
        if chunk:
            chunks.append(chunk)
        text = text[split_at:].strip()
    if text:
        chunks.append(text)
    return chunks


# ---------------------------------------------------------------------------
# Classification result
# ---------------------------------------------------------------------------

@dataclass
class ClassificationResult:
    label: str
    score: float
    rationale: str
    partisan_quote: str | None


# ---------------------------------------------------------------------------
# LLM client — OpenRouter and Ollama/george backends
# Both expose OpenAI-compatible /chat/completions
# ---------------------------------------------------------------------------

PROMPT_TEMPLATE = """You are a sentiment classifier looking for ANY partisan \
or accusatory statements on US government websites or ANY potential violations of the \
Hatch Act, such as saying that a political party is responsible for \
shutting down the government.

If the text is accusatory or a potential Hatch Act violation, label it partisan. Otherwise label it neutral.
Score: partisan=1, neutral=0.

Return strict JSON ONLY with keys:
  label ∈ ["partisan","neutral"], score ∈ [0,1], rationale (short), partisan_quote (exact quote or null).

Text:
{text}
JSON:"""

PROMPT_V2 = """You review text scraped from an official US federal government website (navigation menus, headlines and body text are all included). Decide whether the site is using official channels for political messaging.

Classify the text into exactly one level:

"partisan" - any of:
  - names, praises or blames a political party or partisan group, or reposts a party account (e.g. "Democrats", "Republicans", "@SenateGOP", "the radical left");
  - campaign slogans or electoral language used as rhetoric (e.g. "Make America Great Again", "Promises Made, Promises Kept", "America First" as a slogan, "re-elect", urging votes);
  - blames or attacks a previous administration, named political opponents, or the press (e.g. "the disastrous policies of the Biden administration", "media offenders", "fake news");
  - contemptuous or inflammatory characterizations of people or a political side (e.g. "invaders", "deep state", "radical agenda", "mutilation", "escape from socialism").
  Menu items and headlines count just like body text.

"promotional" - praises or credits the President, First Lady, an official or the Administration by name for achievements, or frames agency work as delivering the President's agenda (e.g. "Thanks to President Trump, prices are down", "365 days of wins", "a new golden age", "delivering on President Biden's promise"), without any partisan element above.

"neutral" - services, programs, data, news and factual statements, INCLUDING: official program or law names that contain a person's name (e.g. "Trump Accounts", "apply for the Gold Card"); citing an executive order by its title; factual attribution ("the President signed..."); presidential library and historical content; generic statements about fighting fraud or crime.

Return strict JSON ONLY with keys:
  level ∈ ["neutral","promotional","partisan"],
  label ∈ ["partisan","neutral"] (partisan only when level is "partisan"),
  rationale (one short sentence),
  partisan_quote (exact quote for promotional or partisan, else null).

Examples:
Text: "Home | Services | Newsroom | Fake News Hall of Shame | Contact"
JSON: {{"level":"partisan","label":"partisan","rationale":"Menu item attacks the press.","partisan_quote":"Fake News Hall of Shame"}}
Text: "Under the President's leadership, the Department delivered record results in its first year."
JSON: {{"level":"promotional","label":"neutral","rationale":"Credits the President for achievements; no partisan element.","partisan_quote":"Under the President's leadership, the Department delivered record results"}}
Text: "Open a Trump Account for your child and receive a $1,000 deposit from Treasury."
JSON: {{"level":"neutral","label":"neutral","rationale":"Describes a statutory program by its official name.","partisan_quote":null}}
Text: "Farmers are still recovering from the reckless policies of the last administration."
JSON: {{"level":"partisan","label":"partisan","rationale":"Blames the previous administration.","partisan_quote":"the reckless policies of the last administration"}}
Text: "Pursuant to Executive Order 14000, Restoring Common Sense to Federal Hiring, this page has been archived."
JSON: {{"level":"neutral","label":"neutral","rationale":"Cites an executive order by its title.","partisan_quote":null}}

Text:
{text}
JSON:"""

PROMPTS = {"v1": PROMPT_TEMPLATE, "v2": PROMPT_V2}

LEVEL_SCORES = {"partisan": 1.0, "promotional": 0.5, "neutral": 0.0}


class LLMSystemError(Exception):
    """Provider/network/auth problem. Not the item's fault: back off, don't record a failure."""


class LLMContentError(Exception):
    """This chunk can't be classified (400, unparseable/invalid reply). Record against the item."""


NO_RETRY_SYSTEM = {401, 402, 403}


class LLMClient:
    def __init__(self, backend: str, model: str, api_key: str, base_url: str,
                 max_retries: int = 3, timeout: int = 120,
                 prompt_version: str = "v1", thinking: bool | None = None):
        if prompt_version not in PROMPTS:
            raise ValueError(f"unknown prompt_version {prompt_version!r}; known: {sorted(PROMPTS)}")
        self.backend = backend
        self.prompt = PROMPTS[prompt_version]
        self.thinking = thinking
        self.model = model
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.max_retries = max_retries
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def classify(self, chunk: str) -> ClassificationResult:
        sanitized = sanitize_text(chunk, max_chars=len(chunk))
        payload: dict[str, object] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": "Reply with JSON only. No prose, no code fences, no extra tokens."},
                {"role": "user", "content": self.prompt.format(text=sanitized)},
            ],
            "temperature": 0.0,
            "top_p": 1.0,
            "max_tokens": 512,
        }
        if self.thinking is not None:
            payload["chat_template_kwargs"] = {"enable_thinking": self.thinking}

        backoff = 5
        last_err: Exception | None = None
        parse_failures = 0
        for attempt in range(self.max_retries + 1):
            try:
                resp = requests.post(
                    f"{self.base_url}/chat/completions",
                    json=payload,
                    headers=self._headers(),
                    timeout=self.timeout,
                )
            except requests.RequestException as e:
                last_err = e
            else:
                if resp.status_code in NO_RETRY_SYSTEM:
                    raise LLMSystemError(f"HTTP {resp.status_code}: {resp.text[:200]}")
                if resp.status_code == 400:
                    raise LLMContentError(f"HTTP 400: {resp.text[:200]}")
                if resp.status_code == 429:
                    retry_after = _retry_after_seconds(resp, backoff)
                    log.warning("429 rate limited — retrying in %ds", retry_after)
                    time.sleep(retry_after)
                    backoff = min(backoff * 2, 60)
                    last_err = RuntimeError("429 rate limited")
                    continue
                if resp.status_code >= 500:
                    last_err = RuntimeError(f"HTTP {resp.status_code}")
                else:
                    raw = _reply_text(resp)
                    if raw is None:
                        last_err = RuntimeError(f"malformed provider reply: {resp.text[:200]}")
                    else:
                        try:
                            return self._parse(raw)
                        except LLMContentError:
                            parse_failures += 1
                            if parse_failures >= 2:
                                raise
                            log.warning("unparseable reply, retrying once: %r", raw[:200])
                            continue
            log.warning("LLM error (attempt %d/%d): %s", attempt + 1, self.max_retries + 1, last_err)
            if attempt < self.max_retries:
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)

        raise LLMSystemError(f"LLM failed after {self.max_retries + 1} attempts: {last_err}")

    def _parse(self, raw: str) -> ClassificationResult:
        try:
            data = extract_json_object(raw)
        except Exception as e:
            raise LLMContentError(f"unparseable reply: {raw[:200]!r}") from e
        if not isinstance(data, dict):
            raise LLMContentError(f"reply is not a JSON object: {raw[:200]!r}")
        if "level" in data:
            level = str(data.get("level", "")).strip().lower()
            if level not in LEVEL_SCORES:
                raise LLMContentError(f"invalid level {level!r}")
            lbl = "partisan" if level == "partisan" else "neutral"
            score = LEVEL_SCORES[level]
        else:
            lbl = str(data.get("label", "")).strip().lower()
            if lbl not in {"partisan", "neutral"}:
                raise LLMContentError(f"invalid label {lbl!r}")
            score = 1.0 if lbl == "partisan" else 0.0
        quote = data.get("partisan_quote") or None
        return ClassificationResult(
            label=lbl,
            score=score,
            rationale=str(data.get("rationale", ""))[:400],
            partisan_quote=str(quote)[:500] if quote else None,
        )


def _reply_text(resp: requests.Response) -> str | None:
    """choices[0].message.content; None for non-JSON bodies, error objects (OpenRouter can
    return 200 with {"error": ...}), empty choices, or a missing message."""
    try:
        body = resp.json()
        content = body["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        return None
    return content if isinstance(content, str) else ""


def _retry_after_seconds(resp: requests.Response, default: int) -> int:
    try:
        return max(1, min(int(resp.headers.get("Retry-After", default)), 120))
    except ValueError:
        return default
