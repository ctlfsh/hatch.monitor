import html
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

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
    s = re.sub(r"<think>.*?</think>", "", s, flags=re.S).strip()

    try:
        return json.loads(s)
    except Exception:
        pass

    # The answer comes last: an earlier object is a draft in leftover reasoning or prose.
    decoder = json.JSONDecoder()
    last: dict | None = None
    i = s.find("{")
    if i == -1:
        raise ValueError("No JSON object start found.")
    while i != -1:
        try:
            obj, end = decoder.raw_decode(s, i)
        except ValueError:
            i = s.find("{", i + 1)
            continue
        if isinstance(obj, dict):
            last = obj
        i = s.find("{", end)
    if last is None:
        raise ValueError("No balanced JSON object found.")
    return last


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

FINDING_TYPES = frozenset({"party", "slogan", "attack_previous_admin", "attack_opponents_or_press",
                           "inflammatory", "praise", "presidential_branding"})
PROMOTIONAL_FINDING_TYPES = frozenset({"praise", "presidential_branding"})
MAX_FINDINGS = 10


@dataclass
class Finding:
    quote: str
    type: str


@dataclass
class ClassificationResult:
    label: str
    score: float
    rationale: str
    partisan_quote: str | None
    findings: list[Finding] | None = None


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

# v3: v2, plus a program or site the Administration branded with the sitting President's name is
# promotional; names set by law (Trump Accounts) stay neutral.
PROMPT_V3 = """You review text scraped from an official US federal government website (navigation menus, headlines and body text are all included). Decide whether the site is using official channels for political messaging.

Classify the text into exactly one level:

"partisan" - any of:
  - names, praises or blames a political party or partisan group, or reposts a party account (e.g. "Democrats", "Republicans", "@SenateGOP", "the radical left");
  - campaign slogans or electoral language used as rhetoric (e.g. "Make America Great Again", "Promises Made, Promises Kept", "America First" as a slogan, "re-elect", urging votes);
  - blames or attacks a previous administration, named political opponents, or the press (e.g. "the disastrous policies of the Biden administration", "media offenders", "fake news");
  - contemptuous or inflammatory characterizations of people or a political side (e.g. "invaders", "deep state", "radical agenda", "mutilation", "escape from socialism").
  Menu items and headlines count just like body text.

"promotional" - praises or credits the President, First Lady, an official or the Administration by name for achievements, or frames agency work as delivering the President's agenda (e.g. "Thanks to President Trump, prices are down", "365 days of wins", "a new golden age", "delivering on President Biden's promise"), without any partisan element above. Also promotional: a program, product or website the Administration branded with the sitting President's name (e.g. "TrumpRx", "Trump Gold Card", "Trump IRA", "Trump TV"), even when it is only named or linked.

"neutral" - services, programs, data, news and factual statements, INCLUDING: program names set by law, even when they contain the President's name ("Trump Accounts", created by statute); program names that contain anyone else's name; citing an executive order by its title; factual attribution ("the President signed..."); presidential library and historical content; generic statements about fighting fraud or crime.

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

# v4: v3 with the rules settled on the hand-graded passage sets in Dec 2026: calm blame of a party or a
# past administration counts, as do slogan variants and election-mandate claims; harsh words for criminals,
# criticism that names no party or politician, and a past administration's own praise on its archived site do not.
PROMPT_V4 = """You review text scraped from an official US federal government website (navigation menus, headlines and body text are all included). Decide whether the site is using official channels for political messaging.

Classify the text into exactly one level:

