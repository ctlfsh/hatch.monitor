"""Build web/site/data.json from the database, the packed v1 archive and stored DAP traffic. The
scheduler runs it after each cycle.

  docker compose exec scheduler python tools/build_site.py

Every number comes from one model and prompt version, the live one, so the trend never mixes methods.
"""
import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import TypedDict
from urllib.parse import urlsplit

import psycopg2
import psycopg2.extras

from cycle_report import connect, contains
from pages import main_domain, page_groups
from slogans import SUFFIX, Hit, rationale

ROOT = Path(__file__).resolve().parent.parent
ARCHIVE = Path(__file__).resolve().parent / "data" / "v1_archive.json"
OUT = ROOT / "web" / "site" / "data.json"
# Snapshots further apart than this say nothing about the days between them (v1 ended in Feb 2026).
MAX_GAP_DAYS = 90
MAX_UNLABELLED_SHARE = 0.05
# Landing paths that are still a site's homepage, so the host's visits belong to the page we read.
HOMEPAGE_PATH = re.compile(r"^/?((home|index|default|en|en-us|main)(\.\w+)?/?)*$", re.IGNORECASE)
CATEGORIES = ("agency", "archive")

# Snapshots that came just after something happened; the page says how many domains changed there.
NOTABLE_EVENTS = {"Nov 13, 2025 PM": "Shutdown ended Nov 12, 2025"}

LIVE_VERSION = "SELECT model, prompt_version FROM sentiment_runs ORDER BY created_at DESC, id DESC LIMIT 1"

# Each URL's last scrape of each day, from cycles that ran to the end.
DAILY = """
WITH daily AS (
    SELECT DISTINCT ON (o.url_id, d.scrape_date)
        d.scrape_date, o.url_id, o.scrape_result_id, o.final_url
    FROM scrape_observations o
    CROSS JOIN LATERAL (
        SELECT (COALESCE(o.cycle_started_at, o.observed_at) AT TIME ZONE 'UTC')::date AS scrape_date
    ) d
    WHERE NOT EXISTS (SELECT 1 FROM cycles c
                      WHERE c.cycle_started_at = o.cycle_started_at AND c.complete IS NOT TRUE)
    ORDER BY o.url_id, d.scrape_date, o.observed_at DESC
)
"""

ROWS = DAILY + """
SELECT d.scrape_date, u.domain, page_key(COALESCE(d.final_url, fl.final_url, u.url)) AS addr, sr.text_hash,
       c.is_partisan AS partisan, c.partisan_quote AS quote, c.rationale,
       COALESCE(dm.site_category, 'agency') AS category,
       ARRAY(SELECT DISTINCT f->>'type' FROM sentiment_runs sn, jsonb_array_elements(sn.findings) f
             WHERE sn.scrape_result_id = c.scrape_result_id AND sn.model = c.model
               AND sn.prompt_version = c.prompt_version
               AND NOT is_voting_reminder(f->>'quote')) AS types
FROM daily d
JOIN urls u                       ON u.id = d.url_id
LEFT JOIN v_first_landing fl      ON fl.url_id = d.url_id
LEFT JOIN domains dm              ON dm.domain = u.domain
JOIN scrape_results sr            ON sr.id = d.scrape_result_id
JOIN v_complete_classifications c ON c.scrape_result_id = d.scrape_result_id
                                 AND c.model = %(model)s AND c.prompt_version = %(prompt_version)s
WHERE NOT EXISTS (SELECT 1 FROM v_noncontent_scrapes n WHERE n.scrape_result_id = d.scrape_result_id)
ORDER BY d.scrape_date, u.domain
"""

# Days with many pages still waiting for a label, for example after the model server was down.
UNLABELLED = DAILY + """
SELECT d.scrape_date FROM daily d
JOIN v_labelable_scrapes l ON l.scrape_result_id = d.scrape_result_id
LEFT JOIN v_complete_classifications c ON c.scrape_result_id = d.scrape_result_id
                                      AND c.model = %(model)s AND c.prompt_version = %(prompt_version)s
GROUP BY d.scrape_date
HAVING count(*) FILTER (WHERE c.scrape_result_id IS NULL) > %(max_share)s * count(*)
"""

LANDINGS = """
SELECT DISTINCT ON (u.domain) u.domain, o.final_url
FROM scrape_observations o JOIN urls u ON u.id = o.url_id
WHERE o.final_url IS NOT NULL
ORDER BY u.domain, o.observed_at DESC
"""


