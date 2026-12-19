import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from build_site import (Site, Snapshot, Traffic, build, group_sites, largest_landing, load_archive,  # noqa: E402
                        partisan_days, traffic_host)
from fetch_traffic import looks_complete  # noqa: E402

MODEL, BASE = "unsloth/Qwen4-35B-A3B-GGUF", "v4+think+x5"


def site(domain: str, partisan: bool, *, addr: str = "", text: str = "", category: str = "agency") -> Site:
    return Site(domain, addr or domain, text or f"{domain} {partisan}", partisan, f"quote {domain}" if partisan else "",
                "", ["praise"] if partisan else [], category)


def snap(day: int, *sites: Site, month: int = 12) -> Snapshot:
    return Snapshot(date(2026, month, day), f"{month}/{day}", True, list(sites))


def test_visits_go_to_the_landing_host_only_for_homepages():
    assert traffic_host("treasury.gov", "https://home.treasury.gov/") == "home.treasury.gov"
    assert traffic_host("irs.gov", "https://www.irs.gov/") == "irs.gov"
    assert traffic_host("a.gov", "https://www.a.gov/some/inner/page") == "a.gov"
    assert traffic_host("small.gov", "https://www.hhs.gov/programs/small/index.html") == "small.gov"
    assert traffic_host("b.gov", "https://www.c.gov/en/home.html") == "c.gov"
    assert traffic_host("d.gov", None) == "d.gov"


def test_partisan_days_are_the_measured_ones_and_those_between_two():
    d = [date(2026, 12, n) for n in range(1, 10)]
    assert partisan_days([(d[0], True), (d[3], True), (d[5], False), (d[8], True)]) == {d[0], d[1], d[2], d[3], d[8]}
    assert partisan_days([(d[0], True), (d[0], False), (d[2], False)]) == {d[0]}


def test_copies_that_differ_only_in_a_clock_are_one_page():
    sites = [Site(x, x, f"{x} text", True, "q", "", [], "agency", same_page="k") for x in ("wh.gov", "whitehouse.gov")]
    data = build([snap(1, *sites)], {}, Traffic({}, {}))
    (row,) = data["snapshots"]
    assert (row["partisan_pages"], row["pages"], row["partisan_domains"]) == (1, 1, 2)


def test_pages_domains_and_shared_hosts_are_counted_once():
    sites = [site(x, True, addr="home.t.gov", text="t") for x in ("t.gov", "ust.gov")] + [site("n.gov", False)]
    traffic = Traffic({date(2026, 12, 1): 1000}, {date(2026, 12, 1): {"home.t.gov": 60, "n.gov": 40}})
    data = build([snap(1, *sites, site("old.gov", True, category="archive"))],
                 {"t.gov": "home.t.gov", "ust.gov": "home.t.gov", "n.gov": "n.gov"}, traffic)
    (row,) = data["snapshots"]
    assert (row["partisan_pages"], row["pages"], row["partisan_domains"], row["domains"]) == (1, 2, 2, 3)
    assert row["types"] == {"praise": 1}
    assert row["visits"] == {"partisan": 60, "total": 100, "reach_pct": 60.0, "hosts": 2,
                             "top": {"host": "home.t.gov", "visits": 60}}
    assert [(p["domain"], p["also"], p["category"]) for p in data["pages"]] == \
        [("t.gov", ["ust.gov"], "agency"), ("old.gov", [], "archive")]


def test_the_site_most_partisan_addresses_open():
    s = snap(13, site("a.gov", True, addr="whitehouse.gov/x"), site("b.gov", True, addr="whitehouse.gov"),
             site("c.gov", True, addr="c.gov"), site("d.gov", False, addr="whitehouse.gov"))
    s.pages = group_sites(s.sites, {})
    assert largest_landing(s) == {"host": "whitehouse.gov", "addresses": 2, "of": 3}