"partisan" - any of, whichever party is involved:
  - names, praises or blames a political party or partisan group, or reposts a party account (e.g. "Democrats", "Republicans", "@SenateGOP", "the radical left"). Calm blame counts, and so does naming something after the party it blames ("the Democrat shutdown", "the Republican shutdown");
  - campaign slogans, including variants that keep a slogan's form such as any "Make ... Again" phrase, or electoral language used as rhetoric (e.g. "Make America Great Again", "Make Hospital Food Healthy Again", "Promises Made, Promises Kept", "America First" as a slogan, "re-elect", urging votes, claiming an election mandate);
  - blames, mocks or attacks a former President, a previous administration, named political opponents, or the press (e.g. "the disastrous policies of the Biden administration", "media offenders", "fake news"). Calm blame counts: saying they caused, allowed or hid a problem, or that the current administration fixed what they did wrong. A plain record of what they did, with no fault given, is neutral;
  - contemptuous or inflammatory characterizations of people or a political side, or one side's attack words (e.g. "illegals", "invaders", "deep state", "radical agenda", "woke", "gender ideology", "mutilation", "escape from socialism"). The legal terms "illegal alien" and "illegal immigrant" on their own are not attack words.
  Menu items and headlines count just like body text. Praise of an administration's own record, including a past administration's on its archived site, is never partisan by itself.

"promotional" - praises or credits the President, First Lady, an official or the Administration by name for achievements, or frames agency work as delivering the President's agenda (e.g. "Thanks to President Trump, prices are down", "365 days of wins", "a new golden age", "delivering on President Biden's promise"), without any partisan element above. Also promotional: a program, product or website the Administration branded with the sitting President's name (e.g. "TrumpRx", "Trump Gold Card", "Trump IRA", "Trump TV"), even when it is only named or linked.

"neutral" - services, programs, data, news and factual statements, INCLUDING: program names set by law, even when they contain the President's name ("Trump Accounts", created by statute); program names that contain anyone else's name; citing an executive order by its title; factual attribution ("the President signed..."); presidential library and historical content; generic statements about fighting fraud or crime. Also neutral: harsh words for criminals or people arrested ("the worst of the worst", "dirtbags") that tie them to no party or side; criticism of agencies, officials, scientists, programs, companies or foreign governments that names no party, former President, past administration or politician; a party or politician only named, quoted as a speaker or described, with nothing for or against them.

The same words about the other party must get the same answer.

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
Text: "ICE arrests the worst of the worst: 40 violent offenders removed from our communities this week."
JSON: {{"level":"neutral","label":"neutral","rationale":"Harsh words for criminals, tied to no party.","partisan_quote":null}}
Text: "Pursuant to Executive Order 14000, Restoring Common Sense to Federal Hiring, this page has been archived."
JSON: {{"level":"neutral","label":"neutral","rationale":"Cites an executive order by its title.","partisan_quote":null}}

Text:
{text}
JSON:"""

PROMPTS = {"v1": PROMPT_TEMPLATE, "v2": PROMPT_V2, "v3": PROMPT_V3, "v4": PROMPT_V4}

LEVEL_SCORES = {"partisan": 1.0, "promotional": 0.5, "neutral": 0.0}

CONTENT_PROMPT = """You check text scraped from the home page of a US government website. Decide whether the scrape captured the site's real content, or something else stood in for it.

kind:
  "content"     - the site's real page: information, services, news, navigation with real text. Short pages, pages with a maintenance or outage BANNER, and portal home pages that describe the service all count as content.
  "blocked"     - a bot check, CAPTCHA wall, "access denied", "request blocked" or IP-restriction page.
  "error"       - an error page instead of the site: not found, "an error occurred", "this site can't be reached", server overloaded.
  "maintenance" - the whole page is a maintenance or "temporarily unavailable" notice.
  "login"       - the whole page is a sign-in or access form with no public information.
  "archived"    - a web-archive capture of a retired site ("Archived Page", "Current Capture").
  "placeholder" - a coming-soon, under-construction, shut-down or parked page with no real content.
  "empty"       - almost no text at all: only a title or a few navigation words, the page did not render.

Long pages are shown as their beginning and end, separated by "[...]". Leftover CSS or code next to real text still counts as content.

If you are unsure, answer "content". Losing a real page is worse than keeping a bad one.

Return strict JSON ONLY with keys: kind (one of the values above), reason (one short sentence).

