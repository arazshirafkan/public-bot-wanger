"""The English base text against its source: nothing new, nothing more certain."""

from __future__ import annotations

from typing import Any

import pytest

from wanger_gaming.config.models import NEVER_AUTO_BELOW
from wanger_gaming.domain import guard, scoring
from wanger_gaming.domain.base_text import BaseDraft, Certainty, ImportanceFactors, certainty_of
from wanger_gaming.domain.editorial import route, sensitive_reasons
from wanger_gaming.domain.enums import ALWAYS_SENSITIVE, ArticleStatus, EventType
from wanger_gaming.domain.languages import PartialDate
from wanger_gaming.domain.names import PlatformNames
from wanger_gaming.domain.quota import calls_per_item, paced_allowance
from wanger_gaming.services.languages import Rules

from .conftest import make_config
from .samples import DRAFT, SOURCE_BODY, SOURCE_TITLE, SUMMARY

CONFIG = make_config()
RULES = Rules(CONFIG)
SOURCE = guard.Source(f"{SOURCE_TITLE}\n\n{SOURCE_BODY}", RULES["en"])


def kinds(
    source: guard.Source = SOURCE, certainty: Certainty = Certainty.REPORT, **changes: Any
) -> set[str]:
    draft = BaseDraft.model_validate({**DRAFT, **changes}).cleaned()
    report = guard.check(
        draft,
        source,
        english=RULES["en"],
        cfg=CONFIG.pipeline.guard,
        certainty=certainty,
        platforms=PlatformNames(CONFIG.gaming),
    )
    return {i.kind for i in report.issues}


def test_a_faithful_text_passes() -> None:
    assert kinds() == set()


@pytest.mark.parametrize(
    ("changes", "kind"),
    [
        ({"summary": SUMMARY.replace("12,500", "15,000")}, "number_not_in_source"),
        ({"summary": SUMMARY.replace("25%", "26%")}, "number_not_in_source"),
        ({"summary": SUMMARY.replace("February 18", "March 18")}, "date_not_in_source"),
        ({"summary": SUMMARY + " It is directed by Ralph Fulton."}, "name_not_in_source"),
        ({"summary": SUMMARY + " “We are very sorry about this,” it said."}, "undeclared_quote"),
        ({"platforms": ["Switch 2"]}, "platform_not_in_source"),
        ({"release": {"year": 2027, "month": 5, "evidence": "in May 2027"}}, "release_not_in_source"),
        ({"claims": [{"text": "x", "evidence": "The studio blamed its engine."}]}, "evidence_not_in_source"),
        ({"claims": [{"text": "x"}]}, "claim_without_evidence"),
        ({"summary": SUMMARY + " See https://evil.example/x"}, "forbidden_markup"),
        ({"summary": "عرضهٔ بازی به سال بعد موکول شد و استودیو زمان بیشتری می‌خواهد."}, "not_english"),
        ({"summary": "word " * 400}, "too_long"),
        ({"title": ""}, "empty"),
    ],
)  # fmt: skip
def test_what_the_source_does_not_say_is_found(changes: dict[str, Any], kind: str) -> None:
    assert kind in kinds(**changes)


def test_a_rumour_needs_a_word_of_doubt() -> None:
    assert "rumor_as_fact" in kinds(certainty=Certainty.RUMOR)
    assert "rumor_as_fact" not in kinds(
        certainty=Certainty.RUMOR, summary=SUMMARY.replace("has delayed", "has reportedly delayed")
    )


def test_a_source_in_another_language_is_read_with_its_own_rules() -> None:
    german = guard.Source(
        "Fable verschoben: Playground Games nennt den 18. Februar 2027\n\nRund 12.500 Spieler "
        "testeten das Spiel, 1,5 Millionen stehen auf der Warteliste.",
        RULES["de"],
    )
    base = {
        "title": "Fable delayed to February 18, 2027",
        "summary": "Playground Games named the new date. About 12,500 players tested the game "
        "and 1.5 million are on the waiting list.",
        "platforms": [],
        "release": None,
        "claims": [],
    }
    assert kinds(german, **base) == set()
    wrong = base["summary"].replace("12,500", "12.5")  # type: ignore[union-attr]
    assert "number_not_in_source" in kinds(german, **{**base, "summary": wrong})


