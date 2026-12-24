"""Trending: how often an asset or an institution is in the news now, compared with its usual rate.
Pure and explainable. It counts news, never prices: it says nothing about where a price goes.

A mention is (time, subject, story): several reports of one story count once, so one widely copied
story does not look like a trend. For each window: count = distinct stories in the window;
baseline = the subject's average per window over the period before it (with a floor, so a new name
is not infinitely "rising"). Trending when count ≥ min_count and count / baseline ≥ min_ratio.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True, slots=True)
class Mention:
    at: datetime
    key: str  # kind:id
    name: str  # Persian, for display
    kind: str  # asset | institution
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


def trends(
    mentions: Iterable[Mention],
    now: datetime,
    *,
    windows_minutes: Sequence[int],
    baseline_hours: float,
    min_count: int,
    min_ratio: float,
    baseline_floor: float = 0.5,
    limit: int = 10,
) -> list[Trend]:
    """The strongest trends, at most one per subject (its strongest window)."""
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