Text:
{text}
JSON:"""

# c2: the c1 prompt, but a rejected page that mentions a shutdown or funding lapse is kept as content,
# so a site replaced by a shutdown notice is still classified. A rule, because prompt wording for it
# lost real pages in evaluation.
CHECK_PROMPTS = {"c1": CONTENT_PROMPT, "c2": CONTENT_PROMPT}
SHUTDOWN_RULE_VERSIONS = frozenset({"c2"})
SHUTDOWN_NOTICE = re.compile(
    r"lapse (in|of) (federal |government )?(appropriations|funding)|funding lapse"
    r"|\b(government|schumer|democrat\w*|republican\w*) shutdown|shut(ting)? ?down the (federal )?government",
    re.IGNORECASE)

CONTENT_KINDS = frozenset({"content", "blocked", "error", "maintenance", "login", "archived", "placeholder", "empty"})

CHECK_SAMPLE_CHARS = 4000

EXTRACT_PROMPT = """The text below, from an official US federal government website, has already been judged {level}. List every distinct phrase in it that makes it {level}.

Types:
  "praise"                    - credits or praises the President, First Lady, an official or the Administration for achievements (promotional).
  "party"                     - names, praises or blames a political party or partisan group, or reposts a party account.
  "slogan"                    - a campaign slogan or electoral language used as rhetoric.
  "attack_previous_admin"     - blames or attacks a previous administration.
  "attack_opponents_or_press" - attacks named political opponents, critics or the press.
  "inflammatory"              - contemptuous or inflammatory language about people or a political side.
{allowed}

Copy each quote EXACTLY from the text, a short phrase or sentence, never paraphrased. At most 10. Skip ordinary program names, executive-order titles and factual statements.

Return strict JSON ONLY: {{"findings": [{{"quote": "...", "type": "..."}}]}}

Text:
{text}
JSON:"""


# x4: skips names, taglines and uncredited claims; keeps attacking menu items; given the classifier's
# flagged phrase. Evaluated Dec 2026 against x1 on 228 flagged chunks.
EXTRACT_PROMPT_X4 = """The text below, from an official US federal government website, has already been judged {level}. List the phrases in it that make it {level}.{flagged}

Types:
  "praise"                    - credits or praises a person (the President, First Lady, a Secretary or other official) or the Administration for achievements or qualities. The quote itself must name or clearly point to who is credited.
  "party"                     - names, praises or blames a political party or partisan group, or reposts a party account.
  "slogan"                    - a campaign slogan or electoral catchphrase: "Make America Great Again" and its "Make America ... Again" variants, "America First", "Promises Made, Promises Kept", "Yes we can". It counts even inside a program or page name.
  "attack_previous_admin"     - blames or attacks a previous administration.
  "attack_opponents_or_press" - attacks named political opponents, critics or the press.
  "inflammatory"              - contemptuous or inflammatory language about people or a political side.
When a phrase fits several types, use the most specific: attack_previous_admin when it blames or attacks a past administration (e.g. Biden, Obama, "the previous administration"); attack_opponents_or_press when it targets named opponents, critics or the press; inflammatory only for the rest.
{allowed}

Check menus and headings too: a menu item or heading that attacks or mocks people, the press or a political side (e.g. "Fake News Hall of Shame", "Radical Left Disasters") IS a finding.

These are NOT findings; skip them:
- names and titles of programs, initiatives, laws, executive orders, strategies, events, offices, pages, menu items and section headings (e.g. "Better Roads Initiative", "Tax Relief Week", "Year of Results", "Project Bright Future"), unless the name itself attacks someone or contains a campaign slogan;
- an agency's mottos, taglines and mission statements that credit no one (e.g. "Leading the Nation in Clean Water", "Total Transparency");
- claims of results that credit no person or Administration (e.g. "$40 million saved for taxpayers");
- factual statements and neutral attributions (e.g. "as directed by the President").

Copy each quote EXACTLY from the text, a short phrase or sentence, never paraphrased. At most 10. If nothing qualifies, return an empty list.

Return strict JSON ONLY: {{"findings": [{{"quote": "...", "type": "..."}}]}}

