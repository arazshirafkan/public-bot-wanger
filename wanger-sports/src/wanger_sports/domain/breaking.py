"""Breaking (Phase 5, spec C6): a flag, never an event type (spec C4) and never a safety check.

A report is breaking when it is fresh and important enough for its kind: the C6 kinds (big
official transfer, major injury, an athlete's death, a coaching change, an important result,
elimination, a historic record, a federation decision) have their own, lower thresholds.
At most ``max_per_hour`` breaking posts: the 🚨 must stay rare to mean something.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from wanger_sports.config.models import BreakingConfig


@dataclass(frozen=True, slots=True)
class BreakingDecision:
    breaking: bool
    reason: str  # importance | event:<type> | capped | stale | below


def decide(
    *,
    event_type: str,
    importance: int,
    age_hours: float,
    cfg: BreakingConfig,
    recent: Sequence[datetime],
    now: datetime,
) -> BreakingDecision:
    if not cfg.enabled:
        return BreakingDecision(False, "disabled")
    if age_hours > cfg.max_age_hours:
        return BreakingDecision(False, "stale")
    general = cfg.importance_at_least if cfg.importance_at_least is not None else 85
    threshold = cfg.event_thresholds.get(event_type, general)
    if importance < threshold:
        return BreakingDecision(False, "below")
    hour_ago = now - timedelta(hours=1)
    if sum(1 for t in recent if t >= hour_ago) >= cfg.max_per_hour:
        return BreakingDecision(False, "capped")
    reason = f"event:{event_type}" if event_type in cfg.event_thresholds else "importance"
    return BreakingDecision(True, reason)


def prune(recent: Sequence[datetime], now: datetime) -> list[datetime]:
    hour_ago = now - timedelta(hours=1)
    return sorted(t for t in recent if t >= hour_ago)
