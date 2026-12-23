"""Article normalization (pure): a feed entry or a fetched page → the values of one ``articles``
row, and the limited verbatim excerpt that may be published (D-18).

Everything here is untrusted input made safe: HTML becomes plain text, sizes are capped, URLs
are canonical (tracking parameters removed), and a page's own ``canonical`` link is believed
only on the same site (another site's URL would make two articles collide).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from wanger_rapnews.config.models import ArticlesConfig, SourcesConfig, UrlPolicyConfig
from wanger_rapnews.core.text import clean_text, html_to_text, truncate
from wanger_rapnews.enums import ArticleOrigin
from wanger_rapnews.processing.language import detect_language
from wanger_rapnews.sources.feeds import FeedEntry, ParsedFeed
from wanger_rapnews.sources.urls import UrlPolicy, normalize_url, url_key
from wanger_rapnews.sources.web import PageMeta

_MAX_TAGS = 10


def policy_of(cfg: UrlPolicyConfig) -> UrlPolicy:
    return UrlPolicy(
        tracking_params=frozenset(p.lower() for p in cfg.tracking_params),
        tracking_prefixes=tuple(p.lower() for p in cfg.tracking_prefixes),
        strip_host_prefixes=tuple(cfg.strip_host_prefixes),
    )


def hash_key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical(raw: str | None, policy: UrlPolicy) -> tuple[str, str] | None:
    """(canonical URL, its key) — the key is the same for http:// and https:// copies."""
    if not raw:
        return None
    url = normalize_url(raw, policy)
    if url is None:
        return None
    return url, hash_key(url_key(url))


def site_of(url: str) -> str | None:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    if not host:
        return None
    host = host.lower()
    return host[4:] if host.startswith("www.") else host


@dataclass(frozen=True, slots=True)
class Candidate:
    origin: ArticleOrigin
    guid: str | None
    url: str
    url_key: str
    title: str
    description: str
    content: str
    author: str | None
    source_date: datetime | None
    language: str | None
    tags: list[str] = field(default_factory=list)
    paywalled: bool = False
    site_name: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def guid_key(self) -> str | None:
        return hash_key(self.guid) if self.guid else None

    def row(self) -> dict[str, Any]:
        """The ``articles`` columns this candidate fills (the caller adds status and times)."""
        return {
            "origin": self.origin.value,
            "guid": self.guid[:512] if self.guid else None,
            "guid_key": self.guid_key,
            "url": self.url[:2048],
            "url_key": self.url_key,
            "site_name": self.site_name[:200] if self.site_name else None,
            "title": self.title,
            "description": self.description,
            "content": self.content,
            "author": self.author[:200] if self.author else None,
            "source_date": self.source_date,
            "language": self.language,
            "tags": self.tags,
            "paywalled": self.paywalled,
            "meta": self.meta or None,
        }


def _title(raw: str, cfg: ArticlesConfig) -> str:
    return truncate(clean_text(html_to_text(raw)).replace("\n", " "), cfg.title_max_chars)


def _language(*candidates: str | None, text: str) -> str | None:
    for value in candidates:
        if value:
            return value.replace("_", "-").split("-")[0].lower()[:8] or None
    return detect_language(text) if text.strip() else None


def from_entry(
    entry: FeedEntry,
    feed: ParsedFeed,
    *,
    source_language: str | None,
    site_name: str | None,
    policy: UrlPolicy,
    cfg: ArticlesConfig,
) -> Candidate | str:
    """A feed entry, or the reason it is skipped (no link, no title)."""
    found = canonical(entry.link, policy)
    if found is None:
        return "no_link"
    url, key = found
    title = _title(entry.title, cfg)
    if len(title) < cfg.min_title_chars:
        return "short_title"
    description = truncate(html_to_text(entry.summary_html), cfg.description_max_chars)
    if description.replace("\n", " ").strip() == title:
        description = ""
    content = truncate(html_to_text(entry.content_html), cfg.content_max_chars)
    tags = [clean_text(t)[:50] for t in entry.tags if t and t.strip()][:_MAX_TAGS]
    return Candidate(
        origin=ArticleOrigin.FEED,
        guid=(entry.guid or url).strip()[:512],
        url=url,
        url_key=key,
        title=title,
        description=description,
        content=content,
        author=clean_text(entry.author)[:200] if entry.author else None,
        source_date=entry.published,
        language=_language(source_language, feed.language, text=f"{title}\n{description}"),
        tags=tags,
        site_name=site_name or (clean_text(feed.title)[:200] if feed.title else None),
    )


def from_page(
    meta: PageMeta,
    *,
    origin: ArticleOrigin,
    policy: UrlPolicy,
    cfg: ArticlesConfig,
    source_language: str | None = None,
    site_name: str | None = None,
) -> Candidate | str:
    """A fetched page (a web source's article, or an admin's /publish <url>)."""
    found = canonical(meta.url, policy)
    if found is None:
        return "no_link"
    if meta.canonical:
        better = canonical(meta.canonical, policy)
        if better is not None and site_of(better[0]) == site_of(found[0]):
            found = better
    url, key = found
    title = _title(meta.title or "", cfg)
    if len(title) < cfg.min_title_chars:
        return "short_title"
    description = truncate(meta.description or "", cfg.description_max_chars)
    if description.replace("\n", " ").strip() == title:
        description = ""
    content = "" if meta.paywalled else truncate(meta.content, cfg.content_max_chars)
    extra: dict[str, Any] = {}
    if meta.snippet_limit is not None:
        extra["snippet_limit"] = meta.snippet_limit
    return Candidate(
        origin=origin,
        guid=url,
        url=url,
        url_key=key,
        title=title,
        description=description,
        content=content,
        author=clean_text(meta.author)[:200] if meta.author else None,
        source_date=meta.published,
        language=_language(source_language, meta.language, text=f"{title}\n{description}"),
        paywalled=meta.paywalled,
        site_name=site_name or meta.site_name or site_of(url),
        meta=extra,
    )


def excerpt(
    description: str,
    *,
    title: str,
    language: str | None,
    destination_language: str,
    paywalled: bool,
    snippet_limit: int | None,
    cfg: ArticlesConfig,
) -> str | None:
    """The verbatim quote that is published: from the source's own description only, at most
    ``excerpt_max_chars`` (and the page's max-snippet), cut at a word boundary. None for a
    paywalled page, a ``nosnippet`` page, or another language than the channel's (unless
    ``excerpt_other_languages``)."""
    limit = cfg.excerpt_max_chars
    if snippet_limit is not None:
        limit = min(limit, snippet_limit)
    if paywalled or limit <= 0 or not description.strip():
        return None
    if language != destination_language and not cfg.excerpt_other_languages:
        return None
    text = " ".join(description.split())
    if text == " ".join(title.split()):
        return None
    return truncate(text, limit)


def freshness(
    source_date: datetime | None, now: datetime, cfg: SourcesConfig
) -> tuple[datetime | None, str | None]:
    """(the date to store, the reason it is too old) — a date further in the future than the
    allowed skew is not believed (stored as None)."""
    if source_date is None:
        return None, None
    if source_date > now + timedelta(minutes=cfg.max_future_skew_minutes):
        return None, None
    if source_date < now - timedelta(hours=cfg.max_age_hours):
        return source_date, "too_old"
    return source_date, None
