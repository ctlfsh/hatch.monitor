import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cycle_report import SHUTDOWN, CycleStatus, Row, changes_message, find_changes, group_pages, summary_message  # noqa: E402
from pages import main_domain  # noqa: E402


def row(domain: str, partisan: bool, prev: bool | None, *, addr: str = "", text: str = "", prev_text: str = "old",
        quote: str = "bad words", prev_quote: str = "") -> Row:
    body = text or f"page of {domain}"
    return Row(domain=domain, addr=addr or domain, text_hash=body, text=body, partisan=partisan,
               quote=quote if partisan else None, prev_partisan=prev, prev_quote=prev_quote or None,
               prev_text=prev_text if prev is not None else None)


def test_addresses_of_one_page_are_one_change():
    rows = [row(d, True, False, addr="home.treasury.gov") for d in ("treas.gov", "treasury.gov", "ustreas.gov")]
    (change,) = find_changes(rows).started
    assert (change.domain, change.others, change.borderline) == ("treasury.gov", 2, False)


def test_groups_chain_through_address_and_text():
    rows = [row("a.gov", False, False, addr="x.gov"), row("b.gov", False, False, addr="x.gov", text="same"),
            row("c.gov", False, False, text="same"), row("d.gov", False, False)]
    assert sorted(len(g) for g in group_pages(rows)) == [1, 3]
    assert main_domain([("wh.gov", "whitehouse.gov"), ("whitehouse.gov", "whitehouse.gov")]) == "whitehouse.gov"


def test_copy_of_an_already_partisan_page_is_not_a_change():
    ch = find_changes([row("hhs.gov", True, True, text="t"), row("dhhs.gov", True, None, text="t")])
    assert changes_message(ch) is None


def test_flip_without_new_wording_is_borderline():
    ch = find_changes([row("ice.gov", True, False, quote="Worst  of the Worst", prev_text="x worst of\nthe worst y"),
                       row("b.gov", False, True, text="still has it", prev_quote="still has it")])
    assert ch.started[0].borderline and ch.stopped[0].borderline


def test_straightened_quotation_marks_still_match():
    ch = find_changes([row("a.gov", True, False, quote="haven't \"voted\"", prev_text="If you haven’t “voted” yet")])
    assert ch.started[0].borderline


def test_priority_high_for_many_firm_changes_only():
    few = changes_message(find_changes([row(f"a{i}.gov", True, False) for i in range(4)]))
    many = changes_message(find_changes([row(f"a{i}.gov", True, False) for i in range(5)]))
    weak = changes_message(find_changes([row(f"a{i}.gov", True, False, quote="old") for i in range(5)]))
    assert few and many and weak
    assert (few[2], many[2], weak[2]) == ("default", "high", "default")


def test_only_new_shutdown_notices():
    notice = "Due to the lapse in appropriations this site is not updated"
    ch = find_changes([row("a.gov", False, False, text=notice), row("b.gov", False, False, text=notice + " b", prev_text=notice)])
    assert ch.shutdown == ["a.gov"]


def test_shutdown_wording():
    for text in ("Due to the ongoing government shutdown, this site is not updated", "the Democrat shutdown",
                 "Democrats shut down the government", "during a lapse in federal funding"):
        assert SHUTDOWN.search(text)
    for banner in ("activities of HHS will continue during the Democrat-led government shutdown.",
                   "The radical left has chosen to shut down the United States government",
                   "the Democrats’ Shutdown"):
        assert SHUTDOWN.search(banner)
    assert not SHUTDOWN.search("Exhibits: Health care, Government shutdown, Climate")


def test_summary_priority():
    run = {"total": 100, "good": 80, "failed": 20, "newly_failed": 1, "no_website": 5, "not_public": 3, "blocked": 2}
    status: CycleStatus = {"this_run": run, "sentiment_runs": {"unclassified": 0}, "sentiment_failing": 0, "newly_blocked_domains": ["a.gov"]}
    assert summary_message(status, [], False)[2] == "default"
    assert summary_message(status, [], True)[2] == "high"
