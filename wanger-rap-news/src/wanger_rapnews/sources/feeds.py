# Based on wanger-news/src/wanger_news/adapters/feeds/parser.py (docs/DECISIONS.md D-01).
# Differences: no image references (this bot publishes the article link; Telegram's own link
# preview shows the article's image), and plain dataclasses of this bot.
"""RSS / Atom / RDF parsing with feedparser. Feed content is untrusted input."""

from __future__ import annotations

import calendar
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import feedparser


class FeedParseError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class FeedEntry:
    guid: str | None
    link: str | None
    title: str
    summary_html: str
    content_html: str
    author: str | None
    published: datetime | None
    tags: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ParsedFeed:
    title: str
    link: str | None
    language: str | None
    entries: list[FeedEntry]
    warning: str | None = None


def _when(entry: Any) -> datetime | None:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        value = entry.get(key)
        if isinstance(value, time.struct_time):
            try:
                return datetime.fromtimestamp(calendar.timegm(value), tz=UTC)
            except (OverflowError, ValueError, OSError):
                return None
    return None


def parse_feed(
    body: bytes, base_url: str, max_entries: int, content_type: str | None = None
) -> ParsedFeed:
    if not body.strip():
        raise FeedParseError("empty response")
    headers = {"content-location": base_url}
    if content_type:
        headers["content-type"] = content_type
    parsed = feedparser.parse(
        body,
        response_headers=headers,
        sanitize_html=True,
        resolve_relative_uris=True,
    )
    warning = None
    if parsed.get("bozo"):
        warning = f"{type(parsed.get('bozo_exception')).__name__}: {parsed.get('bozo_exception')}"
        warning = warning[:300]
    if not parsed.get("version") and not parsed.entries:
        raise FeedParseError(warning or "not an RSS/Atom feed")
    entries: list[FeedEntry] = []
    for entry in parsed.entries[:max_entries]:
        content = entry.get("content") or []
        content_html = " ".join(str(c.get("value", "")) for c in content if isinstance(c, dict))
        entries.append(
            FeedEntry(
                guid=(str(entry.get("id")) if entry.get("id") else None),
                link=(str(entry.get("link")) if entry.get("link") else None),
                title=str(entry.get("title", "")),
                summary_html=str(entry.get("summary", "")),
                content_html=content_html,
                author=(str(entry.get("author")) if entry.get("author") else None),
                published=_when(entry),
                tags=[str(t.get("term")) for t in entry.get("tags", []) or [] if t.get("term")],
            )
        )
    feed = parsed.get("feed", {})
    language = feed.get("language")
    return ParsedFeed(
        title=str(feed.get("title", "")),
        link=(str(feed.get("link")) if feed.get("link") else None),
        language=str(language)[:2].lower() if language else None,
        entries=entries,
        warning=warning,
    )
