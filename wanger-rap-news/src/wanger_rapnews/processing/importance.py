"""Importance (0–100) and breaking news (spec §11 Phase 4; docs/DECISIONS.md D-37, D-38). Pure.

Importance is the weighted mean of an event's signals, each 0–100, with the weights of
``pipeline.importance.weights``:

- ``category``: the highest score of its rule categories (a death above a new single);
- ``artist``: the highest news priority of its verified, active artists (``/artists priority``,
  a NEWS priority only — never a measure of artistic worth); a candidate the AI found never
  raises it;
- ``sources``: independent origins (D-35), full at ``sources_full``;
- ``verification``: its line (official … unverified);
- ``source_priority``: the highest priority among its sources (Phase 1 / 2 settings);
- ``ai``: the AI's own importance of its lead (only AI modes and articles have one).

A signal that is missing leaves the mean (it does not count as 0), so a COPY post without an AI
score is not pushed down. Breaking news needs a high score, a strong line (never a rumour or
one unconfirmed report — golden rule 1), a fresh event and room under the hourly and daily caps.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from wanger_rapnews.config.models import BreakingConfig, ImportanceConfig
from wanger_rapnews.enums import Verification


@dataclass(frozen=True, slots=True)
class Signals:
    categories: tuple[str, ...] = ()
    #: the highest ``news_priority_score`` of the event's verified, active artists
    artist_priority: int | None = None
    origins: int = 1
    #: the event's line, or its lead's own when the event has no claims yet
    line: str | None = None
    source_priority: int | None = None
    ai: int | None = None


@dataclass(frozen=True, slots=True)
class Scored:
    score: int
    #: each signal's value (0–100) that went into the mean
    parts: dict[str, int] = field(default_factory=dict)

    def details(self) -> dict[str, object]:
        return {"score": self.score, "parts": dict(self.parts)}


def _clamp(value: float) -> int:
    return max(0, min(100, round(value)))


def importance(signals: Signals, cfg: ImportanceConfig) -> Scored:
    parts: dict[str, int] = {}
    scores = [cfg.category_scores.get(c, cfg.default_category_score) for c in signals.categories]
    parts["category"] = _clamp(max(scores) if scores else cfg.default_category_score)
    parts["artist"] = _clamp(
        signals.artist_priority
        if signals.artist_priority is not None
        else cfg.default_artist_priority
    )
    parts["sources"] = _clamp(
        100 * min(max(signals.origins, 0), cfg.sources_full) / cfg.sources_full
    )
    line = signals.line or Verification.UNVERIFIED.value  # unsure: «تأییدنشده» (golden rule 11)
    parts["verification"] = _clamp(cfg.verification_scores.get(line, 0))
    if signals.source_priority is not None:
        parts["source_priority"] = _clamp(signals.source_priority)
    if signals.ai is not None:
        parts["ai"] = _clamp(signals.ai)
    weighted = [(cfg.weights.get(name, 0.0), value) for name, value in parts.items()]
    total = sum(w for w, _ in weighted)
    score = _clamp(sum(w * v for w, v in weighted) / total) if total > 0 else 0
    return Scored(score, parts)


@dataclass(frozen=True, slots=True)
class BreakingCheck:
    importance: int
    line: str | None
    categories: tuple[str, ...]
    #: since the event was first seen
    age_minutes: float
    #: breaking events of the same channel language in the last hour / day
    last_hour: int
    last_day: int


def breaking_refusals(check: BreakingCheck, cfg: BreakingConfig) -> list[str]:
    """Why the event is NOT breaking news (empty: it is). Every reason is listed, for the log."""
    out: list[str] = []
    if check.importance < cfg.min_importance:
        out.append("importance")
    if check.line not in {line.value for line in cfg.lines}:
        out.append("line")
    if cfg.categories and not set(cfg.categories) & set(check.categories):
        out.append("category")
    if check.age_minutes > cfg.max_age_minutes:
        out.append("age")
    if check.last_hour >= cfg.max_per_hour:
        out.append("hourly_cap")
    if check.last_day >= cfg.max_per_day:
        out.append("daily_cap")
    return out
