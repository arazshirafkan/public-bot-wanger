"""The Phase 1 channel post: the source's own title + facts the source states + source + link.

Every value from a feed is escaped here; the link is an ``<a>`` only for http(s) URLs. The source
line and the link are never dropped: only the title is shortened. Phase 2 adds the verified
summary and one template per language; the Phase 1 labels are Persian (the owner's test channel).
"""

from __future__ import annotations

from collections.abc import Sequence

from wanger_gaming.domain.enums import EventType
from wanger_gaming.domain.text import truncate
from wanger_gaming.domain.urls import domain_of
from wanger_gaming.formatting.telegram_html import esc, link, utf16_len

MAX_HASHTAGS = 3
MAX_PLATFORMS = 6
DEFAULT_ICON = "🎮"
ICONS: dict[EventType, str] = {
    EventType.RELEASE_DATE: "📅",
    EventType.DELAY: "⏳",
    EventType.UPDATE_PATCH: "🔧",
    EventType.FREE_GAME: "🎁",
    EventType.STUDIO_BUSINESS: "🏢",
    EventType.ACQUISITION: "🏢",
    EventType.LAYOFFS: "🏢",
    EventType.RUMOR_LEAK: "🕵️",
}


def hashtag(tag: str) -> str:
    """``Red Dead`` → ``#Red_Dead`` (a hashtag cannot hold spaces or ``#``)."""
    clean = "_".join(tag.replace("#", " ").split())
    return f"#{esc(clean)}" if clean else ""


def status_label(event_type: EventType, official: bool) -> str:
    if event_type is EventType.RUMOR_LEAK:  # even from an official source: never upgraded
        return "شایعه"
    return "رسمی" if official else "گزارش"


def render_post(
    *,
    title: str,
    source_name: str,
    url: str,
    event_type: EventType = EventType.OTHER,
    official: bool = False,
    platforms: Sequence[str] = (),
    hashtags: Sequence[str] = (),
    limit: int = 4096,
) -> str:
    icon = ICONS.get(event_type, DEFAULT_ICON)
    tail = [""]
    if platforms:
        tail.append(f"🕹 پلتفرم: {esc(', '.join(list(platforms)[:MAX_PLATFORMS]))}")
    tail += [
        f"📌 وضعیت: {status_label(event_type, official)}",
        f"📰 منبع: {esc(source_name)}",
        f"🔗 {link(url, domain_of(url) or url)}",
    ]
    tags = " ".join(t for t in (hashtag(h) for h in list(hashtags)[:MAX_HASHTAGS]) if t)
    if tags:
        tail += ["", tags]
    rest = "\n".join(tail)

    def text(shown: str) -> str:
        return f"{icon} <b>{esc(shown)}</b>\n{rest}"

    size = len(title)
    while utf16_len(text(title)) > limit and size > 1:
        size = size * 3 // 4
        title = truncate(title, size)
    return text(title)
