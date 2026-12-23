"""Phase 2 parsing of untrusted feeds and pages (pure): feedparser entries, page metadata
(Open Graph, JSON-LD, paywall, robots meta), listing links, charset decoding."""

from __future__ import annotations

import time
from datetime import UTC, datetime

import pytest

from wanger_rapnews.sources.feeds import FeedParseError, parse_feed
from wanger_rapnews.sources.web import (
    LinkPattern,
    article_links,
    decode_html,
    link_pattern_problem,
    parse_page,
)

RSS = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel>
<title>رپ‌نیوز</title><link>https://rap.example/</link><language>fa-IR</language>
<item>
  <title>آلبوم تازهٔ یک رپر منتشر شد</title>
  <link>https://rap.example/news/1?utm_source=rss</link>
  <guid isPermaLink="false">rap-1</guid>
  <description><![CDATA[<p>این آلبوم <b>۱۲ قطعه</b> دارد.</p><script>alert(1)</script>]]></description>
  <pubDate>Mon, 21 Dec 2026 08:30:00 +0330</pubDate>
  <category>آلبوم</category>
</item>
<item><title>بدون لینک</title></item>
</channel></rss>"""

ATOM = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Hip-Hop Wire</title>
<entry><title>Persian rapper drops a mixtape</title><id>tag:hh,2026:1</id>
<link href="/2026/12/mixtape"/><updated>2026-12-21T05:00:00Z</updated>
<summary>A new mixtape from Tehran.</summary>
<content type="html">&lt;p&gt;Full text &lt;a href="/x"&gt;here&lt;/a&gt;&lt;/p&gt;</content>
</entry></feed>"""


def test_rss_entries() -> None:
    feed = parse_feed(RSS.encode(), "https://rap.example/feed", 50, "application/rss+xml")
    assert feed.title == "رپ‌نیوز"
    assert feed.language == "fa"
    assert len(feed.entries) == 2
    first = feed.entries[0]
    assert first.guid == "rap-1"
    assert first.link == "https://rap.example/news/1?utm_source=rss"
    assert first.published == datetime(2026, 12, 21, 5, 0, tzinfo=UTC)
    assert "script" not in first.summary_html  # sanitized by feedparser
    assert first.tags == ["آلبوم"]
    assert feed.entries[1].link is None


def test_atom_relative_links_resolve() -> None:
    feed = parse_feed(ATOM.encode(), "https://hh.example/feed.atom", 50)
    entry = feed.entries[0]
    assert entry.link == "https://hh.example/2026/12/mixtape"
    assert entry.published == datetime(2026, 12, 21, 5, 0, tzinfo=UTC)
    assert "Full text" in entry.content_html


def test_max_entries_and_bad_input() -> None:
    assert len(parse_feed(RSS.encode(), "https://rap.example/feed", 1).entries) == 1
    with pytest.raises(FeedParseError):
        parse_feed(b"   ", "https://rap.example/feed", 50)
    with pytest.raises(FeedParseError):
        parse_feed(b"<html><body>not a feed</body></html>", "https://rap.example/", 50)


def test_xml_entities_are_not_expanded_from_outside() -> None:
    xxe = b"""<?xml version="1.0"?>
<!DOCTYPE rss [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
<rss version="2.0"><channel><title>t</title>
<item><title>&xxe;</title><link>https://rap.example/a</link></item></channel></rss>"""
    feed = parse_feed(xxe, "https://rap.example/feed", 50)
    assert all("root:" not in e.title for e in feed.entries)


PAGE = """<!doctype html><html lang="fa-IR"><head>
<meta charset="utf-8"><title>عنوان صفحه | سایت</title>
<meta property="og:title" content="عنوان خبر از og">
<meta property="og:description" content="توضیح کوتاه خبر.">
<meta property="og:site_name" content="سایت رپ">
<meta property="og:type" content="article">
<meta property="article:published_time" content="2026-12-20T18:00:00+03:30">
<link rel="canonical" href="/news/42">
<link rel="alternate" type="application/rss+xml" href="/feed/">
<script type="application/ld+json">
{"@context":"https://schema.org","@graph":[{"@type":"WebSite","name":"x"},
 {"@type":"NewsArticle","headline":"تیتر JSON-LD","author":{"@type":"Person","name":"نویسنده"},
  "datePublished":"2026-12-20T15:00:00Z","publisher":{"name":"ناشر"}}]}
</script>
<script>var tracking = "<p>not text</p>";</script>
</head><body>
<nav><p>منوی سایت</p></nav>
<article><p>پاراگراف اول خبر.</p><p>پاراگراف دوم.</p></article>
<footer><p>کپی‌رایت</p></footer>
<a href="/news/43">بعدی</a><a href="https://other.example/x">بیرونی</a>
<a href="/news/42#comments">همین</a><a href="/img/a.jpg">عکس</a>
</body></html>"""


def test_page_metadata() -> None:
    meta = parse_page(
        PAGE,
        "https://www.rap.example/news/42?ref=home",
        robots_token="WangerRapNewsBot",
        max_paragraphs=8,
    )
    assert meta.title == "تیتر JSON-LD"  # JSON-LD headline first
    assert meta.description == "توضیح کوتاه خبر."
    assert meta.site_name == "سایت رپ"
    assert meta.author == "نویسنده"
    assert meta.published == datetime(2026, 12, 20, 15, 0, tzinfo=UTC)
    assert meta.language == "fa"
    assert meta.canonical == "https://www.rap.example/news/42"
    assert meta.feeds == ["https://www.rap.example/feed/"]
    assert meta.content == "پاراگراف اول خبر.\n\nپاراگراف دوم."  # article only, no nav/footer
    assert "not text" not in meta.content
    assert meta.is_article and not meta.paywalled
    assert meta.snippet_limit is None


