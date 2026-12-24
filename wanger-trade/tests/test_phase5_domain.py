"""Breaking news, trends, digests, editorial rules and the owner's settings: the pure parts."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from wanger_trade.config.models import BreakingConfig, RuleConfig, RulesFile
from wanger_trade.domain import breaking, digest, reliability, rules
from wanger_trade.domain.admin_state import (
    OVERRIDES,
    OVERRIDES_KEY,
    PAUSED_KEY,
    SOURCES_OFF_KEY,
    AdminState,
    apply,
)
from wanger_trade.domain.digest import DigestItem
from wanger_trade.domain.enums import EventType
from wanger_trade.domain.trending import Mention, trends
from wanger_trade.formatting.digest import render_daily, render_weekly
from wanger_trade.formatting.post import DISCLAIMER
from wanger_trade.formatting.telegram_html import utf16_len

from .conftest import NOW, make_config

CFG = make_config()
BREAKING = CFG.pipeline.breaking
DIGEST = CFG.pipeline.digest
TEHRAN = ZoneInfo("Asia/Tehran")


# ------------------------------------------------------------------ breaking


def test_a_candidate_needs_the_threshold_of_its_kind() -> None:
    assert breaking.candidate(EventType.RATE_DECISION, 75, BREAKING) == "event:rate_decision"
    assert breaking.candidate(EventType.RATE_DECISION, 74, BREAKING) is None
    assert breaking.candidate(EventType.EARNINGS, 84, BREAKING) is None
    assert breaking.candidate(EventType.EARNINGS, 85, BREAKING) == "importance"
    assert breaking.candidate(EventType.EARNINGS, 10, BREAKING, rule=True) == "rule"
    assert breaking.candidate(EventType.RATE_DECISION, 100, BREAKING, rule=False) is None
    off = BREAKING.model_copy(update={"enabled": False})
    assert breaking.candidate(EventType.RATE_DECISION, 100, off) is None


@pytest.mark.parametrize("kind", [EventType.RUMOR, EventType.ANALYST_OPINION])
def test_a_rumour_is_never_breaking(kind: EventType) -> None:
    assert breaking.candidate(kind, 100, BREAKING, rule=True) is None
    with pytest.raises(ValidationError):
        BreakingConfig(never=[])


def test_the_last_look_before_the_send() -> None:
    def ok(scores: Any = None, minutes: float = 5, sent: int = 0, dated: bool = True) -> bool:
        return breaking.now_ok(
            {"breaking": "importance", **(scores or {})},
            published_at=NOW - timedelta(minutes=minutes) if dated else None,
            now=NOW,
            sent_last_hour=sent,
            cfg=BREAKING,
        )

    assert ok()
    assert ok(minutes=30) and not ok(minutes=31)  # old news is never breaking
    assert not ok(dated=False)  # the source gave no time: we cannot know
    assert not ok(sent=3)
    assert not ok({"breaking": None})
    assert not ok({"confidence": {"contradicted": True}})
    assert not ok({"confidence": {"unverifiable": True}})


# ------------------------------------------------------------------ trending


def mentions(count: int, start: timedelta, step: timedelta, prefix: str = "s") -> list[Mention]:
    return [
        Mention(NOW - start - i * step, "asset:BTC", "بیت‌کوین", "asset", f"{prefix}{i}")
        for i in range(count)
    ]


def test_trends_compare_with_the_usual_rate() -> None:
    settings: dict[str, Any] = {
        "windows_minutes": [60, 240],
        "baseline_hours": 72,
        "min_count": 3,
        "min_ratio": 3,
    }
    minute = timedelta(minutes=1)
    busy = mentions(4, 5 * minute, 10 * minute)
    (found,) = trends(busy, NOW, **settings)
    assert (found.key, found.count, found.window_minutes) == ("asset:BTC", 4, 60)
    # the same story told four times is one story
    copies = [Mention(m.at, m.key, m.name, m.kind, "one") for m in busy]
    assert trends(copies, NOW, **settings) == []
    # four an hour is the usual rate of this asset: no trend
    usual = mentions(300, timedelta(hours=1, minutes=1), 15 * minute, "old")
    assert trends([*busy, *usual], NOW, **settings) == []


# ------------------------------------------------------------------ digests


def item(n: int, **changes: Any) -> DigestItem:
    values: dict[str, Any] = {
        "market": "macro",
        "title": f"تیتر {n}",
        "url": f"https://t.me/c/1/{n}",
        "importance": 60,
        "at": NOW + timedelta(minutes=n),
        "status": "گزارش اولیه",
        "story": f"s{n}",
        **changes,
    }
    return DigestItem(**values)


def test_digest_windows_follow_tehran() -> None:
    at = datetime(2026, 12, 18, 18, 30, tzinfo=UTC)  # 22:00 in Tehran
    assert digest.daily_due(at - timedelta(minutes=1), DIGEST, TEHRAN) is None
    window = digest.daily_due(at, DIGEST, TEHRAN)
    assert window is not None and window.day == date(2026, 12, 18)
    assert (window.start, window.end) == (at - timedelta(days=1), at)
    assert digest.daily_due(at + timedelta(hours=2), DIGEST, TEHRAN) is None  # too late: skipped
    late = DIGEST.model_copy(update={"daily_hour": 23})  # past midnight it is still that day
    assert digest.daily_due(at + timedelta(hours=1, minutes=5), late, TEHRAN) is not None
    after_midnight = digest.daily_due(at + timedelta(hours=2, minutes=5), late, TEHRAN)
    assert after_midnight is not None and after_midnight.day == date(2026, 12, 18)
    saturday = datetime(2026, 12, 19, 7, 30, tzinfo=UTC)
    week = digest.weekly_due(saturday, DIGEST, TEHRAN)
    assert week is not None and week.end - week.start == timedelta(days=7)
    assert digest.weekly_due(saturday + timedelta(days=1), DIGEST, TEHRAN) is None
    off = DIGEST.model_copy(update={"daily_hour": None, "weekly_weekday": None})
    assert digest.daily_due(at, off, TEHRAN) is digest.weekly_due(saturday, off, TEHRAN) is None


def test_digest_keeps_one_line_per_story_and_the_important_ones() -> None:
    items = [
        item(1, story="same", title="خبر اول"),
        item(2, story="same", title="به‌روزرسانی"),
        item(3, market="crypto", importance=90),
        item(4, importance=20),
        *[item(n, importance=50 + n) for n in range(5, 10)],
    ]
    sections = digest.daily(items, DIGEST, {})
    assert [m for m, _ in sections] == ["crypto", "macro"]
    assert len(sections[1][1]) == DIGEST.per_market
    titles = [i.title for i in digest.weekly(items, DIGEST)]
    assert "به‌روزرسانی" in titles and "خبر اول" not in titles and "تیتر 4" not in titles
    assert digest.daily(items[:2], DIGEST, {}) == []  # one story is no digest


def test_digest_posts() -> None:
    items = [item(1, title="A <b>&"), item(2, disputed=True), item(3, status="رسمی")]
    text = render_daily(date(2026, 12, 18), [("🏛", "اقتصاد کلان", items)], TEHRAN)
    assert "A &lt;b&gt;&amp;" in text and "۱۵:۳۱" in text and "(رسمی)" in text
    assert "گزارش‌های متفاوت" in text and text.endswith(DISCLAIMER)
    many = [item(n, title="ت" * 200) for n in range(1, 30)]
    for shown in (
        render_weekly(date(2026, 12, 19), many, TEHRAN, 2000),
        render_daily(date(2026, 12, 19), [("🏛", "م", many[:5])] * 6, TEHRAN, 2500),
    ):
        assert utf16_len(shown) <= 2500 and shown.endswith(DISCLAIMER)


# ------------------------------------------------------------------ rules


FACTS: dict[str, Any] = {
    "event_type": "rate_decision",
    "market": "macro",
    "assets": ["EUR/USD", "GOLD"],
    "importance": 70,
    "confidence": 60,
    "official": True,
    "story_role": None,
}


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        ("importance >= 70 and confidence < 70", True),
        ("importance > 70 or market == crypto", False),
        ("not (market == crypto) and official == true", True),
        ("event_type in [rate_decision, earnings]", True),
        ("event_type not in [rate_decision]", False),
        ("assets == GOLD", True),
        ("assets in [BTC, 'EUR/USD']", True),
        ("assets != GOLD", False),
        ("story_role == null", True),
        ("independent_sources > 1", False),  # unknown is not "more"
    ],
)
def test_conditions(when: str, expected: bool) -> None:
    rule = rules.compile_rule("r", when, {"priority": "high"})
    assert bool(rules.apply([rule], FACTS).matched) is expected


@pytest.mark.parametrize(
    ("when", "then"),
    [
        ("importance >", {"priority": "high"}),
        ("price > 3", {"priority": "high"}),
        ("__import__('os')", {"priority": "high"}),
        ("importance > 3 market == x", {"priority": "high"}),
        ("importance > 3", {"publish": True}),  # there is no action that publishes
        ("importance > 3", {"confidence_min": 95}),
        ("importance > 3", {"priority": "now"}),
        ("importance > 3", {"human_review": "yes"}),
        ("importance > 3", {}),
    ],
)
def test_bad_rules_are_refused(when: str, then: dict[str, Any]) -> None:
    with pytest.raises((rules.RuleError, ValidationError)):
        RuleConfig(name="bad-rule", when=when, then=then)


def test_rule_files_name_real_things() -> None:
    def config(when: str) -> None:
        file = RulesFile(rules=[RuleConfig(name="mine", when=when, then={"human_review": True})])
        type(CFG).model_validate({**CFG.model_dump(by_alias=True), "rules": file.model_dump()})

    config("assets in [BTC] and market == crypto")
    for wrong in ("market == krypto", "assets == BTCC", "event_type != rumour", "source == nobody"):
        with pytest.raises(ValidationError, match="unknown"):
            config(wrong)


# ------------------------------------------------------------------ the owner's settings


def test_overrides_have_bounds() -> None:
    assert OVERRIDES["min_confidence"].parse("۷۰") == 70
    for key, bad in (
        ("min_confidence", "49"),
        ("mode", "yolo"),
        ("daily_hour", "24"),
        ("max_posts", "x"),
    ):
        with pytest.raises(ValueError, match=r"\S"):
            OVERRIDES[key].parse(bad)


def test_state_is_laid_over_the_config() -> None:
    state = AdminState.of(
        {
            PAUSED_KEY: True,
            SOURCES_OFF_KEY: ["test-wire", "gone"],
            OVERRIDES_KEY: {"mode": "semi", "min_confidence": 10, "breaking": 99, "nonsense": 1},
        }
    )
    assert state.paused and state.overrides == {"mode": "semi", "breaking": 99}  # 10 is ignored
    changed = apply(CFG, state)
    assert changed.editorial.default_mode == "semi"
    assert changed.editorial.auto_publish.min_confidence == 50
    assert changed.pipeline.breaking.importance_at_least == 99
    assert [s.id for s in changed.active_sources] == ["test-multi", "test-bank"]
    assert len(CFG.active_sources) == 3 and CFG.editorial.default_mode == "auto"
    for key, spec in OVERRIDES.items():  # every path exists
        assert spec.current(CFG) is not None, key


def test_reliability_is_only_suggested() -> None:
    assert reliability.suggest(80, 3, 6) is None  # too few decisions
    assert "کمتر" in (reliability.suggest(80, 7, 3) or "")
    assert "بیشتر" in (reliability.suggest(70, 20, 0) or "")
    assert reliability.suggest(90, 20, 0) is None
