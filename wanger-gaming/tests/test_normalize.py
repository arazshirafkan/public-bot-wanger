"""NORMALIZE: canonical URLs, HTML cleanup, UTC times, the article draft."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from wanger_gaming.adapters.feeds.parser import parse_feed
from wanger_gaming.config.models import DedupConfig, IngestConfig
from wanger_gaming.domain.article import Rejected, check_draft
from wanger_gaming.domain.feed import RawEntry
from wanger_gaming.domain.normalize import entry_to_draft, title_key, url_policy
from wanger_gaming.domain.text import html_to_text
from wanger_gaming.domain.urls import normalize_url, url_key

from .conftest import NOW, feed, make_config, rss, source

POLICY = url_policy(make_config().pipeline.dedup)


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        (
            "https://www.eurogamer.net/fable-delayed?utm_source=rss&utm_medium=x&utm_campaign=y",
            "https://eurogamer.net/fable-delayed",
        ),
        ("HTTPS://Example.COM:443/a//b/?b=2&a=1#frag", "https://example.com/a/b?a=1&b=2"),
        (
            "http://m.games.example/news/story?id=5&fbclid=zzz",
            "http://games.example/news/story?id=5",
        ),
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
    text = html_to_text("<p>Fable <b>delayed</b> &amp; renamed.</p><script>alert(1)</script>")
    assert text == "Fable delayed & renamed."


def test_entry_to_draft_from_a_real_shaped_feed() -> None:
    config = make_config()
    parsed = parse_feed(feed("games.xml"), "https://games.example/rss", 50)
    src = source("test-games", "https://games.example/rss")
    draft = entry_to_draft(
        parsed.entries[0], src, NOW, config.pipeline.ingest, config.pipeline.dedup, POLICY
    )
    assert draft.canonical_url == "https://games.example/news/silksong-dlc"
    assert draft.url_key == "games.example/news/silksong-dlc"
    assert "<" not in draft.description_original and "alert" not in draft.description_original
    assert draft.published_at == datetime(2026, 12, 18, 11, 0, tzinfo=UTC)
    assert draft.image_url == "https://img.games.example/silksong.jpg"  # stored, never posted
    assert draft.tags == ["PC"] and draft.language == "en"
    assert draft.title_key == "hollow knight silksong gets free dlc steelslayer in 2027"
    assert draft.content_hash and draft.content_hash.startswith("sha256:")


def test_times_are_converted_to_utc() -> None:
    body = rss([{"title": "Studio opens a new office", "link": "https://x.example/1"}]).replace(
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
        "A game from the future",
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
    assert title_key("Watch: Fable and Halo #Xbox https://t.co/x") == "watch fable and halo"


def test_malformed_but_usable_feed_is_parsed() -> None:
    parsed = parse_feed(feed("broken.xml"), "https://delta.example/rss", 50, "application/rss+xml")
    assert parsed.entries and parsed.warning


@pytest.mark.parametrize("body", [b"", b"   ", feed("not_a_feed.html")])
def test_not_a_feed_raises(body: bytes) -> None:
    from wanger_gaming.adapters.feeds.parser import FeedParseError

    with pytest.raises(FeedParseError):
        parse_feed(body, "https://x.example/rss", 50, "text/html")


def test_atom_feed() -> None:
    parsed = parse_feed(feed("atom.xml"), "https://platform.example/atom", 50)
    assert [e.link for e in parsed.entries] == [
        "https://platform.example/blog/gt8/",
        "https://platform.example/blog/system-update/",
    ]
    assert "<b>" in parsed.entries[0].summary_html  # sanitized HTML, removed at normalize


def test_posted_link_drops_only_tracking_params() -> None:
    from wanger_gaming.config.loader import load_config
    from wanger_gaming.domain.urls import clean_link

    from .conftest import ROOT

    policy = url_policy(load_config(ROOT / "config", env={}).pipeline.dedup)
    raw = "https://www.eurogamer.net/articles/x1/?utm_medium=RSS&utm_campaign=rss"
    assert clean_link(raw, policy) == "https://www.eurogamer.net/articles/x1/"
    assert clean_link("https://m.ex.com/a?id=7&utm_source=x#top", policy) == (
        "https://m.ex.com/a?id=7#top"
    )
    untouched = "https://www.ex.com/a/?b=2&a=1"
    assert clean_link(untouched, policy) == untouched
