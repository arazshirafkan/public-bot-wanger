"""Phase 2 pure parts: guard, transfer levels, glossary, scoring, routing, Persian templates."""

from __future__ import annotations

from pathlib import Path

import pytest

from wanger_sports.config.loader import load_config
from wanger_sports.config.models import EditorialFile, GuardConfig, ScoringConfig, SensitiveConfig
from wanger_sports.domain import guard, transfer
from wanger_sports.domain.editorial import reason_fa, route, sensitive_reasons
from wanger_sports.domain.enums import ArticleStatus, EventType, SourceType
from wanger_sports.domain.glossary import Glossary, Name
from wanger_sports.domain.quota import paced_allowance
from wanger_sports.domain.scoring import confidence, importance, label
from wanger_sports.domain.summary import ImportanceFactors, SummaryDraft
from wanger_sports.formatting.telegram_html import utf16_len
from wanger_sports.formatting.templates_fa import (
    UNKNOWN_RETURN,
    FaPost,
    ReviewCard,
    render_fa_post,
    render_review_card,
    template_of,
)

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (
    "Arsenal beat Chelsea 2-1 at the Emirates on Saturday. Bukayo Saka scored twice. "
    'Mikel Arteta said: "We showed character today."'
)


def draft(**changes: object) -> SummaryDraft:
    data: dict[str, object] = {
        "title": "آرسنال چلسی را شکست داد",
        "summary": "آرسنال روز شنبه چلسی را ۲ بر ۱ برد و بوکایو ساکا (Bukayo Saka) دو گل زد.",
        "event_type": "match_result",
        "entities": [{"fa": "بوکایو ساکا", "original": "Bukayo Saka", "type": "player"}],
        "claims": [{"text": "آرسنال برد", "evidence": "Arsenal beat Chelsea 2-1 at the Emirates"}],
    }
    data.update(changes)
    return SummaryDraft.model_validate(data)


# ------------------------------------------------------------------ guard (A6)


def test_a_faithful_draft_passes() -> None:
    assert guard.check(draft(), SOURCE, GuardConfig()).passed


@pytest.mark.parametrize(
    ("changes", "kind"),
    [
        ({"summary": "آرسنال چلسی را ۳ بر ۱ برد."}, "number_not_in_source"),
        ({"summary": "آرسنال برد و Martin Odegaard گل زد."}, "name_not_in_source"),
        ({"summary": "آرتتا گفت: «ما قهرمان می‌شویم»."}, "undeclared_quote"),
        (
            {"claims": [{"text": "ساکا گل زد", "evidence": "Saka scored a hat-trick"}]},
            "evidence_not_in_source",
        ),
        (
            {"transfer": {"level": "official", "evidence": "Saka has signed a new deal"}},
            "evidence_not_in_source",
        ),
        ({"summary": "Arsenal beat Chelsea in a great game at home today."}, "not_persian"),
    ],
)
def test_the_guard_catches_invented_facts(changes: dict[str, object], kind: str) -> None:
    report = guard.check(draft(**changes), SOURCE, GuardConfig())
    assert kind in {i.kind for i in report.issues}, report.as_dict()


def test_a_verified_name_must_keep_its_spelling() -> None:
    names = {"bukayo saka": "بوکایو ساکا"}
    assert guard.check(draft(), SOURCE, GuardConfig(), names).passed
    wrong = draft(
        summary="آرسنال روز شنبه چلسی را ۲ بر ۱ برد و ساکای جوان دو گل زد.",
        entities=[{"fa": "ساکای جوان", "original": "Bukayo Saka", "type": "player"}],
    )
    report = guard.check(wrong, SOURCE, GuardConfig(), names)
    assert [i.kind for i in report.issues] == ["glossary_mismatch"]


# ------------------------------------------------------------------ transfers (C6)


@pytest.mark.parametrize(
    ("proposed", "evidence", "level", "event"),
    [
        ("official", "Chelsea have officially announced the signing of X.", "official", "transfer"),
        ("official", "Chelsea are interested in signing X.", "rumor", "transfer_rumor"),
        ("official", "X could join Chelsea, sources say.", "rumor", "transfer_rumor"),
        ("official", "Chelsea have agreed a deal for X, medical next week.", "agreement",
         "transfer_rumor"),
        ("agreement", "X is close to joining Chelsea.", "strong_report", "transfer_rumor"),
        ("rumor", "Chelsea officially announced X.", "rumor", "transfer_rumor"),  # never raised
        ("official", "", "rumor", "transfer_rumor"),
    ],
)  # fmt: skip
def test_transfer_levels_are_only_lowered(
    proposed: str, evidence: str, level: str, event: str
) -> None:
    checked = transfer.check(proposed, evidence)
    assert (checked.level, checked.event_type.value) == (level, event)
    assert checked.lowered_from == (proposed if proposed != level else None)


