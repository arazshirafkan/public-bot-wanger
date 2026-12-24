"""The Phase 1 post: layout, escaping, length; closing sentence, source and link are never cut."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from wanger_study.core.telegram_html import split_html, utf16_len
from wanger_study.domain.deadlines import DeadlineReader, DeadlineSet
from wanger_study.domain.facts import Facts
from wanger_study.formatting.post import (
    CLOSING,
    PostContent,
    hashtag,
    render_post,
    short_summary,
)

from .conftest import NOW, make_config

READER = DeadlineReader(make_config().deadlines)


def post(text: str = "Deadline: 31 January 2027", **changes: Any) -> str:
    values: dict[str, Any] = {
        "icon": "🎓",
        "title": "Example scholarship",
        "countries": ["🇩🇪 آلمان"],
        "levels": ["کارشناسی ارشد", "دکتری"],
        "summary": "",
        "opportunity": True,
        "facts": Facts(),
        "deadlines": READER.read(text),
        "status": "رسمی",
        "source_name": "Example Agency",
        "url": "https://fund.example/1",
        "hashtags": ["بورسیه"],
    }
    return render_post(PostContent(**{**values, **changes}), changes.pop("now", NOW))


def test_what_the_source_does_not_say_is_said_so() -> None:
    assert post("", countries=[], levels=[]) == (
        "🎓 <b>Example scholarship</b>\n\n"
        "🌍 کشور: در منبع ذکر نشده | مقطع: در منبع ذکر نشده\n"
        "💰 پوشش مالی: در منبع ذکر نشده\n"
        "✅ شرایط اصلی: در منبع ذکر نشده\n"
        "⏰ ددلاین: در منبع ذکر نشده\n"
        "📌 وضعیت: رسمی\n"
        '🔗 منبع: <a href="https://fund.example/1">Example Agency</a>\n'
        "#بورسیه\n\n"
        "ℹ️ پیش از اقدام، شرایط را در سایت رسمی بررسی کنید."
    )


@pytest.mark.parametrize(
    ("text", "line"),
    [
        (
            "Deadline: 31 January 2027",
            "⏰ ددلاین: ۳۱ ژانویه ۲۰۲۷ (۱۱ بهمن ۱۴۰۵) — ۴۴ روز مانده؛ ساعت: در منبع ذکر نشده",
        ),
        (
            "Deadline: 31 January 2027, 17:00",
            "؛ ساعت ۱۷:۰۰ (منطقهٔ زمانی در منبع ذکر نشده)",
        ),
        ("Deadline: 31 January 2027, 5 pm GMT", "؛ ساعت ۱۷:۰۰ به وقت GMT"),
        ("Rolling admission", "⏰ ددلاین: پذیرش مستمر (بدون ددلاین ثابت)"),
        ("Deadline: 31 January", "⏰ ددلاین: «31 January» (تاریخ کامل در منبع ذکر نشده)"),
    ],
)
def test_deadline_line(text: str, line: str) -> None:
    assert line in post(text)


def test_only_open_deadlines_are_listed() -> None:
    text = post("Deadline 1: 1 December 2026. Deadline 2: 1 March 2027. Deadline 3: 1 June 2027.")
    assert "⏰ ددلاین‌ها:\n• ۱ مارس ۲۰۲۷" in text and "• ۱ ژوئن ۲۰۲۷" in text
    assert "دسامبر" not in text


def test_days_left_are_counted_when_the_post_is_made() -> None:
    content = PostContent(
        "🎓", "T", [], [], "", True, Facts(), READER.read("Deadline: 31 January 2027"),
        "رسمی", "S", "https://s.example/1",
    )  # fmt: skip
    assert "۴۴ روز مانده" in render_post(content, NOW)
    assert "۴۲ روز مانده" in render_post(content, NOW + timedelta(days=2))


def test_every_feed_value_is_escaped() -> None:
    evil = "<script>alert(1)</script> & <b>x</b>"
    text = post(
        title=evil,
        summary=evil,
        source_name="Evil <i>Source</i>",
        url='https://x.example/a?b=1&c="><script>',
        facts=Facts([evil], [evil]),
        hashtags=["<u>tag</u>"],
    )
    assert "<script>" not in text and "<i>" not in text and "<u>" not in text
    assert text.count("<b>") == 1 and "&lt;script&gt;" in text
    assert "<a " not in post(url="javascript:alert(1)")


def test_at_most_three_hashtags() -> None:
    assert "\n#a #b #c\n" in post(hashtags=list("abcde"))
    assert hashtag("هزینه تحصیل") == "#هزینه_تحصیل" and hashtag(" ") == ""


def test_summary_is_one_to_three_whole_sentences() -> None:
    assert short_summary("One. Two! Three? Four.") == "One. Two! Three?"
    assert short_summary("") == ""
    assert short_summary("word " * 300) == ""  # a sentence is never cut


@pytest.mark.parametrize("limit", [4096, 700])
def test_closing_source_and_link_are_never_cut(limit: int) -> None:
    for title in ("word " * 2000, "&" * 5000, "🎓" * 3000):
        content = PostContent(
            "🎓", title, ["آلمان"], ["دکتری"], "A summary. " * 300, True,
            Facts(["f " * 120], ["c " * 120, "d " * 120]), READER.read("Deadline: 1 May 2027"),
            "رسمی", "Example Agency", "https://fund.example/1", ["بورسیه"],
        )  # fmt: skip
        text = render_post(content, NOW, limit)
        assert utf16_len(text) <= limit
        assert text.endswith(CLOSING) and "…</b>" in text
        assert '🔗 منبع: <a href="https://fund.example/1">Example Agency</a>' in text
        assert "⏰ ددلاین: ۱ مه ۲۰۲۷" in text and "📌 وضعیت: رسمی" in text


def test_news_without_a_deadline_shows_no_opportunity_lines() -> None:
    text = post("", opportunity=False, deadlines=DeadlineSet())
    assert "ددلاین" not in text and "پوشش مالی" not in text


def test_long_text_is_split_within_telegram_limits() -> None:
    chunks = split_html("<b>" + "word " * 2000 + "</b>", 4096)
    assert len(chunks) > 1 and all(utf16_len(c) <= 4096 for c in chunks)
    assert all(c.count("<b>") == c.count("</b>") for c in chunks)
