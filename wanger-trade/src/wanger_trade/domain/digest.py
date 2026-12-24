"""The daily and the weekly digest: what the channel already published, nothing new. Pure.

A digest repeats the checked Persian headline of a sent post, with its time, its status and a link
to it. No AI call. Rumours, opinions and "may" news are left out, so a repeated headline never
sounds more certain than the post was. A price in a headline is old by then: every line carries
the time of its news.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from wanger_trade.config.models import DigestConfig


@dataclass(frozen=True, slots=True)
class DigestItem:
    market: str
    title: str
    url: str
    importance: int
    at: datetime  # the time of the news (the source's own when it gave one)
    status: str  # as in the post: رسمی | تأییدشده … | گزارش اولیه
    story: str  # reports of one story: only the last one is shown
    disputed: bool = False


@dataclass(frozen=True, slots=True)
class Window:
    """[start, end) of a digest that is due now. ``day``: the Tehran day it closes on."""

    day: date
    start: datetime
    end: datetime


def _due(
    now: datetime, hour: int, days: int, weekday: int | None, cfg: DigestConfig, tz: ZoneInfo
) -> Window | None:
    today = now.astimezone(tz).date()
    for day in (today, today - timedelta(days=1)):  # the grace may cross midnight
        if weekday is not None and day.isoweekday() != weekday:
            continue
        end = datetime.combine(day, time(hour), tz).astimezone(UTC)
        if end <= now < end + timedelta(hours=cfg.grace_hours):
            return Window(day, end - timedelta(days=days), end)
    return None


def daily_due(now: datetime, cfg: DigestConfig, tz: ZoneInfo) -> Window | None:
    if not cfg.enabled or cfg.daily_hour is None:
        return None
    return _due(now, cfg.daily_hour, 1, None, cfg, tz)


def weekly_due(now: datetime, cfg: DigestConfig, tz: ZoneInfo) -> Window | None:
    if not cfg.enabled or cfg.weekly_weekday is None:
        return None
    return _due(now, cfg.weekly_hour, 7, cfg.weekly_weekday, cfg, tz)


def latest_of_story(items: Sequence[DigestItem]) -> list[DigestItem]:
    """One line per story: its last post, which holds the newest facts."""
    last: dict[str, DigestItem] = {}
    for item in items:  # in the order they were sent
        last.pop(item.story, None)
        last[item.story] = item
    return list(last.values())


def _important(items: Sequence[DigestItem], cfg: DigestConfig) -> list[DigestItem]:
    kept = [i for i in latest_of_story(items) if i.importance >= cfg.min_importance]
    return [] if len(kept) < cfg.min_items else kept


def _rank(item: DigestItem) -> tuple[int, datetime]:
    return (-item.importance, item.at)


def daily(
    items: Sequence[DigestItem], cfg: DigestConfig, weights: dict[str, int]
) -> list[tuple[str, list[DigestItem]]]:
    """Per market its most important news; the market with the biggest news first."""
    by_market: dict[str, list[DigestItem]] = {}
    for item in sorted(_important(items, cfg), key=_rank):
        by_market.setdefault(item.market, []).append(item)
    sections = [(market, group[: cfg.per_market]) for market, group in by_market.items()]
    sections.sort(key=lambda s: (-s[1][0].importance, -weights.get(s[0], 0), s[0]))
    return sections


def weekly(items: Sequence[DigestItem], cfg: DigestConfig) -> list[DigestItem]:
    return sorted(_important(items, cfg), key=_rank)[: cfg.weekly_items]
