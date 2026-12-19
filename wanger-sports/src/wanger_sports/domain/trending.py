"""Trending (Phase 5, spec C6): how often a player / team / coach is in the news now, compared
with its usual rate. Pure and explainable.

An event is (time, entity key, story key): several reports of one story count once, so one
widely copied story does not look like a trend. For each window (e.g. 30 min, 2 h):
count = distinct stories in the window; baseline = the entity's average per window over the
baseline period before the window (with a floor, so a new name is not infinitely "rising").
Trending when count ≥ min_count and count / baseline ≥ min_ratio.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True, slots=True)
class Mention:
    at: datetime
    key: str  # normalized entity name
    name: str  # the original spelling, for display
    kind: str  # player | team | coach
    story: str  # story id, or "a<article id>" without a story


@dataclass(frozen=True, slots=True)
class Trend:
    key: str
    name: str
    kind: str
    window_minutes: int
    count: int
    baseline: float
    ratio: float

    def as_dict(self) -> dict[str, object]:
        return {
            "key": self.key,
            "name": self.name,
            "kind": self.kind,
            "window_minutes": self.window_minutes,
            "count": self.count,
            "baseline": round(self.baseline, 2),
            "ratio": round(self.ratio, 2),
        }


def trends(
    mentions: Iterable[Mention],
    now: datetime,
    *,
    windows_minutes: Sequence[int] = (30, 120),
    baseline_hours: float = 72,
    min_count: int = 3,
    min_ratio: float = 3.0,
    baseline_floor: float = 0.5,
    limit: int = 10,
) -> list[Trend]:
    """The strongest trends, at most one per entity (its strongest window)."""
    by_key: dict[str, list[Mention]] = defaultdict(list)
    for m in mentions:
        if m.at <= now:
            by_key[m.key].append(m)
    best: dict[str, Trend] = {}
    for key, items in by_key.items():
        for minutes in windows_minutes:
            window = timedelta(minutes=minutes)
            start = now - window
            current = {m.story for m in items if m.at > start}
            if len(current) < min_count:
                continue
            base_start = start - timedelta(hours=baseline_hours)
            past = {m.story for m in items if base_start < m.at <= start} - current
            windows_in_base = max(1.0, baseline_hours * 60 / minutes)
            baseline = max(baseline_floor, len(past) / windows_in_base)
            ratio = len(current) / baseline
            if ratio < min_ratio:
                continue
            latest = max(items, key=lambda m: m.at)
            trend = Trend(key, latest.name, latest.kind, minutes, len(current), baseline, ratio)
            if key not in best or trend.ratio > best[key].ratio:
                best[key] = trend
    return sorted(best.values(), key=lambda t: (-t.ratio, -t.count, t.key))[:limit]


# ------------------------------------------------------------------ transfer sagas

LEVEL_ICON = {"rumor": "🔴", "strong_report": "🟡", "agreement": "🟢", "official": "🔵"}


@dataclass(frozen=True, slots=True)
class SagaStep:
    at: datetime
    level: str
    transfer_type: str
    potential_club: str
    source_id: str


def saga_path(steps: Sequence[SagaStep]) -> str:
    """🔴 → 🟡 → 🔵 : the level changes of one player's transfer saga, oldest first."""
    icons: list[str] = []
    for step in sorted(steps, key=lambda s: s.at):
        icon = LEVEL_ICON.get(step.level, "🔴")
        if not icons or icons[-1] != icon:
            icons.append(icon)
    return " → ".join(icons)
