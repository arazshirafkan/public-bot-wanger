"""The rule-based classification: real headlines, sensitive news, forbidden content, platforms."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from wanger_gaming.config.loader import load_config
from wanger_gaming.config.models import GamingFile
from wanger_gaming.domain.enums import ALWAYS_SENSITIVE, Decision, EventType, SourceScope
from wanger_gaming.domain.gaming import GamingClassification, GamingClassifier

from .conftest import ROOT, make_config

CONFIG = make_config()
RULES = GamingClassifier(CONFIG.gaming, CONFIG.pipeline.classification)
SOURCES = {s.id: s for s in load_config(ROOT / "config", env={}).sources.sources}
REAL: list[dict[str, Any]] = yaml.safe_load(
    (Path(__file__).parent / "fixtures" / "classified_titles.yaml").read_text("utf-8")
)["items"]


def classify(title: str, body: str = "", tags: tuple[str, ...] = (), **kw: Any) -> Any:
    kw.setdefault("scope", SourceScope.GAMING)
    return RULES.classify(title, body, tags, **kw)


@pytest.mark.parametrize("item", REAL, ids=[f"{i['src']}: {i['title'][:50]}" for i in REAL])
def test_real_headlines(item: dict[str, Any]) -> None:
    source = SOURCES[item["src"]]
    found = classify(item["title"], language=source.language, scope=source.scope)
    assert found.decision.value == item["decision"], found
    if "event" in item:
        assert found.event_type.value == item["event"], found
    if "reason" in item:
        assert found.reason == item["reason"], found


@pytest.mark.parametrize(
    ("language", "title", "event"),
    [
        ("en", "Ubisoft lays off 100 people", EventType.LAYOFFS),
        ("fr", "Ubisoft licencie 100 employés", EventType.LAYOFFS),
        ("de", "Ubisoft entlässt 100 Mitarbeiter", EventType.LAYOFFS),
        ("es", "Ubisoft despide a 100 trabajadores", EventType.LAYOFFS),
        ("ru", "Bungie уволила 200 сотрудников", EventType.LAYOFFS),
        ("fa", "تعدیل نیرو در یوبیسافت", EventType.LAYOFFS),
        ("fa", "شایعه: تاریخ انتشار بازی جدید لو رفت", EventType.RUMOR_LEAK),
        ("en", "FromSoftware studio files for bankruptcy", EventType.LEGAL),
    ],
)
def test_sensitive_news_is_held_in_every_language(
    language: str, title: str, event: EventType
) -> None:
    found = classify(title, language=language)
    assert (found.decision, found.event_type) == (Decision.HELD, event)


def test_a_sensitive_fact_in_the_text_holds_a_harmless_title() -> None:
    found = classify("Fable developer shares an update", "The studio confirmed layoffs on Monday.")
    assert found.decision is Decision.HELD and found.reason == "sensitive:layoffs"


def test_a_sensitive_event_wins_over_a_harmless_one_in_the_title() -> None:
    found = classify("Fable release date leaked by a retailer")
    assert found.decision is Decision.HELD and found.event_type is EventType.RUMOR_LEAK


@pytest.mark.parametrize(
    ("language", "title"),
    [
        ("en", "GTA 6 torrent appears on game sites"),
        ("en", "Best aimbot for Counter-Strike 2 updated"),
        ("en", "Fortnite accounts for sale with rare skins"),
        ("ru", "Скачать торрент GTA 6 на PC"),
        ("fa", "دانلود بازی با کرک سالم"),
        ("fa", "فروش اکانت قانونی بازی فورتنایت"),
    ],
)
def test_piracy_cheats_and_account_sales_are_never_published(language: str, title: str) -> None:
    found = classify(title, language=language)
    assert (found.decision, found.reason) == (Decision.FILTERED, "forbidden")


def test_a_sales_figure_is_not_a_top_list() -> None:
    assert classify("Mortal Shell 2 sales top 1 million copies").decision is Decision.PUBLISH
    assert classify("Our top 10 co-op games").reason == "listicle"


def test_forbidden_words_in_the_text_count_too() -> None:
    found = classify("Fable layoffs reported", "Get the cracked version here.")
    assert found.decision is Decision.FILTERED and found.reason == "forbidden"


def test_platforms_come_from_the_title_or_the_tags_only() -> None:
    found = classify("Fable gets a new trailer for PS5 and Switch 2", "Also on Xbox.", ("PC",))
    assert set(found.platform_names) == {"PS5", "Switch 2", "PC"}
    assert "xbox" in found.platforms and "Xbox" not in found.platform_names
    assert classify("Fable gets a new trailer").platform_names == []


def test_hashtags_are_the_series_then_platforms_and_never_more_than_three() -> None:
    found = classify("Fable is out now on PC, PS5, Xbox Series X and Switch 2")
    assert found.hashtags[0] == "Fable" and len(found.hashtags) == 3
    assert classify("A small studio announces its first game").hashtags == ["Gaming"]


def test_the_wordpress_footer_is_not_part_of_the_news() -> None:
    footer = "The post Studio opens appeared first on PlayStation Nation Leaks."
    found = classify("Studio opens a new office", f"A short text. {footer}")
    assert found.platforms == [] and found.decision is Decision.PUBLISH


def test_an_unknown_language_is_held_not_published() -> None:
    found: GamingClassification = classify("何かのゲームのニュース", language="ja")
    assert found.decision is Decision.HELD and found.reason == "unsupported_language"


def _gaming() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((ROOT / "config" / "gaming.yaml").read_text("utf-8"))
    return data


@pytest.mark.parametrize("event", sorted(ALWAYS_SENSITIVE))
def test_config_cannot_switch_off_the_human_review(event: EventType) -> None:
    data = _gaming()
    for rule in data["events"]:
        if rule["id"] == event.value:
            rule["sensitive"] = False
    with pytest.raises(ValidationError, match="must be present and sensitive"):
        GamingFile.model_validate(data)


def test_config_needs_sensitive_keywords_for_every_language() -> None:
    data = _gaming()
    next(r for r in data["events"] if r["id"] == "legal")["keywords"].pop("ru")
    with pytest.raises(ValidationError, match="no ru keywords"):
        GamingFile.model_validate(data)
