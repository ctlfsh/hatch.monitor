"""Label the v1 archive's page texts with the live model and prompts, so old and new results compare.

Reads v1 records (JSONL with text, status), writes one line per distinct text. Rerun to resume. Waits
while the live pipeline has pages to classify.

  docker compose run -d --name relabel -v <archive>:/archive --entrypoint python sentiment-worker \\
      relabel_archive.py /archive/master_scrapes_gemma4_31b.jsonl /archive/relabelled.jsonl
"""
import argparse
import hashlib
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import requests

from llm import LLMClient, LLMContentError, LLMSystemError, checked_quote, chunk_text
from worker import is_outage, parse_thinking, reported_prompt_version, with_findings

MIN_WORDS = 50
WORKERS = int(os.environ.get("RELABEL_WORKERS", 1))
RETRY_SECONDS = 60
log = logging.getLogger("relabel")


def live_backlog() -> int:
    try:
        resp = requests.get(f"{os.environ['COORDINATOR_URL']}/public/status", timeout=10)
        resp.raise_for_status()
        return int(resp.json()["sentiment_runs"]["unclassified"])
    except Exception as e:
        log.warning("status unavailable (%s): carrying on", type(e).__name__)
        return 0


def wait_for_live() -> None:
    while (n := live_backlog()) > 0:
        log.info("live pipeline has %d pages waiting: pausing", n)
        time.sleep(120)


def label(text_hash: str, text: str, llm: LLMClient, chunk_chars: int) -> dict[str, object]:
    check = llm.check(text)
    out: dict[str, object] = {"text_hash": text_hash, "kind": check.kind, "kind_reason": check.reason}
    if check.kind != "content":
        return out
    chunks = chunk_text(text, chunk_chars=chunk_chars)
    results = [with_findings(c, r, llm) for c, r in ((c, llm.classify(c)) for c in chunks)]
    results = [replace(r, partisan_quote=checked_quote(c, r)) for c, r in zip(chunks, results)]
    # Same choice as v_complete_classifications: partisan chunks first, then score, then page order.
    top = min(enumerate(results), key=lambda ir: (ir[1].label != "partisan", -ir[1].score, ir[0]))[1]
    findings = {(f.type, f.quote) for r in results for f in (r.findings or [])}
    return out | {"label": top.label, "score": max(r.score for r in results), "rationale": top.rationale,
                  "partisan_quote": top.partisan_quote, "chunk_count": len(chunks),
                  "findings": [{"type": t, "quote": q} for t, q in sorted(findings)]}


def read_done(path: Path) -> list[dict[str, object]]:
    """The lines written so far. A run killed mid-write can leave the last line cut off: drop it, so the
    file stays readable (pack_archive.py reads every line) and the text is labelled again."""
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    rows: list[dict[str, object]] = []
    for n, line in enumerate(lines):
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            if n != len(lines) - 1:
                raise
            log.warning("dropping a cut-off last line in %s", path)
            path.write_text("".join(lines[:-1]), encoding="utf-8")
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("records", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()

    thinking = parse_thinking(os.environ.get("LLM_THINKING", ""))
    base, findings, check = (os.environ[k] for k in ("PROMPT_VERSION", "FINDINGS_VERSION", "CONTENT_CHECK_VERSION"))
    model = os.environ["LLM_MODEL"]
    chunk_chars = int(os.environ.get("LLM_CHUNK_CHARS", 4000))
    llm = LLMClient(backend=os.environ["LLM_BACKEND"], model=model, api_key=os.environ.get("LLM_API_KEY", ""),
                    base_url=os.environ["LLM_BASE_URL"], timeout=int(os.environ.get("LLM_TIMEOUT", 120)),
                    max_retries=int(os.environ.get("LLM_MAX_RETRIES", 3)),
                    max_tokens=int(os.environ.get("LLM_MAX_TOKENS") or 0) or None, prompt_version=base, thinking=thinking, check_version=check, findings_version=findings)
    versions = {"model": model, "prompt_version": reported_prompt_version(base, thinking, findings),
                "check_version": check}

    texts: dict[str, str] = {}
    with args.records.open(encoding="utf-8") as f:
        for line in f:
            r = json.loads(line)
            text = r.get("text") or ""
            if r.get("status") == 200 and len(text.split()) >= MIN_WORDS:
                texts.setdefault(hashlib.sha256(text.encode()).hexdigest()[:16], text)
    done = {r["text_hash"] for r in read_done(args.out) if all(r[k] == v for k, v in versions.items())}
    todo = [(h, t) for h, t in texts.items() if h not in done]
    log.info("%d distinct texts, %d done, %d to do", len(texts), len(texts) - len(todo), len(todo))

    def one(item: tuple[str, str]) -> dict[str, object] | None:
        while True:
            try:
                return label(*item, llm, chunk_chars) | versions
            except (LLMContentError, LLMSystemError) as e:
                # As in the live worker: a refusal or timeout is the text's doing if the server still answers.
                if not is_outage(e, llm):
                    log.warning("%s skipped: %s", item[0], str(e)[:200])
                    return None
                log.warning("model unavailable, trying again in %ds: %s", RETRY_SECONDS, str(e)[:200])
                time.sleep(RETRY_SECONDS)

    batch = WORKERS * 10
    with args.out.open("a", encoding="utf-8") as out, ThreadPoolExecutor(WORKERS) as pool:
        for i in range(0, len(todo), batch):
            wait_for_live()
            for result in pool.map(one, todo[i:i + batch]):
                if result:
                    out.write(json.dumps(result, ensure_ascii=False) + "\n")
                    out.flush()
            log.info("%d of %d", min(i + batch, len(todo)), len(todo))


if __name__ == "__main__":
    main()
