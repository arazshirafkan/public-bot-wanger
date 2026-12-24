"""Trending names (spec §11 Phase 4; docs/DECISIONS.md D-39). Pure.

A name (an artist, a work, a label) trends when the independent origins (D-35) of the events
naming it in the window are well above what the baseline before the window gives for a window
of the same length: ``score = (mentions + 1) / (baseline rate + 1)``. The "+ 1" keeps a name
seen once from looking infinitely hot; ``min_mentions`` keeps one excited channel from making a
trend alone.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from wanger_rapnews.config.models import TrendingConfig

#: (entity kind, entity id)
Key = tuple[str, int]


@dataclass(frozen=True, slots=True)
class Count:
    key: Key
    #: independent origins of the events naming it in the window / in the baseline period
    window: int
    baseline: int
    events: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class Trend:
    key: Key
    mentions: int
    #: the baseline's rate for one window
    baseline: float
    score: float
    events: tuple[int, ...]


def trends(
    counts: Iterable[Count], *, window_hours: float, baseline_hours: float, cfg: TrendingConfig
) -> list[Trend]:
    windows = baseline_hours / window_hours if window_hours > 0 else 0.0
    out: list[Trend] = []
    for count in counts:
        rate = count.baseline / windows if windows > 0 else 0.0
        score = (count.window + 1) / (rate + 1)
        if count.window >= cfg.min_mentions and score >= cfg.min_ratio:
            out.append(
                Trend(count.key, count.window, round(rate, 2), round(score, 2), count.events)
            )
    out.sort(key=lambda t: (-t.score, -t.mentions, t.key))
    return out[: cfg.max_topics]