@dataclass
class Site:
    domain: str
    addr: str
    text_hash: str
    partisan: bool
    quote: str
    rationale: str
    types: list[str]
    category: str = "agency"
    blame: str = ""
    same_page: str = ""  # groups copies whose text differs only in a running clock


@dataclass
class Page:
    """One page and every address that leads to it."""
    name: str
    sites: list[Site]

    @property
    def partisan(self) -> bool:
        return any(s.partisan for s in self.sites)

    @property
    def shown(self) -> Site:
        """The copy whose label and quote stand for the page."""
        return min(self.sites, key=lambda s: (not s.partisan, s.domain != self.name, s.domain))


@dataclass
class Snapshot:
    day: date
    label: str
    daily: bool
    sites: list[Site]
    pages: list[Page] = field(default_factory=list)


@dataclass
class Traffic:
    totals: dict[date, int]
    visits: dict[date, dict[str, int]]

    def on(self, day: date, host: str) -> int:
        return self.visits.get(day, {}).get(host, 0)


class SiteData(TypedDict):
    snapshots: list[dict[str, object]]
    periods: list[dict[str, object]]
    pages: list[dict[str, object]]
    changes: list[dict[str, object]]
    events: list[dict[str, object]]
    comparison: dict[str, object] | None
    sites_tracked: int
    largest_landing: dict[str, object]


def day_label(d: date) -> str:
    return f"{d:%b} {d.day}, {d.year}"


def group_sites(sites: list[Site], hosts: dict[str, str]) -> list[Page]:
    """Pages are grouped by what was recorded that day, but named by where their domains lead now:
    days before landing addresses were recorded would otherwise call treasury.gov treas.gov."""
    groups = [[sites[i] for i in g] for g in page_groups([(s.addr, s.same_page or s.text_hash) for s in sites])]
    return [Page(main_domain([(s.domain, hosts.get(s.domain, s.domain)) for s in g]), g) for g in groups]


def traffic_host(domain: str, final_url: str | None) -> str:
    """The host whose visits belong to the page at this domain. A redirect into an inner page of
    another site doesn't make that site's visitors readers of it, so the domain keeps its own."""
    if not final_url:
        return domain
    parts = urlsplit(final_url)
    host = (parts.hostname or domain).removeprefix("www.")
    return host if host == domain or HOMEPAGE_PATH.match(parts.path) else domain


def host_labels(snap: Snapshot, hosts: dict[str, str]) -> dict[str, bool]:
    """Each traffic host once, however many domains land on it: is its homepage partisan?"""
    out: dict[str, bool] = {}
    for page in snap.pages:
        for s in page.sites:
            host = hosts.get(s.domain, s.domain)
            out[host] = out.get(host, False) or page.partisan
    return out


def pct(part: int, whole: int, digits: int = 2) -> float:
    return round(100 * part / whole, digits) if whole else 0.0


def snapshot_row(snap: Snapshot, labels: dict[str, bool], traffic: Traffic) -> dict[str, object]:
    sites = sum(len(p.sites) for p in snap.pages)
    partisan_sites = sum(s.partisan for p in snap.pages for s in p.sites)
    partisan_pages = sum(p.partisan for p in snap.pages)
    types = Counter(t for p in snap.pages for t in {t for s in p.sites for t in s.types})
    row: dict[str, object] = {
        "date": snap.day.isoformat(), "label": snap.label, "daily": snap.daily,
        "pages": len(snap.pages), "partisan_pages": partisan_pages, "pages_pct": pct(partisan_pages, len(snap.pages)),
        "domains": sites, "partisan_domains": partisan_sites, "domains_pct": pct(partisan_sites, sites),
        "types": dict(types.most_common()),
    }
    if snap.day in traffic.totals:
        visits = {h: traffic.on(snap.day, h) for h in labels}
        total, partisan = sum(visits.values()), sum(v for h, v in visits.items() if labels[h])
        top = max((h for h in labels if labels[h]), key=lambda h: visits[h], default="")
        row["visits"] = {"partisan": partisan, "total": total, "reach_pct": pct(partisan, total, 1),
                         "hosts": sum(v > 0 for v in visits.values()),
                         "top": {"host": top, "visits": visits.get(top, 0)}}
    return row


def periods(snaps: list[Snapshot]) -> list[list[Snapshot]]:
    out: list[list[Snapshot]] = []
    for s in snaps:
        if out and (s.day - out[-1][-1].day).days <= MAX_GAP_DAYS:
            out[-1].append(s)
        else:
            out.append([s])
    return out


