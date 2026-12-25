"""Phase 3, pure parts (docs/DECISIONS.md D-29 … D-35): event matching, independent origins,
claim verdicts and the six-state line, and the check of the AI's facts against the item's own
text. No database, no network, no AI."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from wanger_rapnews.ai.provider import FactArtist, FactClaim, FactsOutput, FactWork
from wanger_rapnews.config.models import IntelligenceConfig
from wanger_rapnews.enums import (
    ClaimKind,
    ClaimSlot,
    EntityRole,
    Reliability,
    Stance,
    Verification,
    WorkKind,
)
from wanger_rapnews.processing.claims import (
    Proof,
    event_line,
    raised,
    upgraded,
    value_key,
    verdict,
)
from wanger_rapnews.processing.classify import Classification
from wanger_rapnews.processing.facts import check_facts, still_quoted
from wanger_rapnews.processing.independence import Report, origin_index, origins
from wanger_rapnews.processing.similarity import (
    add_to_centroid,
    best_match,
    capitalised_keys,
    cosine,
    latin_names,
    match,
    name_key,
    ngram_keys,
    normalize,
)
from wanger_rapnews.processing.verification import decide
from wanger_rapnews.publishing.compose import status_label

CFG = IntelligenceConfig()
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def unit(*values: float) -> list[float]:
    return normalize(list(values))


def same(
    vector: list[float],
    centroid: list[float],
    *,
    names: tuple[str, ...] = (),
    event_names: tuple[str, ...] = (),
    hours: float = 1,
    categories: tuple[str, ...] = (),
    event_categories: tuple[str, ...] = (),
) -> bool:
    return match(
        vector=vector,
        names=names,
        categories=categories,
        when=T0 + timedelta(hours=hours),
        centroid=centroid,
        event_names=event_names,
        event_categories=event_categories,
        event_time=T0,
        cfg=CFG,
    ).same_event


# ------------------------------------------------------------------ similarity (D-29)


def test_names_have_one_key_whatever_the_spacing() -> None:
    assert name_key("هیچ‌کس") == name_key("هیچکس")  # ZWNJ or not
    assert name_key("Hich Kas") == name_key("hichkas") == "hichkas"
    assert "هیچکس" in ngram_keys("آلبوم جدید هیچ‌کس منتشر شد")
    assert "hichkas" in ngram_keys("New album by Hich Kas")  # a two-word name


def test_latin_names_are_capitalised_phrases_without_sentence_words() -> None:
    found = latin_names("The Weeknd and Kendrick Lamar dropped a single. Watch it here")
    assert found == ["Weeknd", "Kendrick Lamar"]
    assert latin_names("новый альбом Моргенштерн вышел") == ["Моргенштерн"]
    assert latin_names("آلبوم جدید منتشر شد") == []  # Persian: the registry and the AI find names


def test_a_strong_cosine_alone_is_the_same_event() -> None:
    v = unit(1, 0.02, 0)
    assert cosine(v, unit(1, 0, 0)) > CFG.strong_cosine
    assert same(v, unit(1, 0, 0))


def test_a_medium_cosine_needs_shared_names() -> None:
    v, c = unit(1, 0.45, 0), unit(1, 0, 0)
    assert CFG.min_cosine <= cosine(v, c) < CFG.strong_cosine
    assert not same(v, c)
    assert same(v, c, names=("hichkas", "sokoot"), event_names=("hichkas", "sokoot", "tehran"))


def test_far_in_time_different_categories_or_low_cosine_is_not_the_same_event() -> None:
    v = unit(1, 0, 0)
    assert not same(v, v, hours=CFG.window_hours + 1)  # outside the window
    assert not same(v, v, categories=("concert",), event_categories=("release",))
    assert same(v, v, categories=("other",), event_categories=("release",))  # «other» says nothing
    assert not same(unit(1, 1, 0), unit(1, 0, 0))  # cosine 0.71


def test_the_centroid_is_the_normalised_mean_and_the_best_score_wins() -> None:
    centroid = add_to_centroid(None, 0, [2, 0])
    assert centroid == [1.0, 0.0]
    centroid = add_to_centroid(centroid, 1, [0, 3])
    assert centroid == pytest.approx([2**-0.5, 2**-0.5])
    a = match(vector=unit(1, 0), names=(), categories=(), when=T0, centroid=unit(1, 0.01),
              event_names=(), event_categories=(), event_time=T0, cfg=CFG)  # fmt: skip
    b = match(vector=unit(1, 0), names=(), categories=(), when=T0, centroid=unit(1, 0.2),
              event_names=(), event_categories=(), event_time=T0, cfg=CFG)  # fmt: skip
    assert best_match([("b", b), ("a", a)]) == ("a", a)
    far = match(vector=unit(1, 0), names=(), categories=(), when=T0, centroid=unit(0, 1),
                event_names=(), event_categories=(), event_time=T0, cfg=CFG)  # fmt: skip
    assert best_match([("x", far)]) is None


# ------------------------------------------------------------------ independence (D-35)


def test_one_channel_its_forwards_and_copies_are_one_origin() -> None:
    reports = [
        Report(1, "chat:-100", Reliability.MEDIUM),
        Report(2, "chat:-100", Reliability.MEDIUM),  # the same channel again
        Report(3, "chat:-200", Reliability.MEDIUM, forwarded_from=-100),  # a forward of it
        Report(4, "site:a.example", Reliability.HIGH, simhash=0b1111_0000),
        Report(5, "site:b.example", Reliability.MEDIUM, simhash=0b1111_0011),  # 2 bits: a copy
        Report(6, "site:c.example", Reliability.MEDIUM, simhash=0b0000_1111),  # its own text
    ]
    groups = origins(reports, CFG.syndication_max_distance)
    assert sorted(sorted(g.member_ids) for g in groups) == [[1, 2, 3], [4, 5], [6]]
    group = groups[origin_index(5, groups) or 0]
    assert group.reliability is Reliability.HIGH  # the most reliable report speaks for it


def test_a_post_forwarded_from_its_own_channel_is_not_tied_to_others() -> None:
    reports = [
        Report(1, "chat:-100", Reliability.MEDIUM, forwarded_from=-100),
        Report(2, "chat:-200", Reliability.MEDIUM),
    ]
    assert len(origins(reports, CFG.syndication_max_distance)) == 2


# ------------------------------------------------------------------ claims (D-32, D-33)


def proof(
    member: int,
    origin: int,
    *,
    reliability: Reliability = Reliability.MEDIUM,
    stance: Stance = Stance.SUPPORTS,
    value: str | None = None,
    hedged: bool = False,
) -> Proof:
    return Proof(member, origin, reliability, stance, value_key(value), hedged)


def status(slot: ClaimSlot, *proofs: Proof) -> Verification:
    return verdict(slot, proofs, CFG).status


def test_the_six_states() -> None:
    happened = ClaimSlot.HAPPENED
    assert status(happened, proof(1, 0)) is Verification.REPORTED
    assert status(happened, proof(1, 0), proof(2, 1)) is Verification.CONFIRMED
    assert status(happened, proof(1, 0, reliability=Reliability.OFFICIAL)) is Verification.OFFICIAL
    assert status(happened, proof(1, 0, hedged=True)) is Verification.RUMOR
    assert status(happened, proof(1, 0, reliability=Reliability.LOW)) is Verification.UNVERIFIED
    assert status(happened) is Verification.UNVERIFIED
    assert (
        status(happened, proof(1, 0), proof(2, 1, stance=Stance.DENIES)) is Verification.CONFLICTING
    )


def test_one_origin_never_confirms_by_itself() -> None:
    """Spec §11: «یک منبع به‌تنهایی هیچ ادعایی را تأیید نمی‌کند» — two posts of one origin."""
    assert status(ClaimSlot.HAPPENED, proof(1, 0), proof(2, 0)) is Verification.REPORTED
    low_and_medium = status(
        ClaimSlot.HAPPENED, proof(1, 0), proof(2, 1, reliability=Reliability.LOW)
    )
    assert low_and_medium is Verification.REPORTED  # a low source does not confirm
    hedged = status(ClaimSlot.HAPPENED, proof(1, 0), proof(2, 1, hedged=True))
    assert hedged is Verification.REPORTED  # «گفته می‌شود» is not a second statement


def test_different_dates_or_numbers_conflict_other_values_are_versions() -> None:
    date = ClaimSlot.DATE
    assert value_key("۲۰ آذر") == value_key("20 آذر")  # Persian and Latin digits
    assert status(date, proof(1, 0, value="۲۰ آذر"), proof(2, 1, value="20 آذر")) is (
        Verification.CONFIRMED
    )
    assert status(date, proof(1, 0, value="۲۰ آذر"), proof(2, 1, value="۲۲ آذر")) is (
        Verification.CONFLICTING
    )
    # different words are not comparable: «جمعه» and «۲۰ آذر» may both be right
    assert status(date, proof(1, 0, value="جمعه"), proof(2, 1, value="۲۰ آذر")) is (
        Verification.CONFIRMED
    )
    title = ClaimSlot.TITLE  # free text: kept as versions, never called a conflict
    found = verdict(title, [proof(1, 0, value="سکوت"), proof(2, 1, value="سکوت ۲")], CFG)
    assert found.status is Verification.CONFIRMED and len(found.versions) == 2


def test_the_event_line_and_the_raised_post_line() -> None:
    claims = [
        ("release:happened", True, Verification.CONFIRMED),
        ("release:date", False, Verification.REPORTED),
    ]
    assert event_line(claims).line is Verification.CONFIRMED
    conflict = [*claims, ("release:title", False, Verification.CONFLICTING)]
    assert event_line(conflict).line is Verification.CONFLICTING
    assert event_line(conflict).conflicts == ("release:title",)
    assert event_line([]).line is None
    # raised, never lowered; a conflict is not a line
    assert upgraded("unverified", "confirmed") is Verification.CONFIRMED
    assert upgraded("official", "confirmed") is Verification.OFFICIAL
    assert upgraded("confirmed", "reported") is Verification.CONFIRMED
    assert upgraded("reported", "conflicting") is Verification.REPORTED
    assert upgraded("rumor", "unverified") is Verification.RUMOR
    # one origin never raises its own line above decide()'s
    assert raised("unverified", "reported", 1) is Verification.UNVERIFIED
    assert raised("unverified", "reported", 2) is Verification.REPORTED


def test_decide_never_shows_conflicting_from_one_source() -> None:
    assert decide(Classification(), Verification.CONFLICTING) is Verification.UNVERIFIED


def test_status_icons_come_after_the_label() -> None:
    assert status_label("confirmed", icons=True) == "تأییدشده 🔵"
    assert status_label("conflicting", icons=True).endswith("⚠️")
    assert status_label("unverified") == "تأییدنشده"
    icons = {v: v.icon for v in Verification}
    assert icons[Verification.OFFICIAL] == "🟢" and icons[Verification.RUMOR] == "🟠"


# ------------------------------------------------------------------ facts (D-32, D-34)

TEXT = (
    "رپر محبوب هیچ‌کس آلبوم جدیدش «سکوت» را با همکاری لیبل ۰۲۱ منتشر کرد. "
    "به گفته‌ی مدیر برنامه‌هایش، کنسرت رونمایی ۲۰ آذر در تهران برگزار می‌شود."
)


def claim(**values: object) -> FactClaim:
    base: dict[str, object] = {
        "kind": ClaimKind.RELEASE,
        "slot": ClaimSlot.HAPPENED,
        "quote": "آلبوم جدیدش «سکوت» را با همکاری لیبل ۰۲۱ منتشر کرد",
    }
    return FactClaim.model_validate({**base, **values})


def check(output: FactsOutput, *, rumor: bool = False, text: str = TEXT) -> object:
    return check_facts(output, text, rumor_in_text=rumor, cfg=CFG)


def test_verbatim_names_and_claims_are_kept() -> None:
    output = FactsOutput(
        artists=[FactArtist(name="هیچکس", role=EntityRole.MAIN)],  # without the ZWNJ
        labels=["۰۲۱"],
        works=[FactWork(title="سکوت", kind=WorkKind.ALBUM, artist="هیچ‌کس")],
        claims=[
            claim(main=True),
            claim(kind=ClaimKind.CONCERT, slot=ClaimSlot.DATE, value="۲۰ آذر",
                  quote="کنسرت رونمایی ۲۰ آذر در تهران برگزار می‌شود",
                  attributed_to="مدیر برنامه‌هایش"),
        ],
    )  # fmt: skip
    facts = check_facts(output, TEXT, rumor_in_text=False, cfg=CFG)
    assert facts.artists == [("هیچکس", EntityRole.MAIN)]
    assert facts.labels == ["۰۲۱"] and facts.works == [("سکوت", WorkKind.ALBUM, "هیچ‌کس")]
    assert [c.key for c in facts.claims] == ["release:happened", "concert:date"]
    assert facts.claims[0].main and not facts.claims[1].main
    assert facts.claims[1].value_key == value_key("20 آذر")
    assert facts.claims[1].attributed_to == "مدیر برنامه‌هایش"
    assert facts.dropped == []


def test_invented_facts_are_dropped() -> None:
    """Golden rule 2: a name, a quote, a value or an attribution the text does not have."""
    output = FactsOutput(
        artists=[FactArtist(name="یاس")],  # not in the text
        labels=["Universal"],
        works=[FactWork(title="آلبوم طلایی", kind=WorkKind.ALBUM)],
        claims=[
            claim(quote="هیچ‌کس اعلام کرد که بازنشسته می‌شود"),  # an invented quote
            claim(slot=ClaimSlot.DATE, value="۲۵ آذر"),  # the value is not in its quote
            claim(slot=ClaimSlot.TITLE),  # a slot that needs a value, without one
            claim(kind=ClaimKind.CONCERT, attributed_to="خبرگزاری فارس"),  # who said it: invented
        ],
    )
    facts = check_facts(output, TEXT, rumor_in_text=False, cfg=CFG)
    assert facts.artists == [] and facts.labels == [] and facts.works == []
    assert [c.key for c in facts.claims] == ["concert:happened"]
    assert facts.claims[0].attributed_to is None
    assert len(facts.dropped) == 7


def test_rumour_words_in_the_text_make_every_claim_a_rumour() -> None:
    facts = check_facts(FactsOutput(claims=[claim()]), TEXT, rumor_in_text=True, cfg=CFG)
    assert facts.claims[0].hedged
    found = verdict(
        ClaimSlot.HAPPENED,
        [Proof(1, 0, Reliability.MEDIUM, Stance.SUPPORTS, None, facts.claims[0].hedged)],
        CFG,
    )
    assert found.status is Verification.RUMOR


def test_one_claim_per_slot_the_main_one_wins_and_the_limit_holds() -> None:
    output = FactsOutput(
        claims=[
            claim(quote="رپر محبوب هیچ‌کس آلبوم جدیدش"),
            claim(main=True),
            claim(main=True, kind=ClaimKind.LABEL),
        ]
    )
    facts = check_facts(output, TEXT, rumor_in_text=False, cfg=CFG)
    assert [c.key for c in facts.claims] == ["release:happened", "label:happened"]
    assert facts.claims[0].quote.startswith("آلبوم جدیدش")  # the main one
    assert [c.main for c in facts.claims] == [True, False]  # one main claim
    small = IntelligenceConfig(max_claims=1)
    assert len(check_facts(output, TEXT, rumor_in_text=False, cfg=small).claims) == 1


def test_what_an_edited_text_still_quotes() -> None:
    """D-56: word for word, a ZWNJ written as a space or not at all; nothing proves nothing."""
    text = "هیچ‌کس با «سکوت» برگشت و کنسرت تهران را خبر داد"
    assert still_quoted(
        text,
        ["هیچ کس با «سکوت» برگشت", "کنسرت تهران", "آلبوم «سکوت» منتشر شد", "", None],
    ) == [True, True, False, False, False]


def test_the_words_a_text_writes_capitalised() -> None:
    """D-63: a registry spelling is found without the AI only where the text capitalises it."""
    headline = capitalised_keys("Hichkas Releases New Album Tonight")
    assert {"hichkas", "hichkasreleases", "newalbum"} <= headline  # title case is fine
    assert "hichkas" not in capitalised_keys("ترک تازه با نام hichkas style")
    assert "hichkas" in capitalised_keys("آلبوم تازهٔ Hichkas امروز منتشر شد")
    assert "hichkas" in capitalised_keys("کانال @Hichkas")
    assert "hichkas" not in capitalised_keys("لینک https://t.me/Hichkas")  # a link is no text
    assert {"21savage", "aaprocky", "скриптонит"} <= capitalised_keys(
        "21 Savage, A$AP Rocky и Скриптонит"
    )
    assert "lilwayne" not in capitalised_keys("Lil wayne")  # every cased word capitalised
    assert capitalised_keys("هیچ‌کس نمی‌داند ۲۱") == set()  # Persian has no capitals