# ------------------------------------------------------------------ glossary (C3)


def test_glossary_finds_names_and_prefers_verified_entries() -> None:
    glossary = Glossary(
        [
            Name("Erling Haaland", "ارلینگ هالند", "player", True, aliases=("Haaland",)),
            Name("Haaland", "هالاند", "player", False),
            Name("Manchester City", "منچسترسیتی", "team", False, aliases=("Man City",)),
        ]
    )
    found = glossary.find("Haaland scored again for Man City on Sunday.")
    assert [n.original for n in found] == ["Erling Haaland", "Manchester City"]
    assert glossary.verified_map(found) == {
        "erling haaland": "ارلینگ هالند",
        "haaland": "ارلینگ هالند",
    }
    assert glossary.find("Arsenal won") == []


def test_the_shipped_glossary_holds_only_proposals() -> None:
    config = load_config(ROOT / "config", env={})
    assert config.glossary.names
    assert not any(n.verified for n in config.glossary.names)  # only the owner verifies


# ------------------------------------------------------------------ scoring


def test_confidence_is_capped_for_one_source_and_a_failed_guard() -> None:
    cfg = ScoringConfig()
    official = confidence(
        reliability=95, source_type=SourceType.OFFICIAL_CLUB, guard_state="passed", cfg=cfg
    )
    assert official.breakdown["raw"] > 69 and official.value == 69
    failed = confidence(
        reliability=95, source_type=SourceType.OFFICIAL_CLUB, guard_state="failed", cfg=cfg
    )
    assert failed.value == 49 and failed.breakdown["caps"] == ["guard_failed"]
    assert label(69, cfg) == "preliminary" and label(49, cfg) == "unconfirmed"
    with pytest.raises(ValueError):
        confidence(reliability=50, source_type=None, guard_state="??", cfg=cfg)


def test_importance_uses_competition_ai_factors_and_recency() -> None:
    cfg = ScoringConfig()
    final = importance(
        source_priority=60,
        sport_weight=100,
        competition_weight=100,
        factors=ImportanceFactors(significance=10, stage=10, international_scope=10, rarity=5),
        age_hours=0.5,
        cfg=cfg,
    )
    friendly = importance(
        source_priority=60,
        sport_weight=100,
        competition_weight=20,
        factors=ImportanceFactors(significance=2),
        age_hours=5.5,
        cfg=cfg,
    )
    assert final.value > friendly.value
    assert final.breakdown["components"]["recency"] == 100
    assert friendly.breakdown["components"]["recency"] < 20


def test_the_daily_quota_is_paced_over_the_day() -> None:
    args = {"quota": 200, "interval_fraction": 15 / 1440, "per_run_cap": 12}
    assert paced_allowance(used=0, elapsed_fraction=0.0, **args) == 2
    assert paced_allowance(used=0, elapsed_fraction=0.5, **args) == 12
    assert paced_allowance(used=100, elapsed_fraction=0.5, **args) == 2
    assert paced_allowance(used=200, elapsed_fraction=0.99, **args) == 0


# ------------------------------------------------------------------ routing (C9)


def editorial(**changes: object) -> EditorialFile:
    return load_config(ROOT / "config", env={}).editorial.model_copy(update=changes)


def test_safety_reasons_win_over_the_mode() -> None:
    ed = editorial(default_mode="auto", modes={})
    base = {
        "editorial": ed,
        "event_type": "match_result",
        "guard_passed": True,
        "insufficient": False,
        "sensitive": [],
        "confidence": 69,
        "importance": 60,
    }
    assert route(**base).status is ArticleStatus.QUEUED  # type: ignore[arg-type]
    for change, reason in [
        ({"guard_passed": False}, "guard_failed"),
        ({"insufficient": True}, "insufficient_information"),
        ({"sensitive": ["event:injury"]}, "sensitive:event:injury"),
        ({"confidence": 49}, "low_confidence"),
    ]:
        result = route(**{**base, **change})  # type: ignore[arg-type]
        assert (result.status, result.reason) == (ArticleStatus.PENDING_REVIEW, reason)
    manual = editorial(default_mode="manual", modes={})
    assert route(**{**base, "editorial": manual}).status is ArticleStatus.HELD  # type: ignore[arg-type]


