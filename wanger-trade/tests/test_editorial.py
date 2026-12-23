"""Routing: the safety reasons come before the publish mode; scores are explainable."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from wanger_trade.config.models import AutoPublishConfig
from wanger_trade.domain import scoring
from wanger_trade.domain.editorial import final_event, reason_fa, route, sensitive_reasons
from wanger_trade.domain.enums import MANDATORY_REVIEW, EventType
from wanger_trade.domain.summary import ImportanceFactors

from .conftest import make_config

CONFIG = make_config()
EDITORIAL = CONFIG.editorial


def go(**changes: Any) -> tuple[str, str]:
    values: dict[str, Any] = {
        "editorial": EDITORIAL,
        "event": EventType.ECONOMIC_DATA,
        "guard_passed": True,
        "insufficient": False,
        "sensitive": [],
        "confidence": 69,
        "importance": 60,
    }
    result = route(**{**values, **changes})
    return result.status.value, result.reason


def test_route_order() -> None:
    assert go() == ("queued", "auto")
    assert go(guard_passed=False, sensitive=["event:rumor"]) == ("pending_review", "guard_failed")
    assert go(sensitive=["event:rumor"])[1] == "sensitive:event:rumor"
    assert go(insufficient=True)[1] == "insufficient_information"
    assert go(confidence=49)[1] == "low_confidence"
    assert go(event=EventType.OTHER)[1] == "semi_auto"


def test_the_mandatory_review_list_cannot_be_lifted() -> None:
    for event in MANDATORY_REVIEW:
        reasons = sensitive_reasons(
            EDITORIAL, held_for=[], event=event, ai_event=event.value, official=False
        )
        assert reasons == [f"event:{event.value}"]
        assert go(event=event, sensitive=reasons)[0] == "pending_review"
    with pytest.raises(ValidationError):
        AutoPublishConfig(min_confidence=40)


def test_the_ai_can_only_make_an_item_more_sensitive() -> None:
    assert final_event("hack_exploit", "price_move", official=False) is EventType.HACK_EXPLOIT
    assert final_event("other", "economic_data", official=False) is EventType.ECONOMIC_DATA
    assert sensitive_reasons(
        EDITORIAL, held_for=[], event=EventType.LISTING_DELISTING, ai_event="rumor", official=False
    ) == ["event:rumor"]
    # the rules held it: the AI's harmless label does not release it
    assert sensitive_reasons(
        EDITORIAL,
        held_for=["forbidden:buy now"],
        event=EventType.LISTING_DELISTING,
        ai_event="listing_delisting",
        official=False,
    ) == ["forbidden:buy now"]
    # an institution's own decision stays automatic
    assert not sensitive_reasons(
        EDITORIAL,
        held_for=[],
        event=EventType.RATE_DECISION,
        ai_event="analyst_opinion",
        official=True,
    )


def test_confidence_and_importance() -> None:
    cfg = CONFIG.pipeline.scoring

    def conf(official: bool, state: str, reliability: int = 98) -> int:
        return scoring.confidence(
            reliability=reliability, official=official, guard_state=state, cfg=cfg
        ).value

    assert conf(False, "passed") == 69  # one outlet: never "confirmed"
    assert conf(True, "passed") > 90
    assert conf(True, "failed") <= 49
    plain = scoring.importance(
        source_priority=80, market_weight=80, factors=None, age_hours=0, cfg=cfg
    )
    big = scoring.importance(
        source_priority=80,
        market_weight=80,
        factors=ImportanceFactors(
            significance=10, market_impact=10, international_scope=10, surprise=10
        ),
        age_hours=0,
        cfg=cfg,
    )
    assert 0 <= plain.value < big.value <= 100


def test_reasons_are_persian() -> None:
    text = reason_fa("sensitive:event:hack_exploit;allegation:fraud", CONFIG.events)
    assert text.startswith("حساس — ") and "اتهام (fraud)" in text
    assert "hack_exploit" not in text
