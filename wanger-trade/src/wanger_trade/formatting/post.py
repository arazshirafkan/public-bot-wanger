"""The Phase 1 channel post: the original headline with its assets, time, status and source.

Every value from a feed is escaped; the link is an ``<a>`` only for http(s) URLs. The last line
(news, not advice), the source and its link are never cut: only the headline gives way.
Phase 2 replaces the original headline with the checked Persian text and adds the summary and the
"actual | forecast | previous" line.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from zoneinfo import ZoneInfo

from wanger_trade.domain.text import to_persian_digits
from wanger_trade.formatting.telegram_html import esc, link, utf16_len

MAX_HASHTAGS = 3
#: fixed text, never written or translated by an AI
DISCLAIMER = "ℹ️ فقط خبر است، نه توصیهٔ مالی."
STATUS_OFFICIAL = "رسمی"
STATUS_EARLY = "گزارش اولیه"
DEFAULT_ICON = "📰"


def hashtag(tag: str) -> str:
    """``بیت کوین`` → ``#بیت_کوین`` (a hashtag cannot hold spaces or ``#``)."""
    clean = "_".join(tag.replace("#", " ").split())
    return f"#{esc(clean)}" if clean else ""


def local_time(when: datetime, tz: ZoneInfo) -> str:
    return to_persian_digits(when.astimezone(tz).strftime("%H:%M")) + " تهران"


def render_post(
    *,
    icon: str,
    title: str,
    assets: Sequence[str],
    when: datetime,
    dated: bool,
    official: bool,
    source_name: str,
    url: str,
    hashtags: Sequence[str],
    tz: ZoneInfo,
    limit: int = 4096,
) -> str:
    """``dated=False``: the source gave no time, so the time we saw the item is named as such."""
    tail: list[str] = []
    if assets:
        tail.append(f"🏷 دارایی: {esc(', '.join(assets))}")
    tail += [
        f"🕒 {'زمان' if dated else 'زمان دریافت'}: {local_time(when, tz)}",
        f"📌 وضعیت: {STATUS_OFFICIAL if official else STATUS_EARLY}",
        f"🔗 منبع: {link(url, source_name)}",
    ]
    tags = " ".join(t for t in (hashtag(h) for h in list(hashtags)[:MAX_HASHTAGS]) if t)
    if tags:
        tail.append(tags)
    end = "\n".join(tail) + f"\n\n{DISCLAIMER}"

    def build(headline: str) -> str:
        return f"{icon or DEFAULT_ICON} <b>{esc(headline)}</b>\n\n{end}"

    text = build(title)
    while utf16_len(text) > limit and len(title) > 1:
        over = utf16_len(text) - limit
        title = title[: max(1, len(title) - max(1, over // 5) - 1)].rstrip()
        text = build(title + "…")
    return text
