"""Breaking news (🚨): a flag, never a safety check. Pure.

Two looks. ``candidate``: when the item is scored, is it important enough for its kind? ``now_ok``:
just before the send, is it still fresh, does the source state its time, does no source disagree,
and is there room under the hourly cap? So an item the owner approves an hour later, or one that
waited in the queue, goes out as ordinary news. The 🚨 must stay rare to mean something.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from wanger_trade.config.models import BreakingConfig
from wanger_trade.domain.enums import EventType

#: added to the queue priority of a candidate, so it goes out before ordinary news
PRIORITY = 200
#: keys inside ``articles.scores``
CANDIDATE, SENT = "breaking", "breaking_sent"


def candidate(
    event: EventType, importance: int, cfg: BreakingConfig, *, rule: bool | None = None
) -> str | None:
    """Why this may be breaking, or None. ``rule``: what an editorial rule said."""
    if not cfg.enabled or rule is False or event in cfg.never:
        return None
    if rule:
        return "rule"
    if importance >= cfg.event_thresholds.get(event, cfg.importance_at_least):
        return f"event:{event.value}" if event in cfg.event_thresholds else "importance"
    return None


def now_ok(
    scores: Mapping[str, Any] | None,
    *,
    published_at: datetime | None,
    now: datetime,
    sent_last_hour: int,
    cfg: BreakingConfig,
) -> bool:
    stored = scores or {}
    confidence = stored.get("confidence") or {}
    return bool(
        cfg.enabled
        and stored.get(CANDIDATE)
        and published_at is not None
        and now - published_at <= timedelta(minutes=cfg.max_age_minutes)
        and not confidence.get("contradicted")
        and not confidence.get("unverifiable")
        and sent_last_hour < cfg.max_per_hour
    )


def still(scores: Mapping[str, Any] | None, now: datetime, cfg: BreakingConfig) -> bool:
    """For the extra channels: the main channel sent it as breaking a moment ago."""
    sent = (scores or {}).get(SENT)
    return bool(sent) and now - datetime.fromisoformat(str(sent)) <= timedelta(
        minutes=cfg.max_age_minutes
    )
