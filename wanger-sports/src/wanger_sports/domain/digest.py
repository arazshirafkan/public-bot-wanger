"""Wanger Sports Daily and the weekly report (Phase 6, spec C10). Pure.

A digest only repeats what the channel already published: the Persian titles of sent posts and
links to them. No AI call and nothing new is claimed (spec A6). A sport gets a section only when
it had important news (``min_importance``); a day with fewer than ``min_items`` items gets no
digest at all.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from wanger_sports.config.models import DigestConfig

SPORT_EMOJI = {
    "football": "⚽",
    "futsal": "⚽",
    "volleyball": "🏐",
    "basketball": "🏀",
    "wrestling": "🤼",
    "tennis": "🎾",
    "formula1": "🏎️",
    "motorsport": "🏎️",
    "cycling": "🚴",
    "athletics": "🏃",
    "swimming": "🏊",
    "boxing": "🥊",
    "mma": "🥋",
    "martial_arts": "🥋",
    "taekwondo": "🥋",
    "karate": "🥋",
    "judo": "🥋",
    "weightlifting": "🏋️",
    "handball": "🤾",
    "chess": "♟️",
    "esports": "🎮",
    "golf": "⛳",
    "cricket": "🏏",
    "hockey": "🏒",
    "olympics": "🏅",
}


def emoji(sport: str | None) -> str:
    return SPORT_EMOJI.get(sport or "", "🏅")


@dataclass(frozen=True, slots=True)
class DigestItem:
    sport: str
    title: str
    url: str | None
    importance: int
    sent_at: datetime


@dataclass(frozen=True, slots=True)
class Section:
    sport: str
    items: list[DigestItem]


def daily_sections(
    items: Sequence[DigestItem], cfg: DigestConfig, sport_weight: dict[str, int]
) -> list[Section]:
    """Per sport, the most important items (only sports with an item ≥ ``min_importance``),
    sports ordered by their best item, then their weight."""
    important = [i for i in items if i.importance >= cfg.min_importance]
    if len(important) < cfg.min_items:
        return []
    by_sport: dict[str, list[DigestItem]] = {}
    for item in important:
        by_sport.setdefault(item.sport, []).append(item)
    sections = [
        Section(sport, sorted(group, key=lambda i: (-i.importance, i.sent_at))[: cfg.per_sport])
        for sport, group in by_sport.items()
    ]
    sections.sort(key=lambda s: (-s.items[0].importance, -sport_weight.get(s.sport, 0), s.sport))
    return sections[: cfg.max_sports]


def weekly_top(items: Sequence[DigestItem], cfg: DigestConfig) -> list[DigestItem]:
    important = [i for i in items if i.importance >= cfg.min_importance]
    if len(important) < cfg.min_items:
        return []
    return sorted(important, key=lambda i: (-i.importance, i.sent_at))[: cfg.weekly_items]


def local_day_bounds(now: datetime, timezone: str) -> tuple[date, datetime, datetime]:
    tz = ZoneInfo(timezone)
    day = now.astimezone(tz).date()
    start = datetime.combine(day, time.min, tz).astimezone(UTC)
    return day, start, start + timedelta(days=1)


def daily_due(now: datetime, cfg: DigestConfig, timezone: str) -> date | None:
    """The day whose daily digest is due now (None: not the hour yet, or switched off)."""
    if not cfg.enabled or cfg.daily_hour is None:
        return None
    local = now.astimezone(ZoneInfo(timezone))
    return local.date() if local.hour >= cfg.daily_hour else None


def weekly_due(now: datetime, cfg: DigestConfig, timezone: str) -> str | None:
    """``YYYY-Www`` of the week whose report is due now (None: not yet / switched off)."""
    if not cfg.enabled or cfg.weekly_weekday is None:
        return None
    local = now.astimezone(ZoneInfo(timezone))
    if local.isoweekday() != cfg.weekly_weekday or local.hour < cfg.weekly_hour:
        return None
    year, week, _ = local.isocalendar()
    return f"{year}-W{week:02d}"
