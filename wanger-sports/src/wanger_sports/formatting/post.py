"""The Phase 1 channel post (spec B5): original title + source + link + hashtags.

Every value from a feed is escaped here; the link is an ``<a>`` only for http(s) URLs.
Phase 2 replaces the original title with the verified Persian summary (C14 templates).
"""

from __future__ import annotations

from collections.abc import Sequence

from wanger_sports.domain.urls import domain_of
from wanger_sports.formatting.telegram_html import esc, link, split_html, utf16_len

MAX_HASHTAGS = 3


def hashtag(tag: str) -> str:
    """``لیگ برتر`` → ``#لیگ_برتر`` (a hashtag cannot hold spaces or ``#``)."""
    clean = "_".join(tag.replace("#", " ").split())
    return f"#{esc(clean)}" if clean else ""


def render_post(
    *, title: str, source_name: str, url: str, hashtags: Sequence[str], limit: int = 4096
) -> str:
    label = domain_of(url) or url
    tags = " ".join(t for t in (hashtag(h) for h in list(hashtags)[:MAX_HASHTAGS]) if t)
    lines = [
        f"📰 <b>{esc(title)}</b>",
        "",
        f"📰 منبع: {esc(source_name)}",
        f"🔗 {link(url, label)}",
    ]
    if tags:
        lines += ["", tags]
    text = "\n".join(lines)
    if utf16_len(text) > limit:  # a 400-character title never gets here; defensive only
        text = split_html(text, limit)[0]
    return text
