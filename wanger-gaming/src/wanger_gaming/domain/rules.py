"""The owner's editorial rules (config/editorial.yaml → rules). Pure.

A rule can leave an item out, send it to a human or change its importance. No rule can publish
anything: the safety reasons of domain/editorial.py are checked separately and always win.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from wanger_gaming.config.models import EditorialRule
from wanger_gaming.domain.enums import EventType
from wanger_gaming.domain.text import normalize_for_match


@dataclass(frozen=True, slots=True)
class Verdict:
    action: str | None = None  # skip | hold | review; the strictest of all matching rules
    rule: str = ""
    importance: int = 0  # added to the score


_STRICTNESS = {"review": 1, "hold": 2, "skip": 3}


def matches(
    rule: EditorialRule,
    *,
    event: EventType,
    source: str,
    franchises: Sequence[str],
    publishers: Sequence[str],
    text: str,
) -> bool:
    """Every condition that is given must hold; within one condition any value is enough."""
    when = rule.when
    padded = f" {normalize_for_match(text)} "
    checks = [
        (when.events, event in when.events),
        (when.sources, source in when.sources),
        (when.series, bool(set(when.series) & set(franchises))),
        (when.publishers, bool(set(when.publishers) & set(publishers))),
        (when.words, any(f" {normalize_for_match(w)} " in padded for w in when.words)),
    ]
    return all(ok for given, ok in checks if given)


def judge(
    rules: Sequence[EditorialRule],
    *,
    event: EventType,
    source: str,
    franchises: Sequence[str],
    publishers: Sequence[str],
    text: str,
) -> Verdict:
    action, name, change = None, "", 0
    for rule in rules:
        if not matches(
            rule,
            event=event,
            source=source,
            franchises=franchises,
            publishers=publishers,
            text=text,
        ):
            continue
        change += rule.importance
        if rule.action and _STRICTNESS[rule.action] > _STRICTNESS.get(action or "", 0):
            action, name = rule.action, rule.id
    return Verdict(action, name, change)