def partisan_days(seen: list[tuple[date, bool]]) -> set[date]:
    """Days a host counts as partisan: each day a snapshot found it so, and every day between two
    snapshots in a row that both did. Days it wasn't loaded don't break the run."""
    days = {day for day, partisan in seen if partisan}
    for (a, was), (b, now) in zip(seen, seen[1:]):
        if was and now:
            days.update(a + timedelta(days=i) for i in range((b - a).days))
    return days


def estimate_visits(snaps: list[Snapshot], labels: list[dict[str, bool]], traffic: Traffic) -> list[dict[str, object]]:
    """Per period, visits to partisan pages for each day with complete traffic data."""
    by_snap = {id(s): hosts for s, hosts in zip(snaps, labels)}
    out: list[dict[str, object]] = []
    for period in periods(snaps):
        seen: defaultdict[str, list[tuple[date, bool]]] = defaultdict(list)
        for s in period:
            for host, partisan in by_snap[id(s)].items():
                seen[host].append((s.day, partisan))
        daily: Counter[date] = Counter()
        for host, history in seen.items():
            for day in partisan_days(history):
                daily[day] += traffic.on(day, host)
        measured = {s.day for s in period}
        days = [d for d in sorted(traffic.totals) if period[0].day <= d <= period[-1].day]
        rows: list[dict[str, object]] = []
        running = 0
        for i, d in enumerate(days):
            running += daily[d]
            week = [traffic.totals[x] for x in days[max(0, i - 6):i + 1]]
            rows.append({"date": d.isoformat(), "visits": daily[d], "cumulative": running, "measured": d in measured,
                         "gov_total": traffic.totals[d], "gov_avg_7d": round(sum(week) / len(week))})
        if rows:
            out.append({"from": rows[0]["date"], "to": rows[-1]["date"], "total": running, "days": rows})
    return out


def pages_seen(snaps: list[Snapshot], hosts: dict[str, str], traffic: Traffic) -> list[dict[str, object]]:
    """One entry per page ever partisan, with each distinct quote and the snapshots (by position) it was seen in."""
    entries: dict[tuple[str, str], dict[str, object]] = {}
    quotes: defaultdict[tuple[str, str], dict[str, dict[str, object]]] = defaultdict(dict)
    seen_in: defaultdict[tuple[str, str, str], list[int]] = defaultdict(list)
    visits: dict[tuple[str, str], int] = {}
    for i, snap in enumerate(snaps):
        for category in CATEGORIES:
            pages = snap.pages if category == "agency" else \
                group_sites([s for s in snap.sites if s.category == category], hosts)
            for page in pages:
                if not page.partisan:
                    continue
                top, key = page.shown, (page.name, category)
                words = " ".join(top.quote.split())
                seen_in[*key, words.casefold()].append(i)
                quotes[key][words.casefold()] = {
                    "quote": words, "rationale": top.rationale,
                    "types": sorted({t for s in page.sites if s.partisan for t in s.types})}
                entries[key] = {"domain": page.name, "category": category,
                                "also": sorted(s.domain for s in page.sites if s.domain != page.name)}
                # Traffic arrives a few days late, so this is the latest day that has it.
                if n := sum(traffic.on(snap.day, h) for h in {hosts.get(s.domain, s.domain) for s in page.sites}):
                    visits[key] = n
    return [entry | ({"visits": visits[key]} if key in visits else {})
            | {"quotes": [q | {"seen": seen_in[*key, k]} for k, q in quotes[key].items()]}
            for key, entry in entries.items()]


def label_changes(snaps: list[Snapshot], text_of: Callable[[str], str]) -> list[dict[str, object]]:
    """When a page turned partisan or stopped. Left out, because the model wavered and the page did not change:
    flips that lasted one snapshot, and flips where the flagged quote is in both versions."""
    history: defaultdict[str, list[tuple[int, bool]]] = defaultdict(list)
    quotes: dict[tuple[str, int], str] = {}
    hashes: dict[tuple[str, int], set[str]] = {}
    for i, snap in enumerate(snaps):
        for page in snap.pages:
            history[page.name].append((i, page.partisan))
            hashes[page.name, i] = {s.text_hash for s in page.sites}
            if page.partisan:
                quotes[page.name, i] = page.shown.quote
    out: list[tuple[int, str, dict[str, object]]] = []
    for name, seen in history.items():
        steady = [(i, p) for n, (i, p) in enumerate(seen)
                  if not (0 < n < len(seen) - 1 and seen[n - 1][1] == seen[n + 1][1] != p)]
        for (a, was), (b, now) in zip(steady, steady[1:]):
            if was == now:
                continue
            quote, other = (quotes[name, b], a) if now else (quotes[name, a], b)
            if not any(contains(text_of(h), quote) for h in hashes[name, other]):
                out.append((b, name, {"domain": name, "partisan": now, "before": a, "after": b, "quote": quote}))
    return [change for _, _, change in sorted(out, key=lambda c: (-c[0], c[1]))]


