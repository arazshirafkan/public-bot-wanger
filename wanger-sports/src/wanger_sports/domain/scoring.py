"""Importance and confidence (0–100), explainable: every score keeps its breakdown. From the
core (Wanger News), adapted to sports inputs."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from wanger_sports.config.models import ScoringConfig
from wanger_sports.domain.enums import SourceType
from wanger_sports.domain.summary import ImportanceFactors

LABELS_FA = {
    "confirmed": "تأییدشده",
    "likely": "احتمال بالا",
    "preliminary": "گزارش اولیه",
    "unconfirmed": "تأییدنشده",
}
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
    if total == 0:
        return 0
    return round(sum(components[k] * w for k, w in used.items()) / total)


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
    sport_weight: int,
    competition_weight: int | None,
    factors: ImportanceFactors | None,
    age_hours: float,
    cfg: ScoringConfig,
) -> Score:
    components: dict[str, float] = {
        "source_priority": float(source_priority),
        "sport_weight": float(sport_weight),
        "recency": recency(age_hours, cfg),
    }
    if competition_weight is not None:
        components["competition_weight"] = float(competition_weight)
    if factors is not None:
        for name, value in factors.model_dump().items():
            components[name] = float(value) * 10
    value = max(0, min(100, _weighted(components, cfg.importance_weights)))
    return Score(
        value,
        {
            "components": {k: round(v) for k, v in components.items()},
            "weights": {k: w for k, w in cfg.importance_weights.items() if k in components},
            "ai_factors": factors is not None,
        },
    )


def confidence(
    *,
    reliability: int,
    source_type: SourceType | None,
    guard_state: str,
    cfg: ScoringConfig,
    independent_sources: int = 1,
    official_confirmation: bool = False,
    contradicted: bool = False,
) -> Score:
    """Spec C6, documented in ARCHITECTURE.md (ADR-017):

    raw = weighted(reliability set by a human, primary source, the guard's verdict)
          + extra_source_bonus per independent source after the first (≤ max_source_bonus)
    caps: one independent source ≤ single_source_cap (69), two ≤ two_sources_cap (89), three or
          more uncapped; an official confirmation lifts it to ≥ official_confirmation_floor (95)
          and is not capped by the source count; a contradiction between sources ≤
          contradiction_cap; a failed guard ≤ guard_failed_cap (49) — the failed guard always wins.
    """
    if guard_state not in GUARD_STATES:
        raise ValueError(f"unknown guard state {guard_state!r}")
    independent = max(1, independent_sources)
    primary = source_type in cfg.primary_source_types if source_type else False
    components = {
        "reliability": float(reliability),
        "primary_source": float(
            cfg.primary_source_score if primary else cfg.secondary_source_score
        ),
        "guard": float(cfg.guard_scores.get(guard_state, 0)),
    }
    raw = _weighted(components, cfg.confidence_weights)
    bonus = min(cfg.max_source_bonus, cfg.extra_source_bonus * (independent - 1))
    capped, caps = min(100, raw + bonus), []
    if official_confirmation:
        if capped < cfg.official_confirmation_floor:
            capped, caps = cfg.official_confirmation_floor, ["official_confirmation"]
    elif independent == 1 and capped > cfg.single_source_cap:
        capped, caps = cfg.single_source_cap, ["single_source"]
    elif independent == 2 and capped > cfg.two_sources_cap:
        capped, caps = cfg.two_sources_cap, ["two_sources"]
    if contradicted and capped > cfg.contradiction_cap:
        capped, caps = cfg.contradiction_cap, [*caps, "contradiction"]
    if guard_state == "failed" and capped > cfg.guard_failed_cap:
        capped, caps = cfg.guard_failed_cap, [*caps, "guard_failed"]
    return Score(
        capped,
        {
            "components": {k: round(v) for k, v in components.items()},
            "weights": dict(cfg.confidence_weights),
            "raw": raw,
            "independent_sources": independent,
            "source_bonus": bonus,
            "official_confirmation": official_confirmation,
            "contradicted": contradicted,
            "caps": caps,
            "guard_state": guard_state,
        },
    )


def story_inputs(scores: dict[str, Any] | None) -> dict[str, Any]:
    """The story facts a stored confidence breakdown was computed with (to recompute it)."""
    stored = (scores or {}).get("confidence") or {}
    return {
        "independent_sources": int(stored.get("independent_sources") or 1),
        "official_confirmation": bool(stored.get("official_confirmation")),
        "contradicted": bool(stored.get("contradicted")),
    }


def label(value: int, cfg: ScoringConfig) -> str:
    """confirmed / likely / preliminary / unconfirmed."""
    t = cfg.label_thresholds
    if value >= t.get("confirmed", 90):
        return "confirmed"
    if value >= t.get("likely", 70):
        return "likely"
    if value >= t.get("preliminary", 50):
        return "preliminary"
    return "unconfirmed"