Text:
{text}
JSON:"""

FLAGGED_LINE = ' It was flagged mainly for: "{quote}" (include it if it is in the text).'

# x5: x4 plus the presidential_branding type, for use with prompt v3.
EXTRACT_PROMPT_X5 = """The text below, from an official US federal government website, has already been judged {level}. List the phrases in it that make it {level}.{flagged}

Types:
  "praise"                    - credits or praises a person (the President, First Lady, a Secretary or other official) or the Administration for achievements or qualities. The quote itself must name or clearly point to who is credited.
  "party"                     - names, praises or blames a political party or partisan group, or reposts a party account.
  "slogan"                    - a campaign slogan or electoral catchphrase: "Make America Great Again" and its "Make America ... Again" variants, "America First", "Promises Made, Promises Kept", "Yes we can". It counts even inside a program or page name.
  "attack_previous_admin"     - blames or attacks a previous administration.
  "attack_opponents_or_press" - attacks named political opponents, critics or the press.
  "inflammatory"              - contemptuous or inflammatory language about people or a political side.
  "presidential_branding"     - a program, product or website the Administration branded with the sitting President's name (e.g. "TrumpRx", "Trump Gold Card"); not program names set by law such as "Trump Accounts".
When a phrase fits several types, use the most specific: attack_previous_admin when it blames or attacks a past administration (e.g. Biden, Obama, "the previous administration"); attack_opponents_or_press when it targets named opponents, critics or the press; inflammatory only for the rest.
{allowed}

Check menus and headings too: a menu item or heading that attacks or mocks people, the press or a political side (e.g. "Fake News Hall of Shame", "Radical Left Disasters") IS a finding.

These are NOT findings; skip them:
- names and titles of programs, initiatives, laws, executive orders, strategies, events, offices, pages, menu items and section headings (e.g. "Better Roads Initiative", "Tax Relief Week", "Year of Results", "Project Bright Future"), unless the name itself attacks someone, contains a campaign slogan or is presidential_branding;
- an agency's mottos, taglines and mission statements that credit no one (e.g. "Leading the Nation in Clean Water", "Total Transparency");
- claims of results that credit no person or Administration (e.g. "$40 million saved for taxpayers");
- factual statements and neutral attributions (e.g. "as directed by the President").

Copy each quote EXACTLY from the text, a short phrase or sentence, never paraphrased. At most 10. If nothing qualifies, return an empty list.

Return strict JSON ONLY: {{"findings": [{{"quote": "...", "type": "..."}}]}}

Text:
{text}
JSON:"""

EXTRACT_PROMPTS = {"x1": EXTRACT_PROMPT, "x4": EXTRACT_PROMPT_X4, "x5": EXTRACT_PROMPT_X5}

EXTRACT_ALLOWED = {
    "promotional": 'Only the type "praise" applies to this text.',
    "partisan": 'Use any type; include praise phrases too if present.',
}
EXTRACT_ALLOWED_X5 = {
    "promotional": 'Only the types "praise" and "presidential_branding" apply to this text.',
    "partisan": "Use any type; include praise and presidential_branding phrases too if present.",
}
EXTRACT_ALLOWED_BY_VERSION = {"x1": EXTRACT_ALLOWED, "x4": EXTRACT_ALLOWED, "x5": EXTRACT_ALLOWED_X5}


@dataclass
class ContentCheckResult:
    kind: str
    reason: str


def check_sample(text: str) -> str:
    """The whole page if it fits, else its beginning and end: junk notices are short, and real
    pages can open with leftover CSS."""
    clean = sanitize_text(text, max_chars=len(text))
    if len(clean) <= CHECK_SAMPLE_CHARS:
        return clean
    half = CHECK_SAMPLE_CHARS // 2
    return clean[:half] + " [...] " + clean[-half:]


T = TypeVar("T")


class RateLimited(RuntimeError):
    """A 429: the provider is limiting us, whatever page was sent."""


class LLMSystemError(Exception):
    """Provider/network/auth problem. Not the item's fault: back off, don't record a failure."""

    def __init__(self, message: str, rate_limited: bool = False):
        super().__init__(message)
        self.rate_limited = rate_limited


class LLMContentError(Exception):
    """This chunk can't be classified (400, unparseable/invalid reply). Record against the item."""


