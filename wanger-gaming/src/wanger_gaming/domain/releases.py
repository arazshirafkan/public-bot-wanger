"""Release dates of a game over time: first date, delays, earlier dates. Pure.

Only what a checked, published text stated is a statement. A date is a range ("2027" = the whole
year), so "February 18, 2027" after "early 2027" is more precise, not a change.
"""

from __future__ import annotations

from calendar import monthrange
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Any

from wanger_gaming.domain.languages import PartialDate


class Relation(StrEnum):
    SAME = "same"  # equal, or the new one is less precise
    NARROWER = "narrower"
    LATER = "later"
    EARLIER = "earlier"
    UNKNOWN = "unknown"  # a date without a year cannot be compared


class Step(StrEnum):
    FIRST = "first"
    PRECISE = "precise"
    DELAYED = "delayed"
    EARLIER = "earlier"
    UNDATED = "undated"  # delayed, no new date
    CANCELLED = "cancelled"
    DISPUTED = "disputed"  # outlets state different dates


def date_of(value: Mapping[str, Any] | None) -> PartialDate | None:
    if not value:
        return None
    found = PartialDate(*(value.get(part) for part in ("year", "month", "day", "quarter")))
    return found if found.shape else None


def span(d: PartialDate) -> tuple[date, date] | None:
    """First and last day the date can mean. None without a year."""
    if d.year is None:
        return None
    if d.month and d.day:
        try:
            day = date(d.year, d.month, d.day)
        except ValueError:
            return None
        return day, day
    first, last = 1, 12
    if d.month:
        first = last = d.month
    elif d.quarter:
        first, last = d.quarter * 3 - 2, d.quarter * 3
    return date(d.year, first, 1), date(d.year, last, monthrange(d.year, last)[1])


def relation(old: PartialDate, new: PartialDate) -> Relation:
    a, b = span(old), span(new)
    if a is None or b is None:
        same = (old.month, old.day) == (new.month, new.day)
        return Relation.SAME if same and old.month else Relation.UNKNOWN
    if b[0] > a[1]:
        return Relation.LATER
    if b[1] < a[0]:
        return Relation.EARLIER
    return Relation.NARROWER if b != a and a[0] <= b[0] and b[1] <= a[1] else Relation.SAME


@dataclass(frozen=True, slots=True)
class Statement:
    article_id: int
    at: datetime
    event: str
    date: PartialDate | None
    source: str = ""
    platforms: tuple[str, ...] = ()
    disputed: bool = False


@dataclass(frozen=True, slots=True)
class Change:
    step: Step
    statement: Statement
    before: PartialDate | None = None


def history(statements: Sequence[Statement]) -> list[Change]:
    """The steps of one game, oldest first. Repeats of a known date are left out. Platforms that
    have their own dates are followed apart."""
    changes: list[Change] = []
    current: list[tuple[frozenset[str], PartialDate]] = []
    for s in sorted(statements, key=lambda s: (s.at, s.article_id)):
        on = frozenset(s.platforms)
        index = next((i for i, (p, _) in enumerate(current) if not p or not on or p & on), None)
        before = None if index is None else current[index][1]
        if s.disputed:
            changes.append(Change(Step.DISPUTED, s, before))
            continue
        if s.event == "cancellation":
            changes.append(Change(Step.CANCELLED, s, before))
            continue
        if s.date is None:
            if s.event == "delay":
                changes.append(Change(Step.UNDATED, s, before))
            continue
        if before is None or index is None:
            # an outlet that reports a delay to a date tells us there was an earlier one
            step = Step.DELAYED if s.event == "delay" else Step.FIRST
            changes.append(Change(step, s))
            current.append((on, s.date))
            continue
        steps = {
            Relation.LATER: Step.DELAYED,
            Relation.EARLIER: Step.EARLIER,
            Relation.NARROWER: Step.PRECISE,
        }
        found = steps.get(relation(before, s.date))
        if found is not None:
            changes.append(Change(found, s, before))
            current[index] = (current[index][0] | on, s.date)
    return changes


def current_date(changes: Sequence[Change]) -> Change | None:
    """The change that holds the date valid now; None: no date, delayed without one, cancelled."""
    for change in reversed(changes):
        if change.step in (Step.CANCELLED, Step.UNDATED):
            return None
        if change.step is not Step.DISPUTED:
            return change
    return None


def delays(changes: Sequence[Change]) -> int:
    return sum(c.step in (Step.DELAYED, Step.UNDATED) for c in changes)
