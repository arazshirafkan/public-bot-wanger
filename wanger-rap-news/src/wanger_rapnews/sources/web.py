"""Web pages (Phase 2): the metadata a publisher gives every page — Open Graph, JSON-LD, the
title, the canonical URL, feed links — read with the standard library's HTML parser.

Pure (no I/O). A page is untrusted input: nothing from it is ever passed on as HTML, sizes are
capped, and unknown structures are ignored. ``content`` (the first paragraphs) is AI input
only; it is never published (D-18). A page that says it is not free to read
(``isAccessibleForFree: false``) keeps its metadata only.
"""

from __future__ import annotations

import codecs
import contextlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

from wanger_rapnews.core.text import clean_text

_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?\s*([a-zA-Z0-9_.:-]+)""", re.IGNORECASE)
_HEADER_CHARSET = re.compile(r"charset\s*=\s*\"?([a-zA-Z0-9_.:-]+)", re.IGNORECASE)
_FEED_TYPES = frozenset(
    {"application/rss+xml", "application/atom+xml", "application/rdf+xml", "application/feed+json"}
)
_ARTICLE_TYPES = frozenset(
    {
        "newsarticle",
        "article",
        "blogposting",
        "reportagenewsarticle",
        "analysisnewsarticle",
        "opinionnewsarticle",
        "backgroundnewsarticle",
        "reviewnewsarticle",
        "report",
    }
)
_SKIP = frozenset({"script", "style", "noscript", "template", "svg", "iframe", "object"})
_NOT_BODY = frozenset({"nav", "footer", "aside", "header", "form", "menu"})
_FILE_EXT = re.compile(
    r"\.(?:jpe?g|png|gif|webp|svg|pdf|mp3|mp4|m4a|wav|zip|rar|apk|exe|css|js|xml|rss)$", re.I
)
_MAX_JSONLD_CHARS = 200_000
_MAX_LINKS = 500
_MAX_TEXT = 20_000
_HASHES = re.compile(r"#+")


class LinkPattern:
    """A web source's ``link_pattern`` (D-27): ``*`` is any run of characters, ``#`` a run of
    digits, everything else literal and case-insensitive; it may match anywhere in the link
    (``/news/#`` matches ``…/news/123/title`` but not ``…/news/page/2``).

    Not a regular expression: Python's ``re`` has no time limit, and one nested quantifier
    meeting one crafted link on a site's page could stall every role of the process. Here
    every piece between two ``*`` is literals and possessive digit runs, found left to right
    with no backtracking, so a match costs at most (link length × pattern length)."""

    __slots__ = ("_pieces",)

    def __init__(self, pattern: str) -> None:
        pieces = []
        for piece in _HASHES.sub("#", pattern).split("*"):
            if piece:
                regex = "".join(r"\d++" if ch == "#" else re.escape(ch) for ch in piece)
                pieces.append(re.compile(regex, re.IGNORECASE))
        self._pieces = tuple(pieces)

    def matches(self, link: str) -> bool:
        # The leftmost match of a piece also ends first (its digit runs are possessive), so
        # taking each piece's leftmost match after the previous one is never wrong.
        position = 0
        for piece in self._pieces:
            found = piece.search(link, position)
            if found is None:
                return False
            position = found.end()
        return True


def link_pattern_problem(pattern: str) -> str | None:
    """Why an admin's ``link_pattern`` cannot be used (a short English code), or None."""
    if not pattern.replace("*", ""):
        return "empty"
    if any(ch.isspace() for ch in pattern):
        return "space"
    if re.search(r"#\d", pattern):
        return "digit_after_hash"  # a run of digits is followed by a non-digit: never matches
    return None


@dataclass(frozen=True, slots=True)
class PageMeta:
    url: str  # the URL that was fetched (after redirects)
    canonical: str | None = None
    title: str | None = None
    description: str | None = None
    site_name: str | None = None
    author: str | None = None
    published: datetime | None = None
    language: str | None = None
    paywalled: bool = False
    content: str = ""  # AI input only
    feeds: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    #: from ``<meta name="robots">`` / ``X-Robots-Tag``: 0 = no snippet, None = no limit
    snippet_limit: int | None = None
    og_type: str | None = None
    is_article: bool = False


def decode_html(body: bytes, content_type: str | None) -> str:
    """Bytes → text: the header's charset, a BOM, ``<meta charset>``, else UTF-8."""
    candidates: list[str] = []
    if content_type:
        match = _HEADER_CHARSET.search(content_type)
        if match:
            candidates.append(match.group(1))
    if body.startswith(codecs.BOM_UTF8):
        return body[3:].decode("utf-8", errors="replace")
    if body.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return body.decode("utf-16", errors="replace")
    meta = _CHARSET.search(body[:4096])
    if meta:
        candidates.append(meta.group(1).decode("ascii", errors="ignore"))
    for name in candidates:
        try:
            codec = codecs.lookup(name.strip().lower())
        except LookupError:
            continue
        if codec.name in ("utf-16", "utf-32"):
            continue  # an ASCII-compatible page cannot say this about itself
        return body.decode(codec.name, errors="replace")
    return body.decode("utf-8", errors="replace")


def _date(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        try:
            when = datetime.fromisoformat(text[:10])
        except ValueError:
            return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _name(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        return _name(value.get("name"))
    if isinstance(value, list):
        names = [n for n in (_name(v) for v in value[:5]) if n]
        return "، ".join(names) or None
    return None


def _false(value: Any) -> bool:
    return value is False or (isinstance(value, str) and value.strip().lower() == "false")


def _objects(data: Any, depth: int = 0) -> Iterator[dict[str, Any]]:
    if depth > 6:
        return
    if isinstance(data, list):
        for item in data[:50]:
            yield from _objects(item, depth + 1)
    elif isinstance(data, dict):
        yield data
        graph = data.get("@graph")
        if graph is not None:
            yield from _objects(graph, depth + 1)


def _types(obj: dict[str, Any]) -> set[str]:
    kind = obj.get("@type")
    kinds = kind if isinstance(kind, list) else [kind]
    return {str(k).lower() for k in kinds if isinstance(k, str)}


_VALUED = frozenset({"max-snippet", "max-image-preview", "max-video-preview", "unavailable_after"})


def _snippet_limit(directives: list[str], token: str) -> int | None:
    """``nosnippet`` → 0, ``max-snippet:N`` → N (-1: no limit). The general directives and the
    ones addressed to this bot's token apply ("googlebot: nosnippet" does not)."""
    limit: int | None = None
    for raw in directives:
        for part in raw.split(","):
            item = part.strip().lower()
            name, sep, rest = item.partition(":")
            if sep and name.strip() not in _VALUED:  # "<agent>: <directive>"
                if name.strip() != token.lower():
                    continue
                item = rest.strip()
                name, sep, rest = item.partition(":")
            if item == "nosnippet":
                limit = 0
            elif name.strip() == "max-snippet" and sep:
                try:
                    value = int(rest.strip())
                except ValueError:
                    continue
                if value >= 0:
                    limit = value if limit is None else min(limit, value)
    return limit


class _Parser(HTMLParser):
    def __init__(self, base: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base = base
        self.lang: str | None = None
        self.meta: dict[str, str] = {}
        self.robots: list[str] = []
        self.canonical: str | None = None
        self.feeds: list[str] = []
        self.links: list[str] = []
        self.title_parts: list[str] = []
        self.jsonld: list[str] = []
        self.paragraphs: list[tuple[bool, str]] = []  # (inside <article>/<main>, text)
        self._in_title = False
        self._skip = 0
        self._jsonld: list[str] | None = None
        self._not_body = 0
        self._article = 0
        self._p: list[str] | None = None
        self._text_size = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "html" and a.get("lang"):
            self.lang = a["lang"]
        elif tag == "title":
            self._in_title = True
        elif tag == "meta":
            key = (a.get("property") or a.get("name") or a.get("itemprop") or "").strip().lower()
            content = a.get("content", "").strip()
            if key and content:
                if key == "robots" or key == "wangerrapnewsbot":
                    self.robots.append(content)
                else:
                    self.meta.setdefault(key, content)
        elif tag == "link":
            rel = {r.strip().lower() for r in a.get("rel", "").split()}
            href = a.get("href", "").strip()
            if href and "canonical" in rel and self.canonical is None:
                self.canonical = urljoin(self.base, href)
            if href and "alternate" in rel and a.get("type", "").lower() in _FEED_TYPES:
                self.feeds.append(urljoin(self.base, href))
        elif tag == "script":
            if a.get("type", "").strip().lower() == "application/ld+json":
                self._jsonld = []
            else:
                self._skip += 1
        elif tag in _SKIP:
            self._skip += 1
        elif tag in _NOT_BODY:
            self._not_body += 1
        elif tag in ("article", "main"):
            self._article += 1
        elif tag == "a":
            href = a.get("href", "").strip()
            if href and len(self.links) < _MAX_LINKS:
                self.links.append(urljoin(self.base, href))
        elif tag == "p" and not self._skip and not self._not_body:
            self._p = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        elif tag == "script":
            if self._jsonld is not None:
                self.jsonld.append("".join(self._jsonld)[:_MAX_JSONLD_CHARS])
                self._jsonld = None
            else:
                self._skip = max(0, self._skip - 1)
        elif tag in _SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag in _NOT_BODY:
            self._not_body = max(0, self._not_body - 1)
        elif tag in ("article", "main"):
            self._article = max(0, self._article - 1)
        elif tag == "p" and self._p is not None:
            text = clean_text(" ".join(self._p))
            if text and self._text_size < _MAX_TEXT:
                self._text_size += len(text)
                self.paragraphs.append((self._article > 0, text))
            self._p = None

    def handle_data(self, data: str) -> None:
        if self._jsonld is not None:
            if sum(len(x) for x in self._jsonld) < _MAX_JSONLD_CHARS:
                self._jsonld.append(data)
            return
        if self._in_title:
            self.title_parts.append(data)
        elif self._p is not None and not self._skip:
            self._p.append(data)


def parse_page(
    html_text: str,
    url: str,
    *,
    robots_token: str,
    max_paragraphs: int,
    x_robots_tag: str | None = None,
) -> PageMeta:
    parser = _Parser(url)
    with contextlib.suppress(Exception):  # malformed markup: keep what was read
        parser.feed(html_text)
        parser.close()
    m = parser.meta
    article: dict[str, Any] = {}
    paywalled = False
    for raw in parser.jsonld:
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        for obj in _objects(data):
            kinds = _types(obj)
            if _false(obj.get("isAccessibleForFree")):
                paywalled = True
            for part in obj.get("hasPart", []) if isinstance(obj.get("hasPart"), list) else []:
                if isinstance(part, dict) and _false(part.get("isAccessibleForFree")):
                    paywalled = True
            if kinds & _ARTICLE_TYPES and not article:
                article = obj
    tier = m.get("article:content_tier", "").lower()
    if tier in ("locked", "metered"):
        paywalled = True
    title = (
        _name(article.get("headline"))
        or m.get("og:title")
        or m.get("twitter:title")
        or clean_text(" ".join(parser.title_parts))
        or None
    )
    description = (
        _name(article.get("description"))
        or m.get("og:description")
        or m.get("description")
        or m.get("twitter:description")
    )
    published = (
        _date(article.get("datePublished"))
        or _date(m.get("article:published_time"))
        or _date(m.get("datepublished"))
    )
    language = _name(article.get("inLanguage")) or parser.lang or m.get("og:locale")
    inside = [t for flag, t in parser.paragraphs if flag]
    paragraphs = inside or [t for _, t in parser.paragraphs]
    body = _name(article.get("articleBody")) or "\n\n".join(paragraphs[:max_paragraphs])
    directives = list(parser.robots) + ([x_robots_tag] if x_robots_tag else [])
    og_type = m.get("og:type")
    return PageMeta(
        url=url,
        canonical=parser.canonical or m.get("og:url"),
        title=clean_text(title) if title else None,
        description=clean_text(description) if description else None,
        site_name=_name(m.get("og:site_name")) or _name(article.get("publisher")),
        author=_name(article.get("author")) or m.get("author") or m.get("article:author"),
        published=published,
        language=language.replace("_", "-").split("-")[0].lower()[:8] if language else None,
        paywalled=paywalled,
        content="" if paywalled else clean_text(body),
        feeds=list(dict.fromkeys(parser.feeds)),
        links=list(dict.fromkeys(parser.links)),
        snippet_limit=_snippet_limit(directives, robots_token),
        og_type=og_type,
        is_article=bool(article) or (og_type or "").lower() == "article",
    )


def _host(url: str) -> str | None:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    if not host:
        return None
    host = host.lower()
    return host[4:] if host.startswith("www.") else host


def article_links(
    meta: PageMeta, listing_url: str, pattern: LinkPattern | None, limit: int
) -> list[str]:
    """Links on a listing page that may be articles: same site, http(s), not a file, not the
    listing itself, and matching the source's ``link_pattern`` when it has one."""
    site = _host(listing_url)
    listing = listing_url.split("#", 1)[0].rstrip("/")
    out: list[str] = []
    for link in meta.links:
        clean = link.split("#", 1)[0]
        try:
            parts = urlsplit(clean)
        except ValueError:
            continue
        if parts.scheme not in ("http", "https") or _host(clean) != site:
            continue
        if clean.rstrip("/") == listing or parts.path in ("", "/"):
            continue
        if _FILE_EXT.search(parts.path):
            continue
        if pattern is not None and not pattern.matches(clean):
            continue
        if clean not in out:
            out.append(clean)
        if len(out) >= limit:
            break
    return out
