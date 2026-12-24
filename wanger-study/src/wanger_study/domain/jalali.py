"""Gregorian → Jalali (Solar Hijri) dates. The Gregorian date is the original; this is a gloss.

The usual integer algorithm (33-year cycles), exact for the years this bot can meet.
"""

from __future__ import annotations

from datetime import date

MONTHS_FA = (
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
GREGORIAN_MONTHS_FA = (
    "ژانویه",
    "فوریه",
    "مارس",
    "آوریل",
    "مه",
    "ژوئن",
    "ژوئیه",
    "اوت",
    "سپتامبر",
    "اکتبر",
    "نوامبر",
    "دسامبر",
)
_DAYS_BEFORE = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)


def to_jalali(day: date) -> tuple[int, int, int]:
    """(year, month, day) of the Solar Hijri calendar."""
    leap_ref = day.year + 1 if day.month > 2 else day.year
    days = (
        355666
        + 365 * day.year
        + (leap_ref + 3) // 4
        - (leap_ref + 99) // 100
        + (leap_ref + 399) // 400
        + day.day
        + _DAYS_BEFORE[day.month - 1]
    )
    year = -1595 + 33 * (days // 12053)
    days %= 12053
    year += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        year += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        return year, 1 + days // 31, 1 + days % 31
    return year, 7 + (days - 186) // 30, 1 + (days - 186) % 30
