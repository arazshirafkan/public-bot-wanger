"""robots.txt by RFC 9309 (domain/robots.py): the longest rule wins, not the first one."""

from __future__ import annotations

import pytest

from wanger_trade.domain.robots import Robots

BEA = "User-agent: *\nDisallow: /\nAllow: /scb/\nAllow: /API/\n"
EIA = (
    "User-agent: *\nAllow: /\n\nDisallow: /reports/\nAllow: /reports/upcoming.php\nDisallow: /rss\n"
)
EU = (
    "User-agent: Baiduspider\nDisallow: /eurostat/\n\nUser-agent: *\n"
    "Disallow: /eurostat/*?*p_p_id=search\nDisallow: /*.pdf$\n"
)


@pytest.mark.parametrize(
    ("text", "path", "allowed"),
    [
        (BEA, "/API/signup/release_dates.json", True),
        (BEA, "/rss/rss.xml", False),
        (EIA, "/rss/press_rss.xml", False),
        (EIA, "/petroleum/supply/weekly/schedule.php", True),
        (EIA, "/reports/upcoming.php", True),
        (EIA, "/reports/x", False),
        (EU, "/eurostat/en/search?a=1&p_p_id=search_x", False),
        (EU, "/eurostat/o/calendars/eventsIcal?theme=0&category=0", True),
        (EU, "/a/file.pdf", False),
        (EU, "/a/file.pdf?x=1", True),
        ("", "/anything", True),
        ("User-agent: *\nDisallow:\n", "/anything", True),
        ("User-agent: *\nDisallow: /a\nAllow: /a\n", "/a", True),  # a tie: Allow
        ("User-agent: other\nUser-agent: WangerNewsBot\nDisallow: /x # no\n", "/x/1", False),
        ("User-agent: WangerNewsBot\nAllow: /\n\nUser-agent: *\nDisallow: /\n", "/x", True),
    ],
)
def test_the_most_specific_rule_decides(text: str, path: str, allowed: bool) -> None:
    robots = Robots.parse(text)
    assert robots.allows("WangerNewsBot/1.0", f"https://site.example{path}") is allowed