def test_a_long_gap_starts_a_new_period():
    days = [date(2026, 2, 1), date(2026, 2, 2), date(2026, 6, 1), date(2026, 12, 1), date(2026, 12, 2)]
    traffic = Traffic({d: 100 for d in days}, {d: {"a.gov": 10} for d in days})
    snaps = [snap(1, site("a.gov", True), month=2), snap(2, site("a.gov", True), month=2),
             snap(1, site("a.gov", True)), snap(2, site("a.gov", True))]
    data = build(snaps, {}, traffic)
    assert [(p["from"], p["to"], p["total"]) for p in data["periods"]] == \
        [("2026-02-01", "2026-02-02", 20), ("2026-12-01", "2026-12-02", 20)]


def test_one_snapshot_flips_are_left_out_of_changes():
    def history(*labels: bool) -> list[Snapshot]:
        return [snap(i + 1, site("a.gov", p)) for i, p in enumerate(labels)]
    empty = Traffic({}, {})
    assert build(history(False, True, False, False), {}, empty)["changes"] == []
    (change,) = build(history(False, False, True, True), {}, empty)["changes"]
    assert (change["before"], change["after"], change["partisan"], change["quote"]) == (1, 2, True, "quote a.gov")
    assert len(build(history(False, False, True), {}, empty)["changes"]) == 1


def test_a_flip_on_wording_in_both_versions_is_not_a_change():
    def changes(old_text: str) -> list[dict[str, object]]:
        snaps = [snap(1, site("a.gov", False, text="old")), snap(2, site("a.gov", False, text="old")),
                 snap(3, site("a.gov", True, text="new"))]
        return build(snaps, {}, Traffic({}, {}), {"old": old_text, "new": "x quote a.gov"}.__getitem__)["changes"]
    assert changes("menu\nQuote  a.gov\nfooter") == []
    assert len(changes("menu")) == 1


def test_shutdown_banners_are_matched_by_wording_not_agency():
    def banner(domain: str, agency: str) -> Site:
        s = site(domain, True)
        s.blame = f"Mission-critical activities of {agency} will continue during the Democrat-led government shutdown."
        return s
    before = Snapshot(date(2025, 11, 13), "Nov 13, 2025 AM", False, [banner("hiv.gov", "HHS"), banner("flu.gov", "CDC")])
    after = Snapshot(date(2025, 11, 13), "Nov 13, 2025 PM", False, [banner("hiv.gov", "HHS"), site("flu.gov", False)])
    (event,) = build([before, after], {}, Traffic({}, {}))["events"]
    assert (event["stopped"], event["started"]) == (1, 0)
    assert event["banners"] == [{
        "text": "Mission-critical activities of [agency] will continue during the Democrat-led government shutdown.",
        "before": ["flu.gov", "hiv.gov"], "after": ["hiv.gov"]}]


def test_periods_are_compared_on_the_addresses_read_in_both():
    old = Snapshot(date(2026, 2, 8), "Feb 8, 2026", False, [site("a.gov", True), site("b.gov", False), site("gone.gov", True)])
    new = snap(12, site("a.gov", True), site("b.gov", True), site("new.gov", True), site("other.gov", False))
    empty = Traffic({}, {})
    assert build([old, new], {}, empty)["comparison"] == {
        "before": "Feb 8, 2026", "after": "12/12", "addresses": 2, "partisan_before": 1, "partisan_after": 2,
        "added": 2, "added_partisan": 1}
    assert build([new], {}, empty)["comparison"] is None


def test_a_day_still_filling_up_is_not_complete():
    assert looks_complete(3600, 4600)
    assert not looks_complete(1815, 4600)
    assert not looks_complete(0, None)


def test_the_archive_counts_slogans_only_for_a_version_that_does():
    def partisan(version: str) -> int:
        return sum(s.partisan for snap in load_archive(MODEL, version, {})[0] for s in snap.sites)

    assert partisan(f"{BASE}+s1") > partisan(BASE)
    flagged = [s for snap in load_archive(MODEL, f"{BASE}+s1", {})[0] for s in snap.sites if s.partisan]
    assert all(s.types for s in flagged if s.rationale.startswith("Uses a campaign slogan"))


def test_an_archive_labelled_with_another_prompt_is_left_out_not_fatal(capsys):
    assert load_archive(MODEL, "v3+think+x5+s1", {}) == ([], {})
    assert "left out the v1 archive" in capsys.readouterr().err
    assert load_archive(MODEL, BASE, {})[0]