def blame_banners(before: Snapshot, after: Snapshot) -> list[dict[str, object]]:
    """Each wording that blamed a party for the shutdown, with the domains showing it before and after.
    Agencies shared one sentence with their own name in it, so the name doesn't make a new wording."""
    def by_wording(snap: Snapshot) -> dict[str, list[str]]:
        out: defaultdict[str, list[str]] = defaultdict(list)
        for page in snap.pages:
            for s in page.sites:
                if s.blame:
                    out[re.sub(r"activities of [A-Z]+ ", "activities of [agency] ", s.blame)].append(s.domain)
        return out
    old, new = by_wording(before), by_wording(after)
    return [{"text": text, "before": sorted(old.get(text, [])), "after": sorted(new.get(text, []))}
            for text in sorted(old.keys() | new.keys(), key=lambda t: (-len(old.get(t, [])), -len(new.get(t, [])), t))]


def notable_events(snaps: list[Snapshot]) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for i, snap in enumerate(snaps):
        if i and snap.label in NOTABLE_EVENTS:
            before = {s.domain: s.partisan for p in snaps[i - 1].pages for s in p.sites}
            now = {s.domain: s.partisan for p in snap.pages for s in p.sites}
            both = before.keys() & now.keys()
            out.append({"label": NOTABLE_EVENTS[snap.label], "snapshot": i,
                        "stopped": sum(before[d] and not now[d] for d in both),
                        "started": sum(now[d] and not before[d] for d in both),
                        "banners": blame_banners(snaps[i - 1], snap)})
    return out


def same_addresses(snaps: list[Snapshot]) -> dict[str, object] | None:
    """The last archived snapshot against the latest daily one, over the addresses read in both. Daily scraping
    reaches sites that were new or blocked the older scraper, which moves the overall share by itself."""
    old = next((s for s in reversed(snaps) if not s.daily), None)
    if old is None or not snaps[-1].daily:
        return None
    before, after = ({s.domain: s.partisan for p in snap.pages for s in p.sites} for snap in (old, snaps[-1]))
    both, added = before.keys() & after.keys(), after.keys() - before.keys()
    return {"before": old.label, "after": snaps[-1].label, "addresses": len(both),
            "partisan_before": sum(before[d] for d in both), "partisan_after": sum(after[d] for d in both),
            "added": len(added), "added_partisan": sum(after[d] for d in added)}


def count_slogan(text: dict) -> None:
    """What slogans.with_slogans does to a live page, for an archived text packed with its slogan."""
    if "slogan" not in text:
        return
    hit = Hit(**text["slogan"])
    text["types"] = sorted({*text["types"], "slogan"})
    if not text["partisan"]:
        text |= {"partisan": True, "quote": hit.quote, "rationale": rationale(hit)}


def load_archive(model: str, prompt_version: str, categories: dict[str, str]) -> tuple[list[Snapshot], dict[str, str]]:
    """The snapshots, and for each text the flagged quotes it shares with another version of its page."""
    data = json.loads(ARCHIVE.read_text(encoding="utf-8"))
    if (data["model"], data["prompt_version"]) != (model, prompt_version.removesuffix(SUFFIX)):
        # Old and new labels must not be compared, but the live data can still be shown: a test stack stays on the
        # previous prompt while prod moves to the version the archive was relabelled with.
        print(f"WARNING: left out the v1 archive: it is labelled with {data['model']} {data['prompt_version']}, the live "
              f"data with {model} {prompt_version}. Relabel and repack it (sentiment-worker/relabel_archive.py, "
              f"tools/pack_archive.py).", file=sys.stderr)
        return [], {}
    texts = data["texts"]
    if prompt_version.endswith(SUFFIX):
        for t in texts.values():
            count_slogan(t)
    snaps = [Snapshot(date.fromisoformat(s["date"]), s["label"], False,
                      [Site(domain, domain, h, texts[h]["partisan"], texts[h].get("quote") or "",
                            texts[h].get("rationale") or "", texts[h]["types"], categories.get(domain, "agency"), texts[h].get("blame", ""),
                            texts[h].get("same_page", ""))
                       for domain, h in s["sites"].items()])
             for s in data["snapshots"]]
    return snaps, {h: "\n".join(t["shared_quotes"]) for h, t in texts.items() if "shared_quotes" in t}


