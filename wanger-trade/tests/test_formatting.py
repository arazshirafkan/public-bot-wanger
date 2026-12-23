"""The Phase 1 post: layout, escaping, links, hashtags, length; the disclaimer is never cut."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from wanger_trade.formatting.post import DISCLAIMER, hashtag, render_post
from wanger_trade.formatting.telegram_html import split_html, utf16_len


def post(**changes: Any) -> str:
    values: dict[str, Any] = {
        "icon": "🏦",
        "title": "Federal Reserve issues FOMC statement",
        "assets": [],
        "when": datetime(2026, 12, 18, 13, 30, tzinfo=UTC),
        "dated": True,
        "official": True,
        "source_name": "Federal Reserve",
        "url": "https://www.federalreserve.gov/x.htm",
        "hashtags": ["اقتصاد_جهانی"],
        "tz": ZoneInfo("Asia/Tehran"),
    }
    return render_post(**{**values, **changes})


def test_post_layout() -> None:
    assert post() == (
        "🏦 <b>Federal Reserve issues FOMC statement</b>\n\n"
        "🕒 زمان: ۱۷:۰۰ تهران\n"
        "📌 وضعیت: رسمی\n"
        '🔗 منبع: <a href="https://www.federalreserve.gov/x.htm">Federal Reserve</a>\n'
        "#اقتصاد_جهانی\n\n"
        "ℹ️ فقط خبر است، نه توصیهٔ مالی."
    )


def test_assets_unofficial_and_undated() -> None:
    text = post(assets=["BTC", "ETH"], official=False, dated=False)
    assert "🏷 دارایی: BTC, ETH\n" in text
    assert "🕒 زمان دریافت: ۱۷:۰۰ تهران" in text and "📌 وضعیت: گزارش اولیه" in text


def test_every_feed_value_is_escaped() -> None:
    text = post(
        title='<script>alert(1)</script> "we\'ll win" & <b>more</b>',
        source_name="Evil <i>Source</i>",
        url='https://x.example/a?b=1&c="><script>',
        hashtags=["<b>tag</b>"],
        assets=["<u>X</u>"],
    )
    assert "<script>" not in text and "<i>" not in text and "<u>" not in text
    assert "&lt;script&gt;" in text and "&amp;" in text
    assert 'href="https://x.example/a?b=1&amp;c=&quot;&gt;&lt;script&gt;"' in text


def test_non_web_links_are_not_links() -> None:
    assert "<a " not in post(url="javascript:alert(1)")


def test_at_most_three_hashtags_without_spaces() -> None:
    assert "\n#a #b #c\n" in post(hashtags=list("abcde"))
    assert hashtag("بیت کوین") == "#بیت_کوین" and hashtag("#x  y") == "#x_y" and hashtag(" ") == ""


def test_only_the_headline_is_shortened() -> None:
    for title in ("word " * 2000, "&" * 5000, "📈" * 3000):
        text = post(title=title, assets=["BTC"])
        assert utf16_len(text) <= 4096
        assert text.endswith(DISCLAIMER) and "🔗 منبع: <a href=" in text and "…</b>" in text


def test_long_text_is_split_within_telegram_limits() -> None:
    chunks = split_html("<b>" + "word " * 2000 + "</b>", 4096)
    assert len(chunks) > 1 and all(utf16_len(c) <= 4096 for c in chunks)
    assert all(c.count("<b>") == c.count("</b>") for c in chunks)