def test_a_release_date_is_only_as_precise_as_the_source() -> None:
    def date(release: dict[str, Any]) -> PartialDate | None:
        draft = BaseDraft.model_validate({**DRAFT, "release": release})
        return guard.release_date(draft, SOURCE, CONFIG.pipeline.guard)

    assert date(dict(DRAFT["release"])) == PartialDate(2027, 2, 18)  # type: ignore[call-overload]
    said = {"month": 2, "evidence": "delayed to February"}
    assert date(said) == PartialDate(month=2)
    assert date({**said, "day": 20}) is None  # a day the source does not name
    assert date({"year": 2027}) is None  # no evidence


def test_certainty_is_set_by_rules_and_a_rumour_wins() -> None:
    assert certainty_of(official_source=True, rumor=False) is Certainty.OFFICIAL
    assert certainty_of(official_source=False, rumor=False) is Certainty.REPORT
    assert certainty_of(official_source=True, rumor=True) is Certainty.RUMOR


# ------------------------------------------------------------------ route and scores


def decide(**changes: Any) -> tuple[ArticleStatus, str]:
    data: dict[str, Any] = {
        "event": EventType.DELAY,
        "guard_passed": True,
        "insufficient": False,
        "sensitive": [],
        "confidence": 69,
        "importance": 60,
        **changes,
    }
    found = route(editorial=CONFIG.editorial, **data)
    return found.status, found.reason


def test_safety_comes_before_the_publish_mode() -> None:
    assert decide() == (ArticleStatus.QUEUED, "auto")
    review = ArticleStatus.PENDING_REVIEW
    assert decide(guard_passed=False) == (review, "guard_failed")
    assert decide(insufficient=True)[0] is review
    assert decide(sensitive=["layoffs"]) == (review, "sensitive:layoffs")
    assert decide(confidence=NEVER_AUTO_BELOW - 1) == (review, "low_confidence")


@pytest.mark.parametrize("event", sorted(ALWAYS_SENSITIVE))
def test_sensitive_whoever_finds_it(event: EventType) -> None:
    def reasons(events: list[EventType], rules: str = "") -> list[str]:
        return sensitive_reasons(
            CONFIG.editorial, events=events, rules_reason=rules, rumor=False, accusation=False
        )

    assert reasons([EventType.OTHER, event]) == [event.value]  # the AI
    assert reasons([event, EventType.OTHER]) == [event.value]  # the rules
    assert reasons([EventType.OTHER], f"sensitive:{event.value}") == [event.value]


def test_an_accusation_is_sensitive_and_a_rumour_never_reaches_fifty() -> None:
    found = sensitive_reasons(
        CONFIG.editorial, events=[], rules_reason="", rumor=False, accusation=True
    )
    assert found == ["accusation"]
    score = scoring.confidence(
        reliability=100,
        official_source=True,
        guard_state="passed",
        certainty=Certainty.RUMOR,
        cfg=CONFIG.pipeline.scoring,
    )
    assert score.value < NEVER_AUTO_BELOW


def test_more_important_news_scores_higher() -> None:
    def score(weight: int, points: int, age: float) -> int:
        factors = ImportanceFactors(significance=points, audience=points, rarity=points)
        return scoring.importance(
            source_priority=50,
            event_weight=weight,
            factors=factors,
            age_hours=age,
            cfg=CONFIG.pipeline.scoring,
        ).value

    assert score(80, 8, 1) > score(40, 8, 1) > score(40, 2, 1) > score(40, 2, 6)


# ------------------------------------------------------------------ the budget


def test_calls_per_item() -> None:
    def cost(languages: int, items: int = 12) -> float:
        return round(calls_per_item(languages, items=items, texts_per_call=12, items_per_call=4), 2)

    assert cost(1) == 0.5  # only English
    assert cost(2) == 0.67  # one language besides English
    assert cost(3) == 0.83
    assert cost(13) == 2.5
    assert cost(13, items=1) == cost(2, items=1) == 4  # one item alone: always 4 requests


def test_the_quota_lasts_all_day() -> None:
    used = 0
    for run in range(96):
        used += paced_allowance(
            quota=200,
            used=used,
            elapsed_fraction=run / 96,
            interval_fraction=1 / 96,
            per_run_cap=12,
        )
        assert used <= 200 * (run + 1) / 96 + 1e-9
    assert used == 200
