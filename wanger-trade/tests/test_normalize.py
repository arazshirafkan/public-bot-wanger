"""NORMALIZE: canonical URLs, HTML cleanup, UTC times, language detection, the article draft."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from wanger_trade.adapters.feeds.parser import parse_feed
from wanger_trade.config.models import DedupConfig, IngestConfig
from wanger_trade.domain.article import Rejected, check_draft
from wanger_trade.domain.feed import RawEntry
from wanger_trade.domain.language import detect_language
from wanger_trade.domain.normalize import entry_to_draft, title_key, url_policy
from wanger_trade.domain.text import html_to_text
from wanger_trade.domain.urls import normalize_url, url_key

from .conftest import NOW, feed, make_config, rss, source

POLICY = url_policy(make_config().pipeline.dedup)


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        (
            "https://www.news.example.co.uk/markets/oil/123?utm_source=rss&utm_medium=x&at_medium=y",
            "https://news.example.co.uk/markets/oil/123",
        ),
        ("HTTPS://Example.COM:443/a//b/?b=2&a=1#frag", "https://example.com/a/b?a=1&b=2"),
        ("http://m.quotes.com/fx/story?id=5&fbclid=zzz", "http://quotes.com/fx/story?id=5"),
        ("https://example.com/caf%C3%A9", "https://example.com/caf%C3%A9"),
        ("javascript:alert(1)", None),
        ("ftp://example.com/x", None),
        ("", None),
    ],
)
def test_canonical_url(raw: str, canonical: str | None) -> None:
    assert normalize_url(raw, POLICY) == canonical


def test_url_key_ignores_the_scheme() -> None:
    assert url_key("https://a.example/x") == url_key("http://a.example/x") == "a.example/x"


def test_html_is_removed_and_scripts_dropped() -> None:
    text = html_to_text("<p>Oil <b>steady</b> &amp; gold flat.</p><script>alert(1)</script>")
    assert text == "Oil steady & gold flat."


@pytest.mark.parametrize(
    ("text", "fallback", "language"),
    [
        ("The Federal Reserve kept interest rates unchanged after the meeting", "en", "en"),
        (
            "El Banco Central Europeo mantiene los tipos de interés sin cambios en la reunión",
            "en",
            "es",
        ),
        ("بانک مرکزی اروپا نرخ بهره را بدون تغییر نگه داشت", "en", "fa"),
        ("CPI", "en", "en"),  # too short to tell: the source's language
    ],
)
def test_language_detection(text: str, fallback: str, language: str) -> None:
    assert detect_language(text, fallback) == language


def test_entry_to_draft_from_a_real_shaped_feed() -> None:
    config = make_config()
    parsed = parse_feed(feed("wire.xml"), "https://wire.example/rss", 50)
    src = source("test-wire", "https://wire.example/rss")
    draft = entry_to_draft(
        parsed.entries[0], src, NOW, config.pipeline.ingest, config.pipeline.dedup, POLICY
    )
    assert draft.canonical_url == "https://wire.example/news/euro-inflation"
    assert draft.url_key == "wire.example/news/euro-inflation"
    assert "<" not in draft.description_original and "alert" not in draft.description_original
    assert draft.published_at == datetime(2026, 12, 18, 11, 0, tzinfo=UTC)
    assert draft.image_url == "https://img.wire.example/euro.jpg"  # stored, never posted
    assert draft.tags == ["Economy"] and draft.language == "en"
    assert draft.title_key == "eurozone inflation eases to 2.1% in november"
    assert draft.content_hash and draft.content_hash.startswith("sha256:")


def test_times_are_converted_to_utc() -> None:
    body = rss([{"title": "Oil inventories fall again", "link": "https://x.example/1"}]).replace(
        b"GMT", b"+0330"
    )
    entry = parse_feed(body, "https://x.example/rss", 5).entries[0]
    assert entry.published is not None and entry.published.utcoffset().total_seconds() == 0


def test_items_without_url_or_with_short_titles_are_rejected() -> None:
    config = make_config()
    src = source("src-x", "https://x.example/rss")
    entry = RawEntry(None, None, "No link at all here", "", "", None, NOW)
    with pytest.raises(Rejected, match="no_valid_url"):
        entry_to_draft(entry, src, NOW, IngestConfig(), DedupConfig(), POLICY)
    short = RawEntry("g", "https://x.example/a", "Hi", "", "", None, NOW)
    draft = entry_to_draft(short, src, NOW, IngestConfig(), DedupConfig(), POLICY)
    with pytest.raises(Rejected, match="title_too_short"):
        check_draft(draft, config.pipeline.ingest)


def test_future_dates_are_clamped() -> None:
    src = source("src-x", "https://x.example/rss")
    entry = RawEntry(
        "g",
        "https://x.example/a",
        "A rate cut from the future",
        "",
        "",
        None,
        datetime(2027, 1, 1, tzinfo=UTC),
    )
    draft = check_draft(
        entry_to_draft(entry, src, NOW, IngestConfig(), DedupConfig(), POLICY), IngestConfig()
    )
    assert draft.published_at == NOW


def test_title_key() -> None:
    assert title_key("Live: Fed minutes #FOMC https://t.co/x") == "live fed minutes"


def test_malformed_but_usable_feed_is_parsed() -> None:
    parsed = parse_feed(feed("broken.xml"), "https://delta.example/rss", 50, "application/rss+xml")
    assert parsed.entries and parsed.warning


@pytest.mark.parametrize("body", [b"", b"   ", feed("not_a_feed.html")])
def test_not_a_feed_raises(body: bytes) -> None:
    from wanger_trade.adapters.feeds.parser import FeedParseError

    with pytest.raises(FeedParseError):
        parse_feed(body, "https://x.example/rss", 50, "text/html")


def test_atom_feed() -> None:
    parsed = parse_feed(feed("atom.xml"), "https://bank.example/atom", 50)
    assert [e.link for e in parsed.entries] == [
        "https://bank.example/press/decision/",
        "https://bank.example/press/speech/",
    ]
    assert "<b>" in parsed.entries[0].summary_html  # sanitized HTML, removed at normalize


def test_posted_link_drops_only_tracking_params() -> None:
    from wanger_trade.config.loader import load_config
    from wanger_trade.domain.urls import clean_link

    from .conftest import ROOT

    policy = url_policy(load_config(ROOT / "config", env={}).pipeline.dedup)
    raw = "https://www.news.example/markets/articles/x1/?at_medium=RSS&at_campaign=rss"
    assert clean_link(raw, policy) == "https://www.news.example/markets/articles/x1/"
    assert clean_link("https://m.ex.com/a?id=7&utm_source=x#top", policy) == (
        "https://m.ex.com/a?id=7#top"
    )
    untouched = "https://www.ex.com/a/?b=2&a=1"
    assert clean_link(untouched, policy) == untouched
