"""Recommendation by shared entities (Phase 7, spec C15). Pure.

"If you read this, read these": published stories ranked by the names they share with a seed
(a story, or names an admin typed), then importance and recency. Only stories the channel
already published are candidates, so a recommendation never states anything new.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class Candidate:
    story_id: int
    title: str
    names: frozenset[str]
    importance: int
    last_updated: datetime
    url: str | None = None


@dataclass(frozen=True, slots=True)
class Recommendation:
    candidate: Candidate
    shared: tuple[str, ...]
    score: float


def recommend(
    seed: Iterable[str],
    candidates: Sequence[Candidate],
    now: datetime,
    *,
    exclude: Iterable[int] = (),
    limit: int = 5,
    half_life_hours: float = 48,
) -> list[Recommendation]:
    wanted = frozenset(seed)
    skip = set(exclude)
    out = []
    for c in candidates:
        if c.story_id in skip:
            continue
        shared = wanted & c.names
        if not shared:
            continue
        age = max(0.0, (now - c.last_updated).total_seconds() / 3600)
        recency = 0.5 ** (age / half_life_hours)
        score = len(shared) * 10 + c.importance / 10 + recency * 5
        out.append(Recommendation(c, tuple(sorted(shared)), round(score, 2)))
    out.sort(key=lambda r: (-r.score, -r.candidate.story_id))
    return out[:limit]
