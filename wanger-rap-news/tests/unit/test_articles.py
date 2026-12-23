"""Phase 2 article rules (pure): normalization of feed entries and pages, the published excerpt
(D-18), freshness (D-16), and the article review gate."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from wanger_rapnews.channel_settings import DestinationConfig
from wanger_rapnews.config.models import (
    ArticlesConfig,
    DestinationDefaults,
    SourcesConfig,
    UrlPolicyConfig,
)
from wanger_rapnews.enums import ArticleOrigin, Mode
from wanger_rapnews.processing.articles import article_review_reasons, has_stream_numbers
from wanger_rapnews.processing.classify import Classification
from wanger_rapnews.processing.transform import Transformed
from wanger_rapnews.sources.articles import (
    canonical,
    excerpt,
    freshness,
    from_entry,
    from_page,
    policy_of,
)
from wanger_rapnews.sources.feeds import FeedEntry, ParsedFeed
from wanger_rapnews.sources.web import PageMeta

POLICY = policy_of(UrlPolicyConfig())
CFG = ArticlesConfig()
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
FEED = ParsedFeed(title="Rap Feed", link="https://rap.example/", language="fa-IR", entries=[])


def entry(**values: object) -> FeedEntry:
    base: dict[str, object] = {
        "guid": "g-1",
        "link": "https://www.rap.example/news/1?utm_source=rss&id=7",
        "title": "<b>آلبوم تازهٔ</b> یک رپر منتشر شد",
        "summary_html": "<p>این آلبوم <b>ده</b> قطعه دارد.</p>",
        "content_html": "",
        "author": "  نویسنده  ",
        "published": NOW - timedelta(hours=1),
        "tags": ["آلبوم", " ", "رپ"],
    }
    base.update(values)
    return FeedEntry(**base)  # type: ignore[arg-type]


def test_canonical_urls_and_keys() -> None:
    first = canonical("https://www.rap.example/news/1?utm_source=x&id=7#top", POLICY)
    second = canonical("http://rap.example/news/1?id=7&fbclid=abc", POLICY)
    assert first is not None and second is not None
    assert first[0] == "https://rap.example/news/1?id=7"
    assert first[1] == second[1]  # http / https and tracking noise: one article
    assert canonical("javascript:alert(1)", POLICY) is None
    assert canonical(None, POLICY) is None


def test_feed_entry_becomes_plain_text() -> None:
    found = from_entry(entry(), FEED, source_language=None, site_name=None, policy=POLICY, cfg=CFG)
    assert not isinstance(found, str)
    assert found.title == "آلبوم تازهٔ یک رپر منتشر شد"  # no HTML
    assert found.description == "این آلبوم ده قطعه دارد."
    assert found.url == "https://rap.example/news/1?id=7"
    assert found.guid == "g-1" and found.guid_key is not None
    assert found.language == "fa"  # the feed's language
    assert found.site_name == "Rap Feed"
    assert found.tags == ["آلبوم", "رپ"]
    assert found.author == "نویسنده"
    assert found.origin is ArticleOrigin.FEED


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        ({"link": ""}, "no_link"),
        ({"link": "ftp://x"}, "no_link"),
        ({"title": "کوتاه"}, "short_title"),
    ],
)
def test_feed_entry_skipped(values: dict[str, object], reason: str) -> None:
    found = from_entry(
        entry(**values), FEED, source_language=None, site_name=None, policy=POLICY, cfg=CFG
    )
    assert found == reason


def test_feed_entry_without_guid_and_description_like_title() -> None:
    title = "Persian rapper releases a new album"
    found = from_entry(
        entry(guid=None, title=title, summary_html=title),
        ParsedFeed(title=None, link=None, language=None, entries=[]),
        source_language=None,
        site_name="Hip-Hop Wire",
        policy=POLICY,
        cfg=CFG,
    )
    assert not isinstance(found, str)
    assert found.guid == found.url  # the link is the id
    assert found.description == ""  # a description that only repeats the title is dropped
    assert found.language == "en"  # detected from the text
    assert found.site_name == "Hip-Hop Wire"  # the source's own name wins


def test_page_canonical_is_believed_on_the_same_site_only() -> None:
    meta = PageMeta(
        url="https://rap.example/a?utm_medium=x",
        canonical="https://rap.example/news/a",
        title="خبر تازهٔ رپ فارسی امروز",
        description="شرح خبر",
        content="بدنهٔ خبر",
    )
    found = from_page(meta, origin=ArticleOrigin.WEB, policy=POLICY, cfg=CFG)
    assert not isinstance(found, str) and found.url == "https://rap.example/news/a"
    elsewhere = replace(meta, canonical="https://other.example/news/a")
    found = from_page(elsewhere, origin=ArticleOrigin.WEB, policy=POLICY, cfg=CFG)
    assert not isinstance(found, str) and found.url == "https://rap.example/a"
    assert found.site_name == "rap.example"


def test_paywalled_page_keeps_no_body_and_snippet_limit_is_recorded() -> None:
    meta = PageMeta(
        url="https://rap.example/b",
        title="خبر تازهٔ رپ فارسی امروز",
        description="شرح",
        content="بدنهٔ پولی",
        paywalled=True,
        snippet_limit=50,
    )
    found = from_page(meta, origin=ArticleOrigin.MANUAL, policy=POLICY, cfg=CFG)
    assert not isinstance(found, str)
    assert found.content == "" and found.paywalled
    assert found.meta == {"snippet_limit": 50}


def _excerpt(description: str, **kw: object) -> str | None:
    values: dict[str, object] = {
        "title": "عنوان",
        "language": "fa",
        "destination_language": "fa",
        "paywalled": False,
        "snippet_limit": None,
        "cfg": CFG,
    }
    values.update(kw)
    return excerpt(description, **values)  # type: ignore[arg-type]


def test_excerpt_rules() -> None:
    long = " ".join(["واژه"] * 200)
    cut = _excerpt(long)
    assert cut is not None and len(cut) <= CFG.excerpt_max_chars and cut.endswith("…")
    assert not cut[:-1].endswith(" ")  # a word boundary
    assert _excerpt("متن  با   فاصله\nزیاد") == "متن با فاصله زیاد"
    assert _excerpt(long, paywalled=True) is None
    assert _excerpt(long, snippet_limit=0) is None  # nosnippet
    limited = _excerpt(long, snippet_limit=40)
    assert limited is not None and len(limited) <= 40
    assert _excerpt("English text", language="en") is None
    assert _excerpt("English text", language="en", cfg=ArticlesConfig(excerpt_other_languages=True))
    assert _excerpt("عنوان", title="عنوان") is None  # only the title again
    assert _excerpt("   ") is None


def test_freshness() -> None:
    cfg = SourcesConfig()
    assert freshness(None, NOW, cfg) == (None, None)
    recent = NOW - timedelta(hours=2)
    assert freshness(recent, NOW, cfg) == (recent, None)
    old = NOW - timedelta(hours=cfg.max_age_hours + 1)
    assert freshness(old, NOW, cfg) == (old, "too_old")
    future = NOW + timedelta(minutes=cfg.max_future_skew_minutes + 5)
    assert freshness(future, NOW, cfg) == (None, None)  # a date in the future is not believed
    near = NOW + timedelta(minutes=5)
    assert freshness(near, NOW, cfg) == (near, None)


def test_stream_numbers_need_the_category_and_a_digit() -> None:
    streaming = Classification(categories={"streaming": ["استریم*"]})
    assert has_stream_numbers(streaming, "۲ میلیون بار استریم شد")
    assert has_stream_numbers(streaming, "2 million streams")
    assert not has_stream_numbers(streaming, "بیش از دو میلیون بار")  # no digit to check
    assert not has_stream_numbers(Classification(), "آلبوم ۱۲ قطعه دارد")


def test_article_review_gate() -> None:
    destination = DestinationConfig.defaults(
        DestinationDefaults(auto_publish=False, minimum_confidence=80)
    )
    transformed = Transformed(mode_used=Mode.SUMMARIZE, scores={"confidence": 50, "importance": 0})
    reasons = article_review_reasons(
        manual=False,
        require_review=True,
        destination=destination,
        sensitive={"legal": ["arrest*"]},
        transformed=transformed,
        extra=["stream_numbers", "stream_numbers"],
    )
    assert reasons == [
        "sensitive:legal",
        "require_review",
        "stream_numbers",
        "below_confidence",
        "auto_publish_off",
    ]
    manual = article_review_reasons(
        manual=True,
        require_review=False,
        destination=destination,
        sensitive={"legal": ["arrest*"]},
        transformed=transformed,
    )
    assert manual == ["sensitive:legal"]  # an admin's /publish skips the gates, never safety
