"""Phase 3 pure rules: story matching, independent sources, contradictions, upgrades, claims,
confidence with several sources, and the Phase 3 template parts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from wanger_sports.config.models import ScoringConfig
from wanger_sports.domain import stories as st
from wanger_sports.domain.enums import SourceType
from wanger_sports.domain.scoring import confidence, story_inputs
from wanger_sports.domain.summary import SummaryDraft
from wanger_sports.formatting.templates_fa import FaPost, contradiction_line, render_fa_post
from wanger_sports.services.stories import lowered_transfer_type

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
RULES = st.MatchRules()


def view(story_id: int = 1, **kw: object) -> st.StoryView:
    data: dict[str, object] = {
        "story_id": story_id,
        "sport": "football",
        "family": "transfer",
        "names": frozenset({"mbappe", "chelsea", "real madrid"}),
        "words": frozenset({"chelsea", "sign", "mbappe"}),
        "player_key": "mbappe",
        "last_updated": NOW,
        **kw,
    }
    return st.StoryView(**data)  # type: ignore[arg-type]


def cand(**kw: object) -> st.Candidate:
    data: dict[str, object] = {
        "sport": "football",
        "family": "transfer",
        "names": frozenset({"mbappe", "chelsea"}),
        "words": frozenset({"mbappe", "medical", "chelsea"}),
        "player_key": "mbappe",
        "at": NOW + timedelta(hours=2),
        **kw,
    }
    return st.Candidate(**data)  # type: ignore[arg-type]


# ------------------------------------------------------------------ matching


def test_same_names_same_family_match() -> None:
    found = st.match(cand(), [view()], RULES)
    assert found is not None and found.story_id == 1 and found.shared_names == 2


def test_no_match_outside_window_family_sport_or_player() -> None:
    assert st.match(cand(at=NOW + timedelta(hours=40)), [view()], RULES) is None
    assert st.match(cand(family="injury"), [view()], RULES) is None
    assert st.match(cand(sport="basketball"), [view()], RULES) is None
    # a transfer story is about ONE player
    assert st.match(cand(player_key="haaland"), [view()], RULES) is None


def test_before_ai_any_family_and_best_story_wins() -> None:
    weak = view(2, names=frozenset({"chelsea"}), words=frozenset({"chelsea", "win"}))
    found = st.match(cand(family=None, player_key=None), [weak, view()], RULES)
    assert found is not None and found.story_id == 1


def test_one_name_needs_similar_title() -> None:
    one = cand(names=frozenset({"chelsea"}), words=frozenset({"chelsea", "stadium", "plan"}))
    assert st.match(one, [view()], RULES) is None


def test_family_and_helpers() -> None:
    assert st.family("transfer_rumor") == st.family("transfer") == "transfer"
    assert st.family("match_report") == "match"
    assert st.family(None) == "other"
    assert st.scores_in("Arsenal 2-1 Chelsea, then ۳:۰ later") == {"2-1", "3-0"}
    assert st.scores_in("in the 2024-25 season") == set()  # a season is not a score
    assert st.name_keys(["Kylian Mbappé", "PSG", "ab"]) >= {"psg"}
    assert st.jaccard(set(), {"a"}) == 0.0


# ------------------------------------------------------------------ independence


def rep(i: int, group: str, text: str, primary: bool = False, rel: int = 80) -> st.Report:
    return st.Report(i, f"s{i}", group, rel, primary, text)


def test_owner_group_and_syndication_are_one_origin() -> None:
    agency = "Chelsea have agreed a fee with Real Madrid for Kylian Mbappe, sources say today"
    groups = st.origins(
        [
            rep(1, "a", agency),
            rep(2, "b", agency),  # the same agency copy on another site
            rep(3, "a", "A completely different text from the same newsroom"),
            rep(4, "c", "Mbappe to Chelsea: the clubs are close, says a newspaper", primary=True),
        ]
    )
    assert len(groups) == 2
    assert groups[0][0].article_id == 4  # the official / most reliable origin first


# ------------------------------------------------------------------ contradictions, upgrades


def facts(i: int, **kw: object) -> st.Facts:
    return st.Facts(article_id=i, source_name=f"S{i}", **kw)  # type: ignore[arg-type]


def test_contradictions_are_listed_never_resolved() -> None:
    a = facts(1, fee="€50 million", expected_return="2 weeks", scores=frozenset({"2-1"}))
    b = facts(2, fee="€60 million", expected_return="one month", scores=frozenset({"1-1"}))
    found = {c.field for c in st.contradictions(a, b)}
    assert found == {"fee", "score"}  # "one month" has no number: not compared
    denial = st.contradictions(facts(1), facts(2, denial=True))
    assert denial[0].as_dict() == {
        "field": "denial",
        "a_source": "S1",
        "a_value": "گزارش",
        "b_source": "S2",
        "b_value": "تکذیب",
    }
    assert st.contradictions(facts(1, fee="50m"), facts(2, fee="50 m")) == []


def test_upgrade_needs_something_new() -> None:
    story = facts(0)
    assert st.is_upgrade("strong_report", facts(1, transfer_level="official"), story)
    assert not st.is_upgrade("official", facts(1, transfer_level="agreement"), story)
    assert st.is_upgrade(None, facts(1, expected_return="3 weeks"), story)
    assert not st.is_upgrade(None, facts(1, fee="50m"), facts(0, fee="50m"))
    assert st.may_upgrade("Chelsea officially confirm the deal")
    assert st.may_upgrade("He is out for six weeks")
    assert not st.may_upgrade("Inter beat Milan in the derby")


# ------------------------------------------------------------------ claims


def test_claim_support_and_status() -> None:
    evidence = "Mbappe will earn 30 million a year at Chelsea"
    assert st.claim_keys(evidence) >= {"30", "mbappe", "chelsea"}
    assert st.supports(evidence, "Chelsea agree to pay Mbappe 30 million per season")
    assert not st.supports(evidence, "Chelsea agree to pay Mbappe 25 million per season")
    assert not st.supports("", "anything")
    assert st.claim_status(origins_supporting=2, denied=False, has_evidence=True) == "confirmed"
    assert st.claim_status(origins_supporting=1, denied=False, has_evidence=True) == "reported"
    assert st.claim_status(origins_supporting=3, denied=True, has_evidence=True) == "denied"
    assert st.claim_status(origins_supporting=1, denied=False, has_evidence=False) == "unverified"
    assert st.player_key({"player": "Kylian Mbappé"}) and st.player_key({}) is None


# ------------------------------------------------------------------ confidence with sources


CFG = ScoringConfig()


def conf(**kw: object) -> int:
    base: dict[str, object] = {
        "reliability": 95,
        "source_type": SourceType.SPORTS_NEWS_AGENCY,
        "guard_state": "passed",
        "cfg": CFG,
    }
    return confidence(**{**base, **kw}).value  # type: ignore[arg-type]


def test_independent_sources_lift_the_caps() -> None:
    one, two, three = conf(), conf(independent_sources=2), conf(independent_sources=3)
    assert one == 69 and two == 89 and three > 89
    assert conf(official_confirmation=True) >= 95  # an official confirmation (spec C11)
    assert conf(independent_sources=3, contradicted=True) == 59
    assert conf(independent_sources=3, official_confirmation=True, guard_state="failed") == 49


def test_story_inputs_round_trip() -> None:
    score = confidence(
        reliability=80,
        source_type=None,
        guard_state="passed",
        cfg=CFG,
        independent_sources=2,
        contradicted=True,
    )
    assert story_inputs({"confidence": score.as_dict()}) == {
        "independent_sources": 2,
        "official_confirmation": False,
        "contradicted": True,
    }
    assert story_inputs(None)["independent_sources"] == 1


# ------------------------------------------------------------------ drafts and templates


def test_draft_phase3_fields_are_validated() -> None:
    draft = SummaryDraft.model_validate(
        {
            "title": "t",
            "summary": "s",
            "transfer": {"level": "official", "transfer_type": "Loan"},
            "injury": {"player": "X", "severity": "catastrophic"},
            "suspension": {"person": "Y", "reason": "red_card", "length": "3 matches"},
        }
    )
    assert draft.transfer and draft.transfer.transfer_type == "loan"
    assert draft.injury and draft.injury.severity == "unknown"
    assert draft.suspension and draft.suspension.length in draft.texts()
    assert lowered_transfer_type("official_transfer", "agreement") == "agreement"
    assert lowered_transfer_type("contract_signed", "rumor") == "rumor"
    assert lowered_transfer_type("official_transfer", "official") == "official_transfer"
    assert lowered_transfer_type("loan", "rumor") == "loan"


def post(**kw: object) -> str:
    data: dict[str, object] = {
        "title": "عنوان",
        "summary": "متن",
        "source_name": "Sky <Sports>",
        "url": "https://x.example/a",
        **kw,
    }
    return render_fa_post(FaPost(**data))  # type: ignore[arg-type]


def test_contradiction_block_sources_and_lineups() -> None:
    line = contradiction_line(
        {"field": "fee", "a_source": "A", "a_value": "50m", "b_source": "B<", "b_value": "60m"}
    )
    text = post(contradictions=[line], other_sources=2)
    assert "⚠️ <b>گزارش‌های متفاوت</b>" in text and "مبلغ: A: 50m · B&lt;: 60m" in text
    assert "(و ۲ منبع مستقل دیگر)" in text and "Sky &lt;Sports&gt;" in text
    assert "⚠️ ترکیب احتمالی" in post(event_type="lineup")
    assert "🟢 ترکیب رسمی" in post(event_type="lineup", lineup_official=True)
    assert "ترکیب" not in post(event_type="match_result")
    assert post(update=True).startswith("🔁 <b>به‌روزرسانی | عنوان</b>")
    assert post(update=True, breaking=True).startswith("🚨")


@pytest.mark.parametrize("field", ["score", "fee", "denial", "unknown_field"])
def test_contradiction_line_never_fails(field: str) -> None:
    assert contradiction_line({"field": field})


def test_aliases_of_one_name_count_once() -> None:
    groups = st.name_groups([["Mbappe", "Kylian Mbappe"], ["Kylian Mbappe"], ["Lyon"]])
    assert len(groups) == 2  # the two spellings of Mbappé are one name
    story = view(names=frozenset({"mbappe", "kylian mbappe"}), words=frozenset({"x"}))
    one_name = cand(groups=groups[:1], names=groups[0], words=frozenset({"y"}))
    assert st.match(one_name, [story], RULES) is None  # 1 name, different titles
    strict = st.MatchRules(min_title_jaccard_always=0.3)
    two = cand(words=frozenset({"other", "words"}))
    assert st.match(two, [view()], strict) is None  # names alone are not enough before AI
