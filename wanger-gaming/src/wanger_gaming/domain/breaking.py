"""Breaking news: a flag on an approved item, never a safety check. Pure.

Fresh, important enough for its kind, not a rumour, and rare: at most ``max_per_day``.
"""

from __future__ import annotations

from wanger_gaming.config.models import BreakingConfig
from wanger_gaming.domain.enums import EventType


def is_breaking(
    cfg: BreakingConfig,
    *,
    event: EventType,
    importance: int,
    age_hours: float,
    rumor: bool,
    leads: bool,
    last_hour: int,
    last_day: int,
) -> bool:
    """``leads``: the first report of its story; a follow-up is never breaking again."""
    if not cfg.enabled or rumor or not leads or age_hours > cfg.max_age_hours:
        return False
    if last_hour >= cfg.max_per_hour or last_day >= cfg.max_per_day:
        return False
    return importance >= cfg.event_thresholds.get(event, cfg.min_importance)
