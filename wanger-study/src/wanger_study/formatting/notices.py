"""Reminder, calendar and weekly report: written by the bot from stored facts, without an AI."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from wanger_study.core.telegram_html import esc, link, utf16_len
from wanger_study.core.text import to_persian_digits, truncate
from wanger_study.domain.deadlines import Deadline
from wanger_study.domain.jalali import GREGORIAN_MONTHS_FA, MONTHS_FA, to_jalali
from wanger_study.formatting.post import CLOSING, deadline_line

TITLE_CHARS = 90


def fa(value: object) -> str:
    return to_persian_digits(str(value))


@dataclass(frozen=True, slots=True)
class Entry:
    title: str
    flags: str
    url: str
    deadline: Deadline | None


def days_left_text(days: int) -> str:
    return "امروز آخرین روز" if days <= 0 else f"{fa(days)} روز مانده"


def render_reminder(
    title: str, deadline: Deadline, status: str, source_name: str, url: str, now: datetime
) -> str:
    left = deadline.days_left(now) or 0
    return (
        f"⏰ <b>یادآوری ددلاین: {days_left_text(left)}</b>\n{esc(truncate(title, 300))}\n\n"
        f"📅 {deadline_line(deadline, now, days_left=False)}\n"
        f"📌 وضعیت: {status}\n🔗 منبع: {link(url, source_name)}\n\n{CLOSING}"
    )


def _day(deadline: Deadline, now: datetime) -> str:
    day = deadline.date
    assert day is not None
    _, month, dom = to_jalali(day)
    left = deadline.days_left(now) or 0
    return (
        f"{fa(day.day)} {GREGORIAN_MONTHS_FA[day.month - 1]} "
        f"({fa(dom)} {MONTHS_FA[month - 1]}) — {days_left_text(left)}"
    )


def _title(entry: Entry) -> str:
    return f"{entry.flags} {link(entry.url, truncate(entry.title, TITLE_CHARS))}".strip()


def _fit(entries: Sequence[Entry], build: Callable[[Sequence[Entry], int], str], limit: int) -> str:
    """As many entries as fit; the rest is counted, never silently dropped."""
    shown = len(entries)
    text = build(entries, 0)
    while utf16_len(text) > limit and shown > 1:
        shown -= 1
        text = build(entries[:shown], len(entries) - shown)
    return text


def render_calendar(entries: Sequence[Entry], more: int, now: datetime, limit: int = 4096) -> str:
    """Entries sorted by deadline, under their Gregorian month."""

    def build(shown: Sequence[Entry], hidden: int) -> str:
        lines = ["🗓 <b>تقویم ددلاین‌ها</b>"]
        month = None
        for entry in shown:
            assert entry.deadline is not None
            day = entry.deadline.date
            assert day is not None
            if (day.year, day.month) != month:
                month = day.year, day.month
                lines += ["", f"<b>{GREGORIAN_MONTHS_FA[day.month - 1]} {fa(day.year)}</b>"]
            lines.append(f"• {_day(entry.deadline, now)}\n   {_title(entry)}")
        if hidden + more:
            lines += ["", f"و {fa(hidden + more)} ددلاین دیگر"]
        lines += ["", "ساعت و منطقهٔ زمانی هر ددلاین در پست خودش است.", CLOSING]
        return "\n".join(lines)

    return _fit(entries, build, limit)


def render_weekly(
    entries: Sequence[Entry],
    counts: Sequence[tuple[str, int]],
    corrections: int,
    now: datetime,
    limit: int = 4096,
) -> str:
    def build(shown: Sequence[Entry], hidden: int) -> str:
        lines = ["🗞 <b>گزارش هفته</b>", ""]
        lines += [f"{name}: {fa(n)}" for name, n in counts]
        if corrections:
            lines.append(f"🔄 اصلاح ددلاین: {fa(corrections)}")
        if shown:
            lines += ["", "<b>فرصت‌های تازهٔ این هفته که هنوز بازند</b>"]
        for entry in shown:
            when = f"\n   {_day(entry.deadline, now)}" if entry.deadline else ""
            lines.append(f"• {_title(entry)}{when}")
        if hidden:
            lines.append(f"و {fa(hidden)} فرصت دیگر")
        return "\n".join([*lines, "", CLOSING])

    return _fit(entries, build, limit)


def render_owner_report(rows: Sequence[tuple[str, int]], failing: Sequence[str]) -> str:
    lines = ["📋 <b>گزارش هفتگی مالک</b> (۷ روز گذشته)", ""]
    lines += [f"{name}: {fa(n)}" for name, n in rows]
    if failing:
        lines += ["", "🔴 منابع دارای خطا: " + "، ".join(esc(f) for f in failing)]
    return "\n".join(lines)
