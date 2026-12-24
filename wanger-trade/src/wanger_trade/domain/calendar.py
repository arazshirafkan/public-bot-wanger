"""The economic calendar: reading official schedules, and which events belong to one Tehran day.
Pure. Times are turned with the zone rules of the institution's own city, so the change to summer
time in the U.S. and in Europe (on different days) is right; an event without an announced time is
shown without one."""

from __future__ import annotations

import html
import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from wanger_trade.config.models import CalendarRule, CalendarSource, FixedSchedule

_CLOCK_12 = re.compile(r"(\d{1,2}):(\d{2})\s*([ap])\.?\s*m", re.IGNORECASE)
#: names that are not IANA zones but appear in the official files
_ZONES = {"US-Eastern": "America/New_York"}


class CalendarError(Exception):
    """The file is not what it should be: the events read before stay."""


@dataclass(frozen=True, slots=True)
class RawEvent:
    title: str
    day: date  # in the institution's own zone
    starts_at: datetime | None = None  # UTC


@dataclass(frozen=True, slots=True)
class CalendarEvent:
    source_id: str
    title: str  # the official name
    name_fa: str
    country: str
    day: date
    starts_at: datetime | None
    important: bool

    def on(self, day: date, tz: ZoneInfo) -> bool:
        return (self.starts_at.astimezone(tz).date() if self.starts_at else self.day) == day


def parse(source: CalendarSource, body: bytes) -> list[RawEvent]:
    zone = ZoneInfo(source.timezone)
    try:
        text = body.decode("utf-8-sig", errors="replace")
        found = _PARSERS[source.kind](text, zone)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise CalendarError(f"{source.id}: {type(exc).__name__}: {str(exc)[:150]}") from exc
    if not found:
        raise CalendarError(f"{source.id}: no event in the file")
    return found


# -------------------------------------------------------------------------------- formats


def _ics(text: str, zone: ZoneInfo) -> list[RawEvent]:
    if "BEGIN:VCALENDAR" not in text:
        raise ValueError("not an iCalendar file")
    lines = re.sub(r"\r?\n[ \t]", "", text).splitlines()  # unfold
    events: list[RawEvent] = []
    current: dict[str, tuple[str, str]] | None = None
    for line in lines:
        if line == "BEGIN:VEVENT":
            current = {}
        elif line == "END:VEVENT" and current is not None:
            if "SUMMARY" in current and "DTSTART" in current:
                cancelled = current.get("STATUS", ("", ""))[1].upper() == "CANCELLED"
                if not cancelled:
                    title = re.sub(r"\\([,;\\])", r"\1", current["SUMMARY"][1]).strip()
                    events.append(RawEvent(title, *_ics_start(*current["DTSTART"], zone)))
            current = None
        elif current is not None and ":" in line:
            head, _, value = line.partition(":")
            name, _, params = head.partition(";")
            current.setdefault(name.upper(), (params, value.strip()))
    return events


def _ics_start(params: str, value: str, zone: ZoneInfo) -> tuple[date, datetime | None]:
    if "T" not in value:
        return datetime.strptime(value, "%Y%m%d").date(), None
    if value.endswith("Z"):
        at = datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        return at.astimezone(zone).date(), at
    match = re.search(r"TZID=([^;:]+)", params)
    if match:
        name = match.group(1).strip('"')
        try:
            zone = ZoneInfo(_ZONES.get(name, name))
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown time zone {name!r}") from exc
    local = datetime.strptime(value, "%Y%m%dT%H%M%S").replace(tzinfo=zone)
    return local.date(), local.astimezone(UTC)


def _iso(value: str, zone: ZoneInfo) -> tuple[date, datetime]:
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        raise ValueError(f"a time without a zone: {value}")
    return at.astimezone(zone).date(), at.astimezone(UTC)


def _bea(text: str, zone: ZoneInfo) -> list[RawEvent]:
    events = []
    for name, entry in json.loads(text).items():
        if isinstance(entry, dict):
            for value in dict.fromkeys(entry.get("release_dates") or []):
                events.append(RawEvent(name, *_iso(value, zone)))
    return events


def _fed(text: str, zone: ZoneInfo) -> list[RawEvent]:
    events = []
    for entry in json.loads(text)["events"]:
        title = html.unescape(str(entry.get("title") or "")).strip()
        month = re.fullmatch(r"(\d{4})-(\d{2})", str(entry.get("month") or ""))
        if not title or month is None:
            continue
        clock = _CLOCK_12.search(str(entry.get("time") or ""))
        for number in re.findall(r"\d+", str(entry.get("days") or "")):
            day = date(int(month.group(1)), int(month.group(2)), int(number))
            starts_at = None
            if clock:
                hour = int(clock.group(1)) % 12 + (12 if clock.group(3).lower() == "p" else 0)
                starts_at = _at(day, time(hour, int(clock.group(2))), zone)
            events.append(RawEvent(title, day, starts_at))
    return events