def load_daily(rows: Iterable[dict]) -> list[Snapshot]:
    by_day: defaultdict[date, list[Site]] = defaultdict(list)
    for r in rows:
        by_day[r["scrape_date"]].append(Site(r["domain"], r["addr"], r["text_hash"], r["partisan"], r["quote"] or "",
                                             r["rationale"] or "", r["types"], r["category"]))
    return [Snapshot(d, day_label(d), True, sites) for d, sites in sorted(by_day.items())]


def load_traffic(cur, hosts: set[str]) -> Traffic:
    """DAP lists some hosts both with and without www.; add those together."""
    cur.execute("SELECT visit_date, total FROM dap_days")
    totals = {r["visit_date"]: int(r["total"]) for r in cur.fetchall()}
    cur.execute("SELECT visit_date, regexp_replace(host, '^www\\.', '') AS host, sum(visits) AS visits FROM dap_visits "
                "WHERE regexp_replace(host, '^www\\.', '') = ANY(%s) GROUP BY 1, 2", (sorted(hosts),))
    visits: defaultdict[date, dict[str, int]] = defaultdict(dict)
    for r in cur.fetchall():
        visits[r["visit_date"]][r["host"]] = int(r["visits"])
    return Traffic(totals, visits)


def largest_landing(snap: Snapshot) -> dict[str, object]:
    """The site most partisan addresses open: one busy page can have dozens of them."""
    sites = [s for p in snap.pages for s in p.sites if s.partisan]
    opened = Counter(re.split(r"[/:?]", s.addr)[0] for s in sites)
    host, count = opened.most_common(1)[0] if opened else ("", 0)
    return {"host": host, "addresses": count, "of": len(sites)}


def build(snaps: list[Snapshot], hosts: dict[str, str], traffic: Traffic,
          text_of: Callable[[str], str] = lambda _: "") -> SiteData:
    for s in snaps:
        s.pages = group_sites([x for x in s.sites if x.category == "agency"], hosts)
    labels = [host_labels(s, hosts) for s in snaps]
    return {
        "snapshots": [snapshot_row(s, h, traffic) for s, h in zip(snaps, labels)],
        "periods": estimate_visits(snaps, labels, traffic),
        "pages": pages_seen(snaps, hosts, traffic),
        "changes": label_changes(snaps, text_of),
        "events": notable_events(snaps),
        "comparison": same_addresses(snaps),
        "largest_landing": largest_landing(snaps[-1]),
        "sites_tracked": len({s.domain for snap in snaps for s in snap.sites}),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()

    conn = connect()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(LIVE_VERSION)
            version = cur.fetchone()
            if version is None:
                sys.exit("ERROR: nothing is classified yet")
            cur.execute("SELECT domain, site_category FROM domains WHERE site_category <> 'agency'")
            categories = {r["domain"]: r["site_category"] for r in cur.fetchall()}
            cur.execute(ROWS, dict(version))
            daily = load_daily(cur.fetchall())
            cur.execute(UNLABELLED, dict(version) | {"max_share": MAX_UNLABELLED_SHARE})
            waiting = {r["scrape_date"] for r in cur.fetchall()}
            for day in sorted(waiting):
                print(f"Left out {day}: too many of its pages have no label yet")
            daily = [s for s in daily if s.day not in waiting]
            archive, shared_quotes = load_archive(version["model"], version["prompt_version"], categories)
            snaps = archive + daily
            cur.execute(LANDINGS)
            landed = {r["domain"]: r["final_url"] for r in cur.fetchall()}
            domains = {s.domain for snap in snaps for s in snap.sites}
            hosts = {d: traffic_host(d, landed.get(d)) for d in domains}
            traffic = load_traffic(cur, set(hosts.values()))

            def text_of(text_hash: str) -> str:
                cur.execute("SELECT text FROM scrape_results WHERE text_hash = %s LIMIT 1", (text_hash,))
                row = cur.fetchone()
                return row["text"] if row else shared_quotes.get(text_hash, "")

            data = {"built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **version,
                    **build(snaps, hosts, traffic, text_of)}
    finally:
        conn.close()
    tmp = args.out.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    os.replace(tmp, args.out)
    print(f"Wrote {args.out} ({args.out.stat().st_size // 1024} KB), {len(snaps)} snapshots to {snaps[-1].label}")


if __name__ == "__main__":
    main()