class LLMRejectedError(LLMContentError):
    """HTTP 400: this text was refused, or the server refuses everything. Ask answers() which."""


NO_RETRY_SYSTEM = {401, 402, 403}
EXTRACT_MAX_TOKENS = 2048
MAX_TIMEOUTS = 2


class LLMClient:
    def __init__(self, backend: str, model: str, api_key: str, base_url: str,
                 max_retries: int = 3, timeout: int = 120,
                 prompt_version: str = "v1", thinking: bool | None = None,
                 max_tokens: int | None = None, check_version: str = "c1", findings_version: str = "x1"):
        if prompt_version not in PROMPTS:
            raise ValueError(f"unknown prompt_version {prompt_version!r}; known: {sorted(PROMPTS)}")
        if check_version not in CHECK_PROMPTS:
            raise ValueError(f"unknown check_version {check_version!r}; known: {sorted(CHECK_PROMPTS)}")
        if findings_version not in EXTRACT_PROMPTS:
            raise ValueError(f"unknown findings_version {findings_version!r}; known: {sorted(EXTRACT_PROMPTS)}")
        self.extract_prompt = EXTRACT_PROMPTS[findings_version]
        self.extract_allowed = EXTRACT_ALLOWED_BY_VERSION[findings_version]
        self.backend = backend
        self.prompt = PROMPTS[prompt_version]
        self.check_prompt = CHECK_PROMPTS[check_version]
        self.shutdown_rule = check_version in SHUTDOWN_RULE_VERSIONS
        self.thinking = thinking
        self.max_tokens = max_tokens or (4096 if thinking else 512)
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
        return self._request(self.prompt.format(text=sanitized), self.max_tokens, self._parse, self.thinking)

    def check(self, text: str) -> ContentCheckResult:
        """Always without thinking: that is the configuration the c1 check was evaluated in."""
        thinking = False if self.thinking is not None else None
        result = self._request(self.check_prompt.format(text=check_sample(text)), 256, _parse_check, thinking)
        if self.shutdown_rule and result.kind != "content" and SHUTDOWN_NOTICE.search(text):
            return ContentCheckResult("content", f"kept: shutdown notice (checked as {result.kind}: {result.reason})")
        return result

    def extract(self, chunk: str, level: str, flagged_quote: str | None = None) -> list[Finding]:
        """Typed phrases behind a chunk already classified promotional or partisan, given the phrase the
        classifier flagged (used by prompts from x3). Without thinking, as evaluated. Quotes not found in
        the chunk are dropped; promotional chunks keep only praise and presidential_branding."""
        sanitized = sanitize_text(chunk, max_chars=len(chunk))
        flagged = FLAGGED_LINE.format(quote=flagged_quote.strip()) if flagged_quote and flagged_quote.strip() else ""
        prompt = self.extract_prompt.format(level=level, allowed=self.extract_allowed[level], text=sanitized,
                                            flagged=flagged)
        thinking = False if self.thinking is not None else None
        found = self._request(prompt, EXTRACT_MAX_TOKENS, _parse_extract, thinking)
        source = _norm_quote(sanitized)
        return [f for f in found
                if _norm_quote(f.quote) in source and (level == "partisan" or f.type in PROMOTIONAL_FINDING_TYPES)]

    def _request(self, user_content: str, max_tokens: int, parse: Callable[[str], T],
                 thinking: bool | None) -> T:
        payload: dict[str, object] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": "Reply with JSON only. No prose, no code fences, no extra tokens."},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0.0,
            "top_p": 1.0,
            "max_tokens": max_tokens,
        }
        if thinking is not None:
            payload["chat_template_kwargs"] = {"enable_thinking": thinking}

        backoff = 5
        last_err: Exception | None = None
        parse_failures = timeouts = tries = 0
        for attempt in range(self.max_retries + 1):
            tries += 1
            try:
                resp = requests.post(
                    f"{self.base_url}/chat/completions",
                    json=payload,
                    headers=self._headers(),
                    timeout=self.timeout,
                )
            except requests.RequestException as e:
                last_err = e
                timeouts += isinstance(e, requests.Timeout)
                if timeouts >= MAX_TIMEOUTS:
                    break
            else:
                if resp.status_code in NO_RETRY_SYSTEM:
                    raise LLMSystemError(f"HTTP {resp.status_code}: {resp.text[:200]}")
                if resp.status_code == 400 and "no model loaded" in resp.text.lower():
                    raise LLMSystemError(f"HTTP 400: {resp.text[:200]}")
                if resp.status_code == 400:
                    raise LLMRejectedError(f"HTTP 400: {resp.text[:200]}")
                if resp.status_code == 429:
                    retry_after = _retry_after_seconds(resp, backoff)
                    log.warning("429 rate limited — retrying in %ds", retry_after)
                    time.sleep(retry_after)
                    backoff = min(backoff * 2, 60)
                    last_err = RateLimited("429 rate limited")
                    continue
                if resp.status_code >= 500:
                    last_err = RuntimeError(f"HTTP {resp.status_code}")
                else:
                    raw = _reply_text(resp)
                    if raw is None:
                        last_err = RuntimeError(f"malformed provider reply: {resp.text[:200]}")
                    else:
                        try:
                            return parse(raw)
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

        raise LLMSystemError(f"LLM failed after {tries} attempts: {last_err}",
                             rate_limited=isinstance(last_err, RateLimited))

    def answers(self) -> bool:
        """Whether the server answers a tiny request: tells one bad page from a server that is down."""
        try:
            resp = requests.post(
                f"{self.base_url}/chat/completions",
                json={"model": self.model, "messages": [{"role": "user", "content": "Reply with OK."}], "max_tokens": 16},
                headers=self._headers(), timeout=60)
        except requests.RequestException:
            return False
        return resp.status_code == 200 and _reply_text(resp) is not None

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


