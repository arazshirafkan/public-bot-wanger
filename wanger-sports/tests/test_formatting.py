"""The Phase 1 post (spec B5): escaping, links, hashtags, length."""

from __future__ import annotations

from wanger_sports.formatting.post import hashtag, render_post
from wanger_sports.formatting.telegram_html import split_html, utf16_len


def test_post_layout() -> None:
    text = render_post(
        title="Arsenal beat Chelsea 2-1",
        source_name="BBC Sport",
        url="https://www.bbc.co.uk/sport/football/1",
        hashtags=["فوتبال", "لیگ_برتر_انگلیس"],
    )
    assert text == (
        "📰 <b>Arsenal beat Chelsea 2-1</b>\n\n"
        "📰 منبع: BBC Sport\n"
        '🔗 <a href="https://www.bbc.co.uk/sport/football/1">www.bbc.co.uk</a>\n\n'
        "#فوتبال #لیگ_برتر_انگلیس"
    )


def test_every_feed_value_is_escaped() -> None:
    text = render_post(
        title='<script>alert(1)</script> "we\'ll win" & <b>more</b>',
        source_name="Evil <i>Source</i>",
        url='https://x.example/a?b=1&c="><script>',
        hashtags=["<b>tag</b>"],
    )
    assert "<script>" not in text and "<i>" not in text
    assert "&lt;script&gt;" in text and "&amp;" in text
    assert 'href="https://x.example/a?b=1&amp;c=&quot;&gt;&lt;script&gt;"' in text
    assert "#&lt;b&gt;tag&lt;/b&gt;" in text


def test_non_web_links_are_not_links() -> None:
    text = render_post(title="t", source_name="s", url="javascript:alert(1)", hashtags=[])
    assert "<a " not in text and "href" not in text


def test_at_most_three_hashtags_without_spaces() -> None:
    text = render_post(title="t", source_name="s", url="https://x.example", hashtags=list("abcde"))
    assert text.endswith("#a #b #c")
    assert hashtag("لیگ برتر") == "#لیگ_برتر" and hashtag("#x  y") == "#x_y" and hashtag(" ") == ""


def test_long_text_is_split_within_telegram_limits() -> None:
    markup = "<b>" + "word " * 2000 + "</b>"
    chunks = split_html(markup, 4096)
    assert len(chunks) > 1 and all(utf16_len(c) <= 4096 for c in chunks)
    assert all(c.count("<b>") == c.count("</b>") for c in chunks)
