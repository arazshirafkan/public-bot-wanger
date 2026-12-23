"""The Phase 1 post: layout, labels, escaping, links, hashtags, length."""

from __future__ import annotations

import pytest

from wanger_gaming.domain.enums import EventType
from wanger_gaming.formatting.post import hashtag, render_post
from wanger_gaming.formatting.telegram_html import split_html, utf16_len

URL = "https://www.games.example/news/1"


def test_post_layout() -> None:
    text = render_post(
        title="Fable is delayed",
        source_name="Example Games",
        url=URL,
        event_type=EventType.DELAY,
        platforms=["PS5", "PC"],
        hashtags=["Fable", "PC"],
    )
    assert text == (
        "⏳ <b>Fable is delayed</b>\n\n"
        "🕹 پلتفرم: PS5, PC\n"
        "📌 وضعیت: گزارش\n"
        "📰 منبع: Example Games\n"
        '🔗 <a href="https://www.games.example/news/1">www.games.example</a>\n\n'
        "#Fable #PC"
    )


def test_no_platform_line_without_a_platform() -> None:
    assert "🕹" not in render_post(title="t", source_name="s", url=URL)


@pytest.mark.parametrize(
    ("event", "official", "label"),
    [
        (EventType.RELEASE, True, "رسمی"),
        (EventType.RELEASE, False, "گزارش"),
        (EventType.RUMOR_LEAK, False, "شایعه"),
        (EventType.RUMOR_LEAK, True, "شایعه"),  # a rumour is never made official
    ],
)
def test_status_label(event: EventType, official: bool, label: str) -> None:
    text = render_post(title="t", source_name="s", url=URL, event_type=event, official=official)
    assert f"📌 وضعیت: {label}\n" in text


def test_every_feed_value_is_escaped() -> None:
    text = render_post(
        title='<script>alert(1)</script> "it\'s done" & <b>more</b>',
        source_name="Evil <i>Source</i>",
        url='https://x.example/a?b=1&c="><script>',
        platforms=["<u>PC</u>"],
        hashtags=["<b>tag</b>"],
    )
    assert "<script>" not in text and "<i>" not in text and "<u>" not in text
    assert "&lt;script&gt;" in text and "&amp;" in text
    assert 'href="https://x.example/a?b=1&amp;c=&quot;&gt;&lt;script&gt;"' in text
    assert "#&lt;b&gt;tag&lt;/b&gt;" in text


def test_non_web_links_are_not_links() -> None:
    text = render_post(title="t", source_name="s", url="javascript:alert(1)")
    assert "<a " not in text and "href" not in text


def test_at_most_three_hashtags_without_spaces() -> None:
    text = render_post(title="t", source_name="s", url=URL, hashtags=list("abcde"))
    assert text.endswith("#a #b #c")
    assert hashtag("Red Dead") == "#Red_Dead" and hashtag("#x  y") == "#x_y" and hashtag(" ") == ""


def test_a_long_title_is_cut_but_source_and_link_stay() -> None:
    text = render_post(title="🎮 & word " * 900, source_name="Example Games", url=URL)
    assert utf16_len(text) <= 4096
    assert "📰 منبع: Example Games" in text and f'<a href="{URL}">' in text


def test_long_text_is_split_within_telegram_limits() -> None:
    markup = "<b>" + "word " * 2000 + "</b>"
    chunks = split_html(markup, 4096)
    assert len(chunks) > 1 and all(utf16_len(c) <= 4096 for c in chunks)
    assert all(c.count("<b>") == c.count("</b>") for c in chunks)