def test_paywalled_page_keeps_metadata_only() -> None:
    page = """<html><head><meta property="og:title" content="خبر ویژه مشترکان">
<script type="application/ld+json">{"@type":"NewsArticle","headline":"خبر ویژه",
"isAccessibleForFree":"False","articleBody":"متن کامل پولی"}</script></head>
<body><article><p>متن کامل پولی</p></article></body></html>"""
    meta = parse_page(
        page, "https://paid.example/a", robots_token="WangerRapNewsBot", max_paragraphs=8
    )
    assert meta.paywalled
    assert meta.content == ""
    assert meta.title == "خبر ویژه"


def test_has_part_paywall_and_content_tier() -> None:
    part = """<script type="application/ld+json">{"@type":"Article","headline":"h",
"hasPart":[{"@type":"WebPageElement","isAccessibleForFree":false}]}</script>"""
    assert parse_page(part, "https://p.example/a", robots_token="X", max_paragraphs=8).paywalled
    tier = '<meta property="article:content_tier" content="locked"><title>t</title>'
    assert parse_page(tier, "https://p.example/a", robots_token="X", max_paragraphs=8).paywalled


@pytest.mark.parametrize(
    ("meta_tag", "header", "expected"),
    [
        ('<meta name="robots" content="index, nosnippet">', None, 0),
        ('<meta name="robots" content="max-snippet:50">', None, 50),
        ('<meta name="robots" content="max-snippet:-1">', None, None),
        ('<meta name="WangerRapNewsBot" content="nosnippet">', None, 0),
        ("", "googlebot: nosnippet", None),  # not addressed to this bot
        ("", "wangerrapnewsbot: max-snippet:20", 20),
        ("", "noarchive, max-snippet:10", 10),
    ],
)
def test_snippet_directives(meta_tag: str, header: str | None, expected: int | None) -> None:
    page = f"<html><head>{meta_tag}<title>t</title></head></html>"
    meta = parse_page(
        page,
        "https://r.example/a",
        robots_token="WangerRapNewsBot",
        max_paragraphs=8,
        x_robots_tag=header,
    )
    assert meta.snippet_limit == expected


def test_listing_links() -> None:
    meta = parse_page(PAGE, "https://rap.example/news/", robots_token="X", max_paragraphs=8)
    links = article_links(meta, "https://rap.example/news/", None, 10)
    assert links == ["https://rap.example/news/43", "https://rap.example/news/42"]
    only_43 = article_links(meta, "https://rap.example/news/", LinkPattern("/NEWS/43"), 10)
    assert only_43 == ["https://rap.example/news/43"]
    assert len(article_links(meta, "https://rap.example/news/", None, 1)) == 1


@pytest.mark.parametrize(
    ("pattern", "link", "matches"),
    [
        ("/news/", "https://rap.example/news/42-title", True),
        ("/news/", "https://rap.example/blog/42", False),
        ("/news/#", "https://rap.example/news/123/title", True),
        ("/news/#", "https://rap.example/news/page/2", False),
        ("/news/#/", "https://rap.example/news/123", False),
        ("/20#/*/rap-", "https://rap.example/2026/12/rap-news", True),
        ("/20#/*/rap-", "https://rap.example/rap-2026/12/", False),
        ("*news*", "https://rap.example/a/news", True),
        ("a#b", "https://x.example/a12b", True),
        ("a#b", "https://x.example/ab", False),  # a digit run has at least one digit
        ("/Новости/", "https://рэп.example/новости/1", True),  # case-insensitive, any script
        ("a.b", "https://x.example/aXb", False),  # "." is a plain dot, not "any character"
        ("(a+)+$", "https://x.example/(a+)+$", True),  # brackets too: never a regex
    ],
)
def test_link_pattern(pattern: str, link: str, matches: bool) -> None:
    assert link_pattern_problem(pattern) is None
    assert LinkPattern(pattern).matches(link) is matches


def test_link_pattern_takes_no_time_on_a_crafted_link() -> None:
    # Patterns that would backtrack for ever as regular expressions, against long links that
    # almost match: here each piece is found once, left to right.
    started = time.perf_counter()
    for pattern in ("*a*a*a*a*a*a*a*a*a*a*b", "#a#a#a#a#a#a#a#b", "a" * 300):
        link = "https://x.example/" + "1a" * 1000
        assert LinkPattern(pattern).matches(link) is False
    assert time.perf_counter() - started < 1


@pytest.mark.parametrize(
    ("pattern", "problem"),
    [("***", "empty"), ("/news/ x", "space"), ("/news/#5", "digit_after_hash")],
)
def test_link_pattern_problems(pattern: str, problem: str) -> None:
    assert link_pattern_problem(pattern) == problem


def test_broken_markup_and_json_are_survived() -> None:
    page = '<html><head><script type="application/ld+json">{broken</script><title>ok</title><p>متن'
    meta = parse_page(page, "https://r.example/a", robots_token="X", max_paragraphs=8)
    assert meta.title == "ok"


@pytest.mark.parametrize(
    ("body", "content_type", "expected"),
    [
        ("سلام".encode(), "text/html; charset=utf-8", "سلام"),
        ("سلام".encode("cp1256"), "text/html; charset=windows-1256", "سلام"),
        (b'<meta charset="windows-1256">' + "سلام".encode("cp1256"), "text/html", "سلام"),
        (b"\xef\xbb\xbf" + "سلام".encode(), None, "سلام"),
        ("سلام".encode(), "text/html; charset=bogus-charset", "سلام"),
    ],
)
def test_decode_html(body: bytes, content_type: str | None, expected: str) -> None:
    assert expected in decode_html(body, content_type)
