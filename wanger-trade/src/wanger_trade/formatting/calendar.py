"""«📅 رویدادهای امروز»: the day's official releases, in Tehran time. Fixed wording, no AI."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from zoneinfo import ZoneInfo

from wanger_trade.domain.calendar import CalendarEvent, date_fa
from wanger_trade.domain.text import to_persian_digits
from wanger_trade.formatting.post import DISCLAIMER
from wanger_trade.formatting.telegram_html import esc, link

TITLE = "📅 <b>رویدادهای امروز</b>"
TAG = "#تقویم_اقتصادی"
NO_TIME = "بدون ساعت"


def flag(country: str) -> str:
    return "".join(chr(0x1F1E6 + ord(letter) - ord("A")) for letter in country)


def event_line(event: CalendarEvent, tz: ZoneInfo) -> str:
    clock = NO_TIME
    if event.starts_at is not None:
        clock = to_persian_digits(event.starts_at.astimezone(tz).strftime("%H:%M"))
    name = f"<b>{esc(event.name_fa)}</b>" if event.important else esc(event.name_fa)
    return f"{clock} {flag(event.country)} {name}"


def coverage_line(missing: Sequence[str]) -> str:
    return f"⚠️ برنامهٔ امروزِ {esc('، '.join(missing))} در دسترس نیست؛ این فهرست شاید کامل نباشد."


def render_calendar(
    day: date,
    events: Sequence[CalendarEvent],
    tz: ZoneInfo,
    *,
    pages: Mapping[str, tuple[str, str]],
    missing: Sequence[str] = (),
) -> str:
    """``pages``: source id → (name, page) of the institution's own schedule."""
    lines = [event_line(e, tz) for e in events] or ["رویداد مهمی در برنامهٔ رسمی نهادها نیست."]
    tail = []
    if events:
        tail.append("🕒 ساعت‌ها به وقت تهران · پررنگ = مهم‌تر")
        shown = dict.fromkeys(pages[e.source_id] for e in events if e.source_id in pages)
        tail.append("🔗 منبع: " + "، ".join(link(page, name) for name, page in shown))
    if missing:
        tail.append(coverage_line(missing))
    blocks = [
        f"{TITLE}\n{to_persian_digits(date_fa(day))}",
        "\n".join(lines),
        "\n".join(tail),
        TAG,
        DISCLAIMER,
    ]
    return "\n\n".join(b for b in blocks if b)
