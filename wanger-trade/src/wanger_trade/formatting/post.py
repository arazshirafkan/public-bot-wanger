"""The channel post: headline, summary, assets, figures, time, status and source.

Every value from a feed or the AI is escaped; the link is an ``<a>`` only for http(s) URLs. The
last line (news, not advice), the source and its link are never cut: the summary gives way first,
then the headline. Without an AI there is no summary and the headline is the original one.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from zoneinfo import ZoneInfo

from wanger_trade.domain.text import to_persian_digits, truncate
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


FIGURES_FA = (("actual", "واقعی"), ("forecast", "پیش‌بینی"), ("previous", "قبلی"))


def figures_line(figures: Mapping[str, str]) -> str | None:
    """``📊 واقعی: … | پیش‌بینی: … | قبلی: …`` with only the parts the source states."""
    if not figures.get("actual"):
        return None
    parts = [f"{name}: {esc(figures[key])}" for key, name in FIGURES_FA if figures.get(key)]
    return "📊 " + " | ".join(parts)


def paragraphs(text: str) -> str:
    parts = [p.strip() for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]
    return "\n\n".join(esc(p) for p in parts)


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
    summary: str = "",
    figures: Mapping[str, str] | None = None,
    limit: int = 4096,
) -> str:
    """``dated=False``: the source gave no time, so the time we saw the item is named as such."""
    tail: list[str] = []
    if assets:
        tail.append(f"🏷 دارایی: {esc(', '.join(assets))}")
    data = figures_line(figures or {})
    if data:
        tail.append(data)
    tail += [
        f"🕒 {'زمان' if dated else 'زمان دریافت'}: {local_time(when, tz)}",
        f"📌 وضعیت: {STATUS_OFFICIAL if official else STATUS_EARLY}",
        f"🔗 منبع: {link(url, source_name)}",
    ]
    tags = " ".join(t for t in (hashtag(h) for h in list(hashtags)[:MAX_HASHTAGS]) if t)
    if tags:
        tail.append(tags)
    end = "\n".join(tail) + f"\n\n{DISCLAIMER}"

    def build(headline: str, body: str) -> str:
        blocks = [f"{icon or DEFAULT_ICON} <b>{esc(headline)}</b>", paragraphs(body), end]
        return "\n\n".join(b for b in blocks if b)

    text = build(title, summary)
    while utf16_len(text) > limit and len(summary) > 40:
        summary = truncate(summary, int(len(summary) * 0.8))
        text = build(title, summary)
    while utf16_len(text) > limit and len(title) > 1:
        over = utf16_len(text) - limit
        title = title[: max(1, len(title) - max(1, over // 5) - 1)].rstrip()
        text = build(title + "…", summary)
    return text
