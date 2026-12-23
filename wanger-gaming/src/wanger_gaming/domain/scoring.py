"""Importance and confidence (0-100), explainable: every score keeps its breakdown. Pure."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from wanger_gaming.config.models import ScoringConfig
from wanger_gaming.domain.base_text import Certainty, ImportanceFactors

GUARD_STATES = ("passed", "after_rewrite", "human", "failed")


@dataclass(frozen=True, slots=True)
class Score:
    value: int
    breakdown: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"value": self.value, **self.breakdown}


def _weighted(components: dict[str, float], weights: dict[str, float]) -> int:
    used = {k: w for k, w in weights.items() if k in components and w > 0}
    total = sum(used.values())
    return round(sum(components[k] * w for k, w in used.items()) / total) if total else 0


def recency(age_hours: float, cfg: ScoringConfig) -> float:
    if age_hours <= cfg.recency_full_hours:
        return 100.0
    if age_hours >= cfg.recency_zero_hours:
        return 0.0
    span = cfg.recency_zero_hours - cfg.recency_full_hours
    return 100.0 * (cfg.recency_zero_hours - age_hours) / span


def importance(
    *,
    source_priority: int,
    event_weight: int,
    factors: ImportanceFactors | None,
    age_hours: float,
    cfg: ScoringConfig,
) -> Score:
    components: dict[str, float] = {
        "source_priority": float(source_priority),
        "event_weight": float(event_weight),
        "recency": recency(age_hours, cfg),
    }
    if factors is not None:
        components |= {k: float(v) * 10 for k, v in factors.model_dump().items()}
    value = max(0, min(100, _weighted(components, cfg.importance_weights)))
    return Score(value, {"components": {k: round(v) for k, v in components.items()}})


def confidence(
    *,
    reliability: int,
    official_source: bool,
    guard_state: str,
    certainty: Certainty,
    cfg: ScoringConfig,
    independent: int = 1,
    confirmed: bool = False,
    contradicted: bool = False,
) -> Score:
    """raw = weighted(reliability set by a human, primary source, the guard's verdict).
    Each further independent source adds to it; ``confirmed``: an official source says it too.
    Caps: one press source <= 69, two <= 89, a rumour, a contradiction or a failed guard <= 49."""
    if guard_state not in GUARD_STATES:
        raise ValueError(f"unknown guard state {guard_state!r}")
    components = {
        "reliability": float(reliability),
        "primary_source": float(
            cfg.primary_source_score if official_source else cfg.secondary_source_score
        ),
        "guard": float(cfg.guard_scores.get(guard_state, 0)),
    }
    bonus = min(cfg.max_source_bonus, cfg.bonus_per_source * max(0, independent - 1))
    raw = min(100, _weighted(components, cfg.confidence_weights) + bonus)
    value = max(raw, cfg.confirmed_floor) if confirmed else raw
    official = official_source or confirmed
    caps = []
    for applies, name, cap in (
        (not official and independent < 2, "single_source", cfg.single_source_cap),
        (not official and independent == 2, "two_sources", cfg.two_source_cap),
        (certainty is Certainty.RUMOR, "rumor", cfg.rumor_cap),
        (contradicted, "contradicted", cfg.contradicted_cap),
        (guard_state == "failed", "guard_failed", cfg.guard_failed_cap),
    ):
        if applies and value > cap:
            value = cap
            caps.append(name)
    return Score(
        value,
        {
            "components": {k: round(v) for k, v in components.items()},
            "raw": raw,
            "caps": caps,
            "guard_state": guard_state,
            "independent": independent,
            "confirmed": confirmed,
        },
    )
