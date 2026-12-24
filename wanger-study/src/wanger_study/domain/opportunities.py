"""Do two items speak of the same opportunity, and do their deadlines agree? Pure, no AI.

A wrong "same" hides news or corrects the wrong post, so: only EQUAL names join two items; when one
name merely contains the other ("Example Scholarship", "Example Business Scholarship"), equal
deadlines are a hint for the owner and nothing more.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum

from wanger_study.config.models import INTERNATIONAL, AppConfig, words
from wanger_study.core.text import normalize_for_match, tokens
from wanger_study.domain.deadlines import Deadline, DeadlineSet

_YEAR = re.compile(r"20\d\d")


class Relation(StrEnum):
    """What a new deadline set says compared with an earlier one."""

    SAME = "same"  # nothing new
    MORE = "more"  # the same dates and further ones
    DIFFERENT = "different"
    UNKNOWN = "unknown"  # one side has no clear date


class Match(StrEnum):
    EQUAL = "equal"
    PARTIAL = "partial"  # one name contains the other


@dataclass(frozen=True, slots=True)
class Identity:
    """What identifies an opportunity in a headline."""

    names: frozenset[str]
    kinds: frozenset[str]
    years: frozenset[str]
    category: str | None
    countries: frozenset[str]
    levels: frozenset[str]


def _agree(a: frozenset[str], b: frozenset[str]) -> bool:
    return not a or not b or bool(a & b)


class OpportunityMatcher:
    def __init__(self, config: AppConfig) -> None:
        cfg = config.opportunities
        self._kinds = {normalize_for_match(w): kind for kind, ws in cfg.kinds.items() for w in ws}
        own = [
            *words(cfg.generic),
            *(name for c in config.countries.countries for name in words(c.names)),
            *(w for level in config.levels.levels for w in words(level.keywords)),
            *(m for names in config.deadlines.months for m in names),
        ]
        parts = {part for word in own for part in tokens(word.replace("*", " * "))}
        self._generic = frozenset(p for p in parts if p != "*") | self._kinds.keys()
        self._stems = tuple(
            sorted(
                {
                    stem
                    for word in own
                    if word.endswith("*")
                    and len(stem := normalize_for_match(word[:-1])) >= 4
                    and " " not in stem
                }
            )
        )

    def identity(
        self,
        title_key: str,
        category: str | None,
        countries: Iterable[str] = (),
        levels: Iterable[str] = (),
    ) -> Identity:
        found = tokens(title_key)
        return Identity(
            names=frozenset(
                t
                for t in found
                if t not in self._generic
                and not t.startswith(self._stems)
                and not any(ch.isdigit() for ch in t)
                and len(t) > 1
            ),
            kinds=frozenset(self._kinds[t] for t in found if t in self._kinds),
            years=frozenset(t for t in found if _YEAR.fullmatch(t)),
            category=category,
            countries=frozenset(c for c in countries if c != INTERNATIONAL),
            levels=frozenset(levels),
        )

    @staticmethod
    def match(a: Identity, b: Identity) -> Match | None:
        if (
            not a.names
            or not b.names
            or a.category != b.category
            or not all(
                _agree(x, y)
                for x, y in (
                    (a.kinds, b.kinds),
                    (a.years, b.years),
                    (a.countries, b.countries),
                    (a.levels, b.levels),
                )
            )
        ):
            return None
        if a.names == b.names:
            return Match.EQUAL
        if min(len(a.names), len(b.names)) >= 2 and (a.names <= b.names or b.names <= a.names):
            return Match.PARTIAL
        return None


def _times_agree(a: Deadline, b: Deadline) -> bool:
    if a.at_utc is not None and b.at_utc is not None:
        return a.at_utc == b.at_utc
    return a.at_time is None or b.at_time is None or a.at_time == b.at_time


def compare(new: DeadlineSet, old: DeadlineSet) -> Relation:
    """A missing time or zone is not a contradiction; another day or another time is."""
    if new.signature == old.signature:
        return Relation.SAME if new.items else Relation.UNKNOWN
    if new.unclear or old.unclear or not new.exact or not old.exact:
        return (
            Relation.DIFFERENT
            if new.rolling != old.rolling and _clear(new, old)
            else (Relation.UNKNOWN)
        )

    def inside(some: Sequence[Deadline], others: Sequence[Deadline]) -> bool:
        return all(any(a.date == b.date and _times_agree(a, b) for b in others) for a in some)

    if inside(new.exact, old.exact):
        return Relation.SAME
    return Relation.MORE if inside(old.exact, new.exact) else Relation.DIFFERENT


def _clear(*sets: DeadlineSet) -> bool:
    """Every side says something definite: a date, or rolling admission."""
    return all(s.items and not s.unclear for s in sets)


def same_round(new: DeadlineSet, old: DeadlineSet, max_gap_days: int) -> bool:
    """A yearly call has the same name again; its deadlines are far apart."""
    days = [d.date for d in new.exact if d.date], [d.date for d in old.exact if d.date]
    if not days[0] or not days[1]:
        return True
    return min(abs((a - b).days) for a in days[0] for b in days[1]) <= max_gap_days
