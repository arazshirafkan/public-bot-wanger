"""Which extra channels (config/channels.yaml) get a published item (Phase 7, spec C8). Pure.

An item goes to a channel only after it was published in the main edition, so every check of
the main channel (guard, review, rules, freshness) has already passed; a channel can only be
stricter (sport, competition, event type, importance, confidence ≥ 50, breaking only).
"""

from __future__ import annotations

from dataclasses import dataclass

from wanger_sports.config.models import ChannelRoute


@dataclass(frozen=True, slots=True)
class ItemFacts:
    sport: str | None
    competition: str | None
    event_type: str | None
    importance: int
    confidence: int
    breaking: bool


def matches(route: ChannelRoute, item: ItemFacts) -> bool:
    if not route.enabled:
        return False
    if route.sports and (item.sport or "") not in route.sports:
        return False
    if route.competitions and (item.competition or "") not in route.competitions:
        return False
    if route.event_types and (item.event_type or "") not in {e.value for e in route.event_types}:
        return False
    if item.importance < route.min_importance or item.confidence < route.min_confidence:
        return False
    return item.breaking or not route.breaking_only
