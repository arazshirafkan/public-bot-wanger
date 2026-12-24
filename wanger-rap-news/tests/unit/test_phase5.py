"""Phase 5, pure parts (docs/DECISIONS.md D-42 … D-46): review levels per category, the admin's
corrected text, ``/correct``'s arguments, the daily brief's dates, lines and links, the config's
locks. No database, no network."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from wanger_rapnews.bot.parsing import parse_command
from wanger_rapnews.bot.texts import admin_clock, reason_fa, semi_line
from wanger_rapnews.config.loader import load_config
from wanger_rapnews.config.models import (
    DailyConfig,
    LanguagePack,
    ReviewConfig,
    WeeklyConfig,
    persian_pack,
)
from wanger_rapnews.enums import SENSITIVE_CATEGORIES, Category, CorrectionKind, ReviewLevel
from wanger_rapnews.processing.digest import (
    BriefLine,
    date_text,
    first_line,
    gregorian_to_jalali,
    message_link,
    number,
    pick,
)
from wanger_rapnews.processing.releases import jalali_to_gregorian
from wanger_rapnews.processing.review_levels import (
    apply_level,
    auto_approve_moment,
    configured_levels,
    item_categories,
    level_for,
    semi_review,
)
from wanger_rapnews.publishing.compose import split_correction
from wanger_rapnews.publishing.corrections import parse

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 23, 17, 30, tzinfo=UTC)


def pack_with(**values: Any) -> LanguagePack:
    """The Persian pack with other values, validated (``model_copy`` would not validate)."""
    return LanguagePack.model_validate({**persian_pack().model_dump(), **values})


# ---------------------------------------------------------------- review levels (D-42)
def test_the_strictest_category_wins_and_sensitive_ones_are_always_manual() -> None:
    cfg = ReviewConfig(levels={Category.CONTROVERSY: ReviewLevel.SEMI})
    assert level_for(["album"], cfg, None) == (ReviewLevel.AUTOMATIC, "album")
    assert level_for(["album", "controversy"], cfg, None) == (ReviewLevel.SEMI, "controversy")
    assert level_for(["controversy", "death"], cfg, None) == (ReviewLevel.MANUAL, "death")
    assert level_for([], cfg, None) == (ReviewLevel.AUTOMATIC, None)
    assert level_for(["not-a-category"], cfg, None) == (ReviewLevel.AUTOMATIC, None)
    # /review's changes win over pipeline.yaml, except for the sensitive categories
    changes = {"default": "manual", "controversy": "automatic", "death": "automatic"}
    default, levels = configured_levels(cfg, changes)
    assert default is ReviewLevel.MANUAL
    assert levels["controversy"] is ReviewLevel.AUTOMATIC
    assert levels["album"] is ReviewLevel.MANUAL
    for category in SENSITIVE_CATEGORIES:
        assert levels[category.value] is ReviewLevel.MANUAL
    assert level_for([], cfg, changes) == (ReviewLevel.MANUAL, None)
    # garbage in the settings falls back to the configuration
    assert configured_levels(cfg, {"default": "sometimes"})[0] is ReviewLevel.AUTOMATIC


def test_a_sensitive_category_cannot_be_configured_below_manual() -> None:
    for level in (ReviewLevel.AUTOMATIC, ReviewLevel.SEMI):
        with pytest.raises(ValidationError):
            ReviewConfig(levels={Category.DEATH: level})
    assert ReviewConfig(levels={Category.ARREST: ReviewLevel.MANUAL}).levels


def test_a_level_only_adds_review() -> None:
    assert apply_level([], ReviewLevel.AUTOMATIC, "album") == ([], False)
    assert apply_level([], ReviewLevel.SEMI, "diss") == (["category_semi:diss"], True)
    # with another reason a human decides anyway: never semi-automatic
    assert apply_level(["sensitive:death"], ReviewLevel.SEMI, "diss") == (
        ["sensitive:death"],
        False,
    )
    assert apply_level(["low_confidence"], ReviewLevel.MANUAL, None) == (
        ["low_confidence", "category_manual:default"],
        False,
    )
    assert "نیمه‌خودکار" in reason_fa("category_semi:diss", {})
    assert "دستی" in reason_fa("category_manual:death", {})


def test_ai_categories_count_only_when_configured() -> None:
    classification = {"categories": ["album"]}
    assert item_categories(classification, ["diss"], ReviewConfig()) == ["album", "diss"]
    off = ReviewConfig(ai_categories=False)
    assert item_categories(classification, ["diss"], off) == ["album"]
    assert item_categories(None, None, ReviewConfig()) == []


def test_the_semi_moment_and_its_card_line() -> None:
    cfg = ReviewConfig(semi_delay_minutes=30)
    moment = auto_approve_moment(NOW, cfg)
    assert moment == NOW + timedelta(minutes=30)
    review = semi_review({"reasons": ["category_semi:diss"]}, moment)
    assert review["level"] == "semi" and review["auto_at"] == moment.isoformat()
    assert admin_clock(NOW, "Asia/Tehran") == "۲۱:۰۰"  # UTC+3:30
    line = semi_line(review, "Asia/Tehran")
    assert line is not None and "۲۱:۳۰" in line and "نیمه‌خودکار" in line
    assert semi_line({"reasons": []}, "Asia/Tehran") is None


# ---------------------------------------------------------------- corrections (D-43)
def test_the_corrected_headline_is_a_short_first_line_before_an_empty_line() -> None:
    assert split_correction("تیتر تازه\n\nمتن درست خبر") == ("تیتر تازه", "متن درست خبر")
    assert split_correction("فقط متن درست") == (None, "فقط متن درست")
    assert split_correction("خط یک\nخط دو\n\nبقیه") == (None, "خط یک\nخط دو\n\nبقیه")
    long_head = "ت" * 151
    assert split_correction(f"{long_head}\n\nمتن") == (None, f"{long_head}\n\nمتن")
    assert split_correction("تیتر\n\n   ") == (None, "تیتر")


def test_correct_arguments() -> None:
    assert parse("") is None and parse("abc12345") is None
    assert parse("abc12345 edit") is None  # an edit needs the text
    assert parse("abc12345 edit تیتر\n\nمتن") == ("abc12345", CorrectionKind.EDIT, "تیتر\n\nمتن")
    assert parse("abc12345 ویرایش متن") == ("abc12345", CorrectionKind.EDIT, "متن")
    assert parse("abc12345 delete") == ("abc12345", CorrectionKind.DELETE, "")
    assert parse("abc12345 حذف دلیل حذف") == ("abc12345", CorrectionKind.DELETE, "دلیل حذف")
    assert parse("abc12345 تاریخ کنسرت ۲ دی است") == (
        "abc12345",
        CorrectionKind.NOTE,
        "تاریخ کنسرت ۲ دی است",
    )


def test_a_long_correction_reaches_the_service_whole() -> None:
    text = "ب" * 3200
    parsed = parse_command(f"/correct abc12345 edit {text}")
    assert parsed is not None and parsed[1].endswith(text)
    other = parse_command(f"/reject {text}")
    assert other is not None and len(other[1]) == 500  # other commands keep their limit


# ---------------------------------------------------------------- the daily brief (D-44)
def test_jalali_dates_round_trip() -> None:
    assert gregorian_to_jalali(date(2026, 12, 23)) == (1405, 10, 2)
    assert gregorian_to_jalali(date(2025, 3, 21)) == (1404, 1, 1)
    assert gregorian_to_jalali(date(2024, 3, 20)) == (1403, 1, 1)
    day = date(1990, 1, 1)
    while day.year < 2060:
        jy, jm, jd = gregorian_to_jalali(day)
        assert jalali_to_gregorian(jy, jm, jd) == day, day
        day += timedelta(days=17)


def test_date_text_follows_the_channel_calendar() -> None:
    cfg = load_config(ROOT / "config")
    fa, ru = cfg.languages.pack("fa"), cfg.languages.pack("ru")
    assert date_text(date(2026, 12, 23), fa) == "۲ دی ۱۴۰۵"
    assert date_text(date(2026, 12, 23), ru) == "23 декабря 2026"
    plain = pack_with(calendar="gregorian", months=[])
    assert date_text(date(2026, 12, 23), plain) == "2026-12-23"
    assert number(12, fa) == "۱۲" and number(12, ru) == "12"
    assert fa.daily_title == "🎤 Wanger Persian Rap Daily" and fa.timezone == "Asia/Tehran"


def test_links_point_to_the_channels_own_message() -> None:
    assert message_link("rap_dest", -1003333333333, 42) == "https://t.me/rap_dest/42"
    assert message_link(None, -1003333333333, 42) == "https://t.me/c/3333333333/42"


def test_first_line_is_the_sources_own_words() -> None:
    assert first_line("\n🔥\n  آلبوم   تازه منتشر شد  \nخط دوم", 90) == "آلبوم تازه منتشر شد"
    assert first_line("🔥 ✨", 90) == ""
    assert len(first_line("ا" * 200, 90)) <= 90


def _line(event: int | None, importance: int, minute: int, headline: str = "خبر") -> BriefLine:
    return BriefLine(
        headline=headline,
        url=None,
        status="🟢 رسمی",
        source="@rap_source",
        importance=importance,
        published_at=NOW + timedelta(minutes=minute),
        event_id=event,
    )


def test_one_line_per_event_the_most_important_first() -> None:
    lines = [
        _line(1, 50, 5, "دوم از رویداد ۱"),
        _line(1, 50, 1, "اول از رویداد ۱"),
        _line(2, 90, 3),
        _line(None, 10, 2),
        _line(None, 10, 0, "قدیمی‌تر"),
    ]
    chosen = pick(lines, 10)
    assert [line.importance for line in chosen] == [90, 50, 10, 10]
    assert chosen[1].headline == "اول از رویداد ۱"
    assert chosen[2].headline == "قدیمی‌تر"
    assert len(pick(lines, 2)) == 2


def test_daily_and_weekly_times_are_validated() -> None:
    for bad in ("24:00", "9:00", "21:60", "noon"):
        with pytest.raises(ValidationError):
            DailyConfig(time=bad)
        with pytest.raises(ValidationError):
            WeeklyConfig(time=bad)
    with pytest.raises(ValidationError):
        DailyConfig(min_items=5, max_items=3)
    with pytest.raises(ValidationError):
        WeeklyConfig(weekday=8)
    with pytest.raises(ValidationError):
        pack_with(timezone="Mars/Olympus")
    with pytest.raises(ValidationError):
        pack_with(months=["Jan"])
    assert pack_with(timezone="Europe/Moscow").timezone == "Europe/Moscow"


def test_the_shipped_config_has_the_phase_5_sections() -> None:
    cfg = load_config(ROOT / "config")
    review = cfg.pipeline.review
    assert review.levels.get(Category.CONTROVERSY) is ReviewLevel.SEMI
    _, levels = configured_levels(review, None)
    assert all(levels[c.value] is ReviewLevel.MANUAL for c in SENSITIVE_CATEGORIES)
    assert cfg.pipeline.corrections.delete_max_hours <= 48
    assert cfg.pipeline.daily.time == "21:00" and cfg.pipeline.weekly.weekday == 5
    assert len(cfg.languages.pack("ru").months) == 12
