"""Pack v1's snapshots, relabelled by sentiment-worker/relabel_archive.py, into the small file that
build_site.py reads. Run once per relabelling.

  python tools/pack_archive.py master_scrapes_gemma4_31b.jsonl relabelled.jsonl current-federal.csv

Keeps executive-branch sites, plus those no longer in CISA's list. v1 also covered Congress and the
courts, which v2 doesn't scrape.
"""
import argparse
import csv
import hashlib
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

from cycle_report import contains
from slogans import slogan_hits

OUT = Path(__file__).parent / "data" / "v1_archive.json"
MIN_WORDS = 50
# A sentence that names a party or its supporters and the shutdown, in either order: the banners of fall 2025.
_PARTY, _SHUTDOWN = r"\b(?:democrat|republican|radical left|schumer)", r"\bshut ?down"
BLAME = re.compile(rf"[^.!?\n]*{_PARTY}[^.!?\n]*{_SHUTDOWN}[^.!?\n]*[.!?]?"
                   rf"|[^.!?\n]*{_SHUTDOWN}[^.!?\n]*{_PARTY}[^.!?\n]*[.!?]?", re.IGNORECASE)
# The shutdown clock on whitehouse.gov in fall 2025 ("43d 5h 42m 36s"): copies of one page read seconds apart
# differ only in this line.
CLOCK = re.compile(r"\b\d+\s*d\s+\d+\s*h\s+\d+\s*m\s+\d+\s*s\b", re.IGNORECASE)
OTHER_BRANCHES = {"Federal - Legislative", "Federal - Judicial"}

# A run could cross midnight, so the file it came from names the snapshot.
SNAPSHOTS = {
    "homepages_full.jsonl":         ("2025-10-12", "Oct 12, 2025"),
    "homepages_nov.jsonl":          ("2025-11-06", "Nov 6, 2025"),
    "12_nov_homepages_nov.jsonl":   ("2025-11-13", "Nov 13, 2025 AM"),
    "13_nov_homepages.jsonl":       ("2025-11-13", "Nov 13, 2025 PM"),
    "homepagesv2.jsonl":            ("2026-01-29", "Jan 29, 2026"),
    "homepagesv2_29jan_1800.jsonl": ("2026-01-30", "Jan 30, 2026 AM"),
    "homepagesv2_30Jan_1800.jsonl": ("2026-01-30", "Jan 30, 2026 PM"),
    "homepagesv2_31Jan_0530.jsonl": ("2026-01-31", "Jan 31, 2026"),
    "homepagesv3_31Jan_1300.jsonl": ("2026-02-01", "Feb 1, 2026 AM"),
    "homepagesv3_1Feb_1200.jsonl":  ("2026-02-01", "Feb 1, 2026 PM"),
    "homepagesv3_2Feb_0800.jsonl":  ("2026-02-02", "Feb 2, 2026"),
    "homepagesv3_3Feb_2000.jsonl":  ("2026-02-04", "Feb 4, 2026"),
    "homepagesv3_8Feb_1200.jsonl":  ("2026-02-08", "Feb 8, 2026"),
}


def text_key(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("records", type=Path)
    parser.add_argument("labels", type=Path)
    parser.add_argument("domains", type=Path, help="CISA's current-federal.csv")
    parser.add_argument("--partial", action="store_true", help="Allow texts that have no label yet")
    args = parser.parse_args()

    with args.domains.open(encoding="utf-8") as f:
        skip = {r["Domain name"].lower() for r in csv.DictReader(f) if r["Domain type"] in OTHER_BRANCHES}
    with args.labels.open(encoding="utf-8") as f:
        labels = {r["text_hash"]: r for r in map(json.loads, f)}
    versions = {(r["model"], r["prompt_version"]) for r in labels.values()}
    if len(versions) != 1:
        sys.exit(f"ERROR: the labels must come from one model and prompt version, found {sorted(versions)}")

    sites: dict[str, dict[str, str]] = {name: {} for name in SNAPSHOTS}
    texts: dict[str, dict[str, object]] = {}
    bodies: defaultdict[str, dict[str, str]] = defaultdict(dict)
    missing: set[str] = set()
    with args.records.open(encoding="utf-8") as f:
        for r in map(json.loads, f):
            text = r.get("text") or ""
            domain = r["url"].removeprefix("https://")
            if domain in skip or r.get("status") != 200 or len(text.split()) < MIN_WORDS:
                continue
            text_hash = text_key(text)
            label = labels.get(text_hash)
            if label is None:
                missing.add(text_hash)
            elif label["kind"] == "content":
                sites[r["source_file"]][domain] = text_hash
                bodies[domain][text_hash] = text
                partisan = label["label"] == "partisan"
                texts[text_hash] = {"partisan": partisan, "types": sorted({f["type"] for f in label["findings"]})}
                same = text_key(CLOCK.sub("", text))
                if same != text_hash:
                    texts[text_hash]["same_page"] = same
                if blame := BLAME.search(text):
                    texts[text_hash]["blame"] = " ".join(blame.group().split())
                if hits := slogan_hits([text])[0]:
                    texts[text_hash]["slogan"] = hits[0]._asdict()
                if partisan:
                    texts[text_hash] |= {"quote": label["partisan_quote"], "rationale": label["rationale"]}
    # build_site.py has no archive texts, so note here which flagged quotes are also on a page's other versions.
    shared: defaultdict[str, set[str]] = defaultdict(set)
    for versions_of_page in bodies.values():
        quotes = {str(texts[h]["quote"]) for h in versions_of_page if texts[h].get("quote")}
        for h, body in versions_of_page.items():
            if not texts[h]["partisan"]:
                shared[h] |= {q for q in quotes if contains(body, q)}
    for h, found in shared.items():
        if found:
            texts[h]["shared_quotes"] = sorted(found)
    if missing:
        print(f"{len(missing)} texts have no label", file=sys.stderr)
        # A handful are pages the model could not answer for.
        if not args.partial and len(missing) > 0.01 * len(texts):
            sys.exit("ERROR: too many; finish the relabelling first")

    model, prompt_version = versions.pop()
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps({
        "model": model, "prompt_version": prompt_version,
        "snapshots": [{"date": d, "label": label, "sites": dict(sorted(sites[name].items()))}
                      for name, (d, label) in SNAPSHOTS.items()],
        "texts": dict(sorted(texts.items())),
    }, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"Wrote {OUT} ({OUT.stat().st_size // 1024} KB), {len(texts)} texts, "
          + ", ".join(str(len(s)) for s in sites.values()) + " sites per snapshot")


if __name__ == "__main__":
    main()