def _ons(text: str, zone: ZoneInfo) -> list[RawEvent]:
    events = []
    for entry in json.loads(text)["releases"]:
        info = entry["description"]
        # a provisional date ("January to February") is no date yet
        if info.get("cancelled") or not info.get("finalised"):
            continue
        events.append(RawEvent(str(info["title"]).strip(), *_iso(str(info["release_date"]), zone)))
    return events


_PARSERS = {"ics": _ics, "bea_json": _bea, "fed_json": _fed, "ons_json": _ons}


# -------------------------------------------------------------------------------- selection


def _at(day: date, clock: time, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, clock, tzinfo=zone).astimezone(UTC)


def select(
    source: CalendarSource, raw: Iterable[RawEvent], rules: Sequence[CalendarRule]
) -> list[CalendarEvent]:
    """The events of the owner's list; every other release is left out."""
    mine = [(re.compile(r.match), r) for r in rules if r.source == source.id]
    found: dict[tuple[str, date], CalendarEvent] = {}
    for event in raw:
        rule = next((r for pattern, r in mine if pattern.search(event.title)), None)
        if rule is not None:
            found.setdefault(
                (rule.fa, event.day),
                CalendarEvent(
                    source.id, event.title, rule.fa, rule.country, event.day, event.starts_at,
                    rule.important,
                ),
            )  # fmt: skip
    return list(found.values())


def fixed_events(schedule: FixedSchedule, first: date, last: date) -> list[CalendarEvent]:
    zone = ZoneInfo(schedule.timezone)
    clock = time.fromisoformat(schedule.time)
    days = [d for d in schedule.dates if first <= d <= last]
    if schedule.weekday is not None:
        day = first + timedelta(days=(schedule.weekday - first.weekday()) % 7)
        while day <= last:
            days.append(day)
            day += timedelta(days=7)
        # a release moved into the window from a usual day before it
        days += [d for d in schedule.moved if d < first <= schedule.moved[d].date() <= last]
    out = []
    for day in sorted(set(days)):
        if day > schedule.until:
            continue
        moved = schedule.moved.get(day)
        at = moved.replace(tzinfo=zone).astimezone(UTC) if moved else _at(day, clock, zone)
        out.append(
            CalendarEvent(
                schedule.id, schedule.fa, schedule.fa, schedule.country, at.astimezone(zone).date(),
                at, schedule.important,
            )
        )  # fmt: skip
    return out


def of_day(events: Iterable[CalendarEvent], day: date, tz: ZoneInfo) -> list[CalendarEvent]:
    """In order of time; events without an announced time come last."""
    late = datetime.max.replace(tzinfo=UTC)
    mine = [e for e in events if e.on(day, tz)]
    return sorted(mine, key=lambda e: (e.starts_at or late, not e.important, e.name_fa))


# -------------------------------------------------------------------------------- dates

WEEKDAYS_FA = ("دوشنبه", "سه‌شنبه", "چهارشنبه", "پنجشنبه", "جمعه", "شنبه", "یکشنبه")
_JALALI_MONTHS = (
    "فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
    "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند",
)  # fmt: skip
_MONTHS_FA = (
    "ژانویه", "فوریه", "مارس", "آوریل", "مه", "ژوئن",
    "ژوئیه", "اوت", "سپتامبر", "اکتبر", "نوامبر", "دسامبر",
)  # fmt: skip


def jalali(day: date) -> tuple[int, int, int]:
    """Solar Hijri date (the 33-year rule; right for 1206-1498 SH)."""
    before = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)
    year = day.year + 1 if day.month > 2 else day.year
    days = (
        355666 + 365 * day.year + (year + 3) // 4 - (year + 99) // 100 + (year + 399) // 400
        + day.day + before[day.month - 1]
    )  # fmt: skip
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


def date_fa(day: date) -> str:
    """«پنجشنبه ۳ دی ۱۴۰۵ (۲۴ دسامبر ۲۰۲۶)», with ASCII digits."""
    year, month, number = jalali(day)
    return (
        f"{WEEKDAYS_FA[day.weekday()]} {number} {_JALALI_MONTHS[month - 1]} {year}"
        f" ({day.day} {_MONTHS_FA[day.month - 1]} {day.year})"
    )
