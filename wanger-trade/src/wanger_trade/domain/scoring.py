"""Importance and confidence (0–100), explainable: every score keeps its breakdown. From the
core (Wanger News), with market inputs."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from wanger_trade.config.models import ScoringConfig
from wanger_trade.domain.summary import ImportanceFactors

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
    market_weight: int,
    factors: ImportanceFactors | None,
    age_hours: float,
    cfg: ScoringConfig,
) -> Score:
    components: dict[str, float] = {
        "source_priority": float(source_priority),
        "market_weight": float(market_weight),
        "recency": recency(age_hours, cfg),
    }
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
    official: bool,
    guard_state: str,
    cfg: ScoringConfig,
    independent_sources: int = 1,
    official_confirmation: bool = False,
    contradicted: bool = False,
    unverifiable: bool = False,
) -> Score:
    """raw = reliability (set by a human), primary source, the guard's verdict, plus a bonus per
    independent source after the first. Then the caps: one outlet ≤ single_source_cap, two ≤
    two_sources_cap; an official institution speaking for itself is not capped, and its
    confirmation of a report lifts that report to the floor. Sources that disagree ≤
    contradiction_cap; a failed guard ≤ 49 always wins.

    ``unverifiable``: a rumour, an opinion, a "may": told twice it is still not a fact, so it
    keeps the single-source cap and gets no bonus."""
    if guard_state not in GUARD_STATES:
        raise ValueError(f"unknown guard state {guard_state!r}")
    components = {
        "reliability": float(reliability),
        "primary_source": float(
            cfg.primary_source_score if official else cfg.secondary_source_score
        ),
        "guard": float(cfg.guard_scores.get(guard_state, 0)),
    }
    raw = _weighted(components, cfg.confidence_weights)
    sources = max(1, independent_sources)
    counted = 1 if unverifiable else sources
    bonus = min(cfg.max_source_bonus, cfg.extra_source_bonus * (counted - 1))
    capped, caps = min(100, raw + bonus), []
    if official:
        pass
    elif official_confirmation and not unverifiable:
        capped, caps = max(capped, cfg.official_confirmation_floor), ["official_confirmation"]
    elif counted == 1 and capped > cfg.single_source_cap:
        capped, caps = cfg.single_source_cap, ["single_source"]
    elif counted == 2 and capped > cfg.two_sources_cap:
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
            "source_bonus": bonus,
            "caps": caps,
            "guard_state": guard_state,
            "independent_sources": sources,
            "official_confirmation": official_confirmation,
            "contradicted": contradicted,
            "unverifiable": unverifiable,
        },
    )


def story_inputs(scores: dict[str, Any] | None) -> dict[str, Any]:
    """What a stored confidence was computed with, to compute it again with another guard state."""
    stored = (scores or {}).get("confidence") or {}
    return {
        "independent_sources": int(stored.get("independent_sources") or 1),
        "official_confirmation": bool(stored.get("official_confirmation")),
        "contradicted": bool(stored.get("contradicted")),
        "unverifiable": bool(stored.get("unverifiable")),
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
