"""Trends: which games and companies are in the news much more often than usual. Pure.

Distinct stories count, not reports: one story copied by ten outlets is one mention. The usual rate
comes from the days before the window. Without enough history there is no trend at all, because
then everything would look new.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from wanger_gaming.config.models import TrendsConfig


@dataclass(frozen=True, slots=True)
class Mention:
    at: datetime
    key: str
    name: str
    story: str


@dataclass(frozen=True, slots=True)
class Trend:
    name: str
    count: int
    ratio: float  # times its usual rate


def trends(
    mentions: Iterable[Mention],
    now: datetime,
    window: timedelta,
    cfg: TrendsConfig,
    known_since: datetime,
) -> list[Trend]:
    """The strongest first. ``known_since``: when the bot's own news history begins."""
    known = [m for m in mentions if m.at <= now]
    start = now - window
    past_start = max(start - timedelta(days=cfg.baseline_days), known_since)
    windows = (start - past_start) / window
    if windows < cfg.min_history_windows:
        return []
    current: dict[str, set[str]] = defaultdict(set)
    past: dict[str, set[str]] = defaultdict(set)
    names: dict[str, str] = {}
    for m in known:
        names[m.key] = m.name
        if m.at > start:
            current[m.key].add(m.story)
        elif m.at >= past_start:
            past[m.key].add(m.story)
    found = []
    for key, stories in current.items():
        usual = max(cfg.usual_floor, len(past[key] - stories) / windows)
        ratio = len(stories) / usual
        if len(stories) >= cfg.min_stories and ratio >= cfg.min_ratio:
            found.append(Trend(names[key], len(stories), round(ratio, 1)))
    return sorted(found, key=lambda t: (-t.count * t.ratio, t.name))[: cfg.max_shown]
