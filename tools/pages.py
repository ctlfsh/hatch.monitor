"""Which addresses are really one page. The SQL views in db/migrations/010_distinct_pages.sql use the same rule."""
import re
from collections import defaultdict


def page_groups(keys: list[tuple[str, str]]) -> list[list[int]]:
    """Positions grouped by page, given each one's (landing address, text hash). Two belong together
    if they share either, directly or through another one."""
    parent = list(range(len(keys)))

    def root(i: int) -> int:
        while parent[i] != i:
            i = parent[i]
        return i

    first: dict[tuple[str, str], int] = {}
    for i, (addr, text_hash) in enumerate(keys):
        for key in (("addr", addr), ("text", text_hash)):
            parent[root(i)] = root(first.setdefault(key, i))
    groups: defaultdict[int, list[int]] = defaultdict(list)
    for i in range(len(keys)):
        groups[root(i)].append(i)
    return list(groups.values())


def main_domain(page: list[tuple[str, str]]) -> str:
    """Of a page's (domain, landing address) pairs, the domain most of them land on (treasury.gov for
    home.treasury.gov), else the shortest."""
    hosts = [re.split(r"[/:?]", addr)[0] for _, addr in page]

    def landings(domain: str) -> int:
        return sum(("." + h).endswith("." + domain) for h in hosts)
    return min((domain for domain, _ in page), key=lambda d: (-landings(d), len(d), d))