def test_c9_sensitive_types_keywords_and_very_important_news() -> None:
    ed = editorial()
    assert sensitive_reasons(ed, event_type="transfer_rumor", importance=10, source_text="x") == [
        "event:transfer_rumor"
    ]
    assert "very_important" in sensitive_reasons(
        ed, event_type="match_result", importance=95, source_text="x"
    )
    found = sensitive_reasons(
        ed,
        event_type="team_news",
        importance=10,
        source_text="The striker was charged with assault",
    )
    assert found and found[0].startswith("keywords:")
    assert reason_fa("sensitive:event:death_obituary;very_important") == (
        "حساس — درگذشت، خبر بسیار مهم"
    )


def test_the_c9_minimum_cannot_be_removed() -> None:
    with pytest.raises(ValueError, match="C9"):
        SensitiveConfig(event_types=[EventType.INJURY])


# ------------------------------------------------------------------ templates (C14)


def post(**changes: object) -> FaPost:
    data: dict[str, object] = {
        "title": "آرسنال <چلسی> را برد",
        "summary": "پاراگراف اول & دوم.\n\nپاراگراف دوم.",
        "source_name": "BBC <Sport>",
        "url": "https://www.bbc.co.uk/sport/1",
        "event_type": "match_result",
        "sport": "football",
        "confidence_label": "preliminary",
        "hashtags": ["فوتبال", "لیگ برتر انگلیس", "نتیجه", "چهارمی"],
        "competition_fa": "لیگ برتر انگلیس",
    }
    data.update(changes)
    return FaPost(**data)  # type: ignore[arg-type]


def test_result_template_is_escaped_with_three_hashtags() -> None:
    text = render_fa_post(post())
    assert text.startswith("⚽ <b>آرسنال &lt;چلسی&gt; را برد</b>")
    assert "پاراگراف اول &amp; دوم." in text
    assert "🏆 لیگ برتر انگلیس" in text
    assert "📌 وضعیت: گزارش اولیه" in text
    assert "📰 منبع: BBC &lt;Sport&gt;" in text
    assert '<a href="https://www.bbc.co.uk/sport/1">www.bbc.co.uk</a>' in text
    assert text.endswith("#فوتبال #لیگ_برتر_انگلیس #نتیجه")


def test_transfer_injury_and_breaking_templates() -> None:
    rumour = render_fa_post(post(event_type="transfer_rumor", transfer_level="rumor"))
    assert rumour.startswith("🔄") and "📊 سطح اطمینان: 🔴 شایعه" in rumour
    assert "🏆" not in rumour
    official = render_fa_post(post(event_type="transfer", transfer_level="official"))
    assert "🔵 رسمی" in official
    injury = render_fa_post(post(event_type="injury"))
    assert injury.startswith("🏥") and f"⏳ زمان بازگشت: {UNKNOWN_RETURN}" in injury
    dated = render_fa_post(post(event_type="injury", injury_return="دو هفته"))
    assert "⏳ زمان بازگشت: دو هفته" in dated
    breaking = render_fa_post(post(breaking=True))
    assert breaking.startswith("🚨 <b>فوری | ")
    assert template_of(post(event_type="press_conference")) == "normal"
    assert render_fa_post(post(event_type="other")).startswith("📰")


def test_a_long_post_keeps_its_source_and_link() -> None:
    text = render_fa_post(post(summary="خبر " * 3000, key_points=["نکته"] * 3), limit=1024)
    assert utf16_len(text) <= 1024
    assert "📰 منبع:" in text and "<a href=" in text


def test_review_card_shows_reason_issues_and_the_exact_post() -> None:
    preview = render_fa_post(post())
    card = render_review_card(
        ReviewCard(
            article_id=12,
            reason="حساس — محرومیت",
            importance=71,
            confidence=49,
            confidence_label="unconfirmed",
            source_name="ESPN",
            sport_fa="فوتبال",
            event_fa="محرومیت",
            issues=["عدد در منبع نیست: 3"],
            preview=preview,
            original_title="Player <banned>",
            original_url="https://espn.example/x",
            transfer_note=None,
            names_to_check=["Saka → ساکا (#4)"],
        ),
        2500,
    )
    assert "بررسی خبر #۱۲" in card and "اطمینان: ۴۹ (تأییدنشده)" in card
    assert "عدد در منبع نیست" in card and preview in card
    assert "Player &lt;banned&gt;" in card and "Saka → ساکا (#4)" in card
