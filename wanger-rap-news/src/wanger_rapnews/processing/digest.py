"""The daily brief «🎤 Wanger Persian Rap Daily» (Phase 5, docs/DECISIONS.md D-44). Pure.

Only news the channel already published is listed, each with its headline as it was published,
its «📌» status and its source (golden rule 4), linking to the channel's own message. No AI and
nothing new is written: the brief cannot say more than the posts it lists (golden rule 2).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime

from wanger_rapnews.config.models import LanguagePack
from wanger_rapnews.core.chatref import post_url
from wanger_rapnews.core.text import to_persian_digits, truncate

#: the months of the Persian (Solar Hijri) calendar
JALALI_MONTHS = (
    "فروردین",
    "اردیبهشت",
    "خرداد",
    "تیر",
    "مرداد",
    "شهریور",
    "مهر",
    "آبان",
    "آذر",
    "دی",
    "بهمن",
    "اسفند",
)


def gregorian_to_jalali(day: date) -> tuple[int, int, int]:
    """(year, month, day) in the Persian calendar (the arithmetic algorithm; exact for the
    years news uses — the inverse of ``releases.jalali_to_gregorian``)."""
    gy, gm, gd = day.year, day.month, day.day
    before = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)
    gy2 = gy + 1 if gm > 2 else gy
    days = (
        355666
        + 365 * gy
        + (gy2 + 3) // 4
        - (gy2 + 99) // 100
        + (gy2 + 399) // 400
        + gd
        + before[gm - 1]
    )
    jy = -1595 + 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        return jy, 1 + days // 31, 1 + days % 31
    return jy, 7 + (days - 186) // 30, 1 + (days - 186) % 30


def date_text(day: date, pack: LanguagePack) -> str:
    """The brief's date in the channel's calendar: «۲ دی ۱۴۰۵», «23 декабря 2026»."""
    if pack.calendar == "jalali":
        jy, jm, jd = gregorian_to_jalali(day)
        return to_persian_digits(f"{jd} {JALALI_MONTHS[jm - 1]} {jy}")
    if pack.months:
        return f"{day.day} {pack.months[day.month - 1]} {day.year}"
    return day.isoformat()


def number(n: int, pack: LanguagePack) -> str:
    return to_persian_digits(str(n)) if pack.calendar == "jalali" else str(n)


def message_link(username: str | None, chat_id: int, message_id: int) -> str | None:
    """The channel's own message: t.me/<name>/<id>, or t.me/c/… for a private channel (its
    members only)."""
    return post_url(f"@{username}" if username else str(chat_id), message_id)


def first_line(text: str, limit: int) -> str:
    """A COPY post's headline: its first line with words (the source's own words)."""
    for line in text.splitlines():
        cleaned = " ".join(line.split())
        if any(ch.isalnum() for ch in cleaned):
            return truncate(cleaned, limit)
    return ""


@dataclass(frozen=True, slots=True)
class BriefLine:
    headline: str
    url: str | None
    #: the «📌» label as the channel writes it (with its colour when icons are on)
    status: str
    #: where the news came from (golden rule 4)
    source: str
    importance: int
    published_at: datetime
    #: one line per event: two items of one news are one line
    event_id: int | None = None


def pick(lines: Iterable[BriefLine], max_items: int) -> list[BriefLine]:
    """One line per event (its first published item), the most important first, then the
    earliest."""
    seen: set[int] = set()
    unique: list[BriefLine] = []
    for line in sorted(lines, key=lambda x: x.published_at):
        if line.event_id is not None:
            if line.event_id in seen:
                continue
            seen.add(line.event_id)
        unique.append(line)
    unique.sort(key=lambda x: (-x.importance, x.published_at))
    return unique[:max_items]