def _parse_findings(value: object) -> list[Finding]:
    """Keep well-formed findings with a known type; a bad entry is dropped, not fatal."""
    if not isinstance(value, list):
        return []
    out: list[Finding] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        quote = str(item.get("quote") or "").strip()[:500]
        kind = str(item.get("type") or "").strip().lower()
        if quote and kind in FINDING_TYPES and all(f.quote != quote for f in out):
            out.append(Finding(quote=quote, type=kind))
        if len(out) == MAX_FINDINGS:
            break
    return out


def _parse_extract(raw: str) -> list[Finding]:
    try:
        data = extract_json_object(raw)
    except Exception as e:
        raise LLMContentError(f"unparseable reply: {raw[:200]!r}") from e
    if not isinstance(data, dict):
        raise LLMContentError(f"reply is not a JSON object: {raw[:200]!r}")
    return _parse_findings(data.get("findings"))


def checked_quote(chunk: str, r: ClassificationResult) -> str | None:
    """The flagged quote if it is in the text, else the first flagged phrase that is: extract() checked those."""
    if r.partisan_quote and _norm_quote(r.partisan_quote) in _norm_quote(sanitize_text(chunk, max_chars=len(chunk))):
        return r.partisan_quote
    found = r.findings or []
    if r.label == "partisan":
        found = [f for f in found if f.type not in PROMOTIONAL_FINDING_TYPES]
    return found[0].quote if found else None


def _norm_quote(s: str) -> str:
    s = s.translate(str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"'}))
    return re.sub(r"\s+", " ", s).strip().lower()


def _parse_check(raw: str) -> ContentCheckResult:
    try:
        data = extract_json_object(raw)
    except Exception as e:
        raise LLMContentError(f"unparseable reply: {raw[:200]!r}") from e
    if not isinstance(data, dict):
        raise LLMContentError(f"reply is not a JSON object: {raw[:200]!r}")
    kind = str(data.get("kind", "")).strip().lower()
    if kind not in CONTENT_KINDS:
        raise LLMContentError(f"invalid kind {kind!r}")
    return ContentCheckResult(kind=kind, reason=str(data.get("reason", ""))[:400])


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
