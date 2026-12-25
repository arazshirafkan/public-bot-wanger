"""Phase 4, pure parts (docs/DECISIONS.md D-37 … D-41): importance, breaking news, trends,
release dates and fields, disses, and the release details of the AI's facts. No database, no
network, no AI."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from pydantic import ValidationError

from tests.conftest import ROOT
from wanger_rapnews.ai.provider import FactClaim, FactsOutput, FactWork
from wanger_rapnews.config.loader import load_config
from wanger_rapnews.config.models import (
    BreakingConfig,
    DissesConfig,
    ImportanceConfig,
    IntelligenceConfig,
    ReleasesConfig,
    TrendingConfig,
)
from wanger_rapnews.enums import (
    ClaimKind,
    ClaimSlot,
    DissKind,
    DissStatus,
    ReleaseStatus,
    Verification,
    WorkKind,
)
from wanger_rapnews.intelligence.rap import apply_admin
from wanger_rapnews.processing.classify import KeywordSet
from wanger_rapnews.processing.disses import (
    ClaimLine,
    diss_claim,
    diss_kind,
    diss_status,
    target_names,
)
from wanger_rapnews.processing.facts import check_facts
from wanger_rapnews.processing.importance import (
    BreakingCheck,
    Signals,
    breaking_refusals,
    importance,
)
from wanger_rapnews.processing.releases import (
    consolidate,
    jalali_to_gregorian,
    parse_date,
    platform_name,
    platform_of_url,
)
from wanger_rapnews.processing.trending import Count, trends
from wanger_rapnews.storage.models import Album

IMPORTANCE = ImportanceConfig(category_scores={"death": 100, "single": 50})
INTEL = IntelligenceConfig()


# ---------------------------------------------------------------- importance (D-37)
def test_importance_is_the_weighted_mean_of_the_signals_it_has() -> None:
    plain = importance(Signals(categories=("single",)), IMPORTANCE)
    # category 50 ×30, artist (default) 30 ×25, one origin 25 ×15, unverified 10 ×15 → /85
    assert plain.parts == {"category": 50, "artist": 30, "sources": 25, "verification": 10}
    assert plain.score == round((50 * 30 + 30 * 25 + 25 * 15 + 10 * 15) / 85)
    assert plain.details() == {"score": plain.score, "parts": plain.parts}
    full = importance(
        Signals(categories=("single",), source_priority=80, ai=90), IMPORTANCE
    )  # the two optional signals join the mean with their weights (5 and 10)
    assert full.score == round((2775 + 80 * 5 + 90 * 10) / 100)


def test_a_missing_signal_leaves_the_mean_it_never_counts_as_zero() -> None:
    """A COPY post has no AI score: it is not pushed down for that."""
    without = importance(Signals(categories=("single",)), IMPORTANCE).score
    zero = importance(Signals(categories=("single",), ai=0), IMPORTANCE).score
    assert without > zero


def test_importance_takes_the_strongest_category_line_and_sources() -> None:
    low = importance(Signals(categories=("single",), origins=1, line="rumor"), IMPORTANCE)
    high = importance(
        Signals(categories=("single", "death"), origins=9, line="official", artist_priority=95),
        IMPORTANCE,
    )
    assert high.parts["category"] == 100  # the highest of its categories
    assert high.parts["sources"] == 100  # full at sources_full (4), never above
    assert high.parts["verification"] == 100
    assert high.parts["artist"] == 95
    assert low.parts["verification"] == 20
    assert high.score > 90 > low.score
    # an unknown category gets the default score; no line counts as «تأییدنشده»
    other = importance(Signals(categories=("tour",)), IMPORTANCE)
    assert other.parts["category"] == IMPORTANCE.default_category_score
    assert other.parts["verification"] == IMPORTANCE.verification_scores["unverified"]


def test_importance_config_is_checked() -> None:
    with pytest.raises(ValidationError):
        ImportanceConfig(weights={"fame": 10.0})
    with pytest.raises(ValidationError):
        ImportanceConfig(category_scores={"not_a_category": 10})
    with pytest.raises(ValidationError):
        ImportanceConfig(category_scores={"death": 101})


# ---------------------------------------------------------------- breaking (D-38)
def check(**values: Any) -> BreakingCheck:
    base: dict[str, Any] = {
        "importance": 85,
        "line": "official",
        "categories": ("death",),
        "age_minutes": 10,
        "last_hour": 0,
        "last_day": 0,
    }
    return BreakingCheck(**{**base, **values})


def test_breaking_needs_importance_a_strong_line_a_fresh_event_and_room() -> None:
    cfg = BreakingConfig()
    assert breaking_refusals(check(), cfg) == []
    assert breaking_refusals(check(line="confirmed"), cfg) == []
    for line in ("reported", "rumor", "unverified", "conflicting", None):  # golden rule 1
        assert breaking_refusals(check(line=line), cfg) == ["line"]
    assert breaking_refusals(check(importance=74), cfg) == ["importance"]
    assert breaking_refusals(check(age_minutes=181), cfg) == ["age"]
    assert breaking_refusals(check(last_hour=2), cfg) == ["hourly_cap"]
    assert breaking_refusals(check(last_day=6), cfg) == ["daily_cap"]
    assert breaking_refusals(check(importance=10, line="rumor"), cfg) == ["importance", "line"]
    only_deaths = BreakingConfig(categories=["death"])
    assert breaking_refusals(check(categories=("single",)), only_deaths) == ["category"]


def test_breaking_never_accepts_a_weak_line_in_its_config() -> None:
    for line in ("rumor", "unverified", "conflicting"):
        with pytest.raises(ValidationError):
            BreakingConfig(lines=[line])


# ---------------------------------------------------------------- trending (D-39)
def test_trends_compare_the_window_with_the_baseline_rate() -> None:
    cfg = TrendingConfig()  # 3 mentions, ×2
    found = trends(
        [
            Count(("artist", 1), window=5, baseline=28),  # 28 in 7 days = 1 a window → ×3
            Count(("artist", 2), window=5, baseline=280),  # usual for it: 10 a window
            Count(("artist", 3), window=2, baseline=0),  # one excited channel is not a trend
            Count(("track", 4), window=3, baseline=0, events=(7, 8)),  # ×4
        ],
        window_hours=6,
        baseline_hours=7 * 24,
        cfg=cfg,
    )
    assert [t.key for t in found] == [("track", 4), ("artist", 1)]
    assert (found[0].score, found[0].events) == (4.0, (7, 8))
    assert (found[1].mentions, found[1].baseline, found[1].score) == (5, 1.0, 3.0)
    top = trends(
        [Count(("artist", 1), 5, 28), Count(("track", 4), 3, 0)],
        window_hours=6,
        baseline_hours=168,
        cfg=TrendingConfig(max_topics=1),
    )
    assert [t.key for t in top] == [("track", 4)]


# ---------------------------------------------------------------- release dates (D-40)
def test_the_persian_calendar_is_converted_exactly() -> None:
    assert jalali_to_gregorian(1405, 10, 2) == date(2026, 12, 23)
    assert jalali_to_gregorian(1405, 1, 1) == date(2026, 3, 21)
    assert jalali_to_gregorian(1403, 12, 30) == date(2025, 3, 20)  # a leap year's last day
    assert jalali_to_gregorian(1404, 9, 30) == date(2025, 12, 21)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-12-20", date(2026, 12, 20)),
        ("منتشر می‌شود: ۲۰ آذر ۱۴۰۵", date(2026, 12, 11)),
        ("выйдет 20 декабря 2026 года", date(2026, 12, 20)),
        ("out December 20, 2026", date(2026, 12, 20)),
        ("on the 20th December 2026", date(2026, 12, 20)),
        ("20.12.2026", date(2026, 12, 20)),
        ("1405/09/29", date(2026, 12, 20)),
        ("Dec 5, 2026", date(2026, 12, 5)),
        ("جمعه ۲۰ آذر", None),  # no year: never completed by a guess
        ("this Friday", None),
        ("2026-02-30", None),
        ("", None),
        (None, None),
    ],
)
def test_only_a_full_date_is_read(text: str | None, expected: date | None) -> None:
    assert parse_date(text) == expected


def test_platforms_come_from_link_hosts_and_known_names() -> None:
    cfg = ReleasesConfig()
    hosts = cfg.platform_hosts
    assert platform_of_url("https://open.spotify.com/album/1", hosts) == "Spotify"
    assert platform_of_url("https://www.youtube.com/watch?v=x", hosts) == "YouTube"
    assert platform_of_url("https://music.youtube.com/watch?v=x", hosts) == "YouTube Music"
    assert platform_of_url("https://music.yandex.ru/album/1", hosts) == "Yandex Music"
    assert platform_of_url("https://evil-spotify.com/x", hosts) is None
    assert platform_of_url("https://spotify.com.evil.example/x", hosts) is None
    assert platform_of_url("not a link", hosts) is None
    assert platform_name("اسپاتیفای", cfg.platform_names) == "Spotify"
    assert platform_name(" Bandlab ", cfg.platform_names) == "Bandlab"  # kept as written


def entry(member: int, source_key: str, **values: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "member": member,
        "source_key": source_key,
        "source": source_key,
        "reliability": "medium",
        "hedged": False,
    }
    return {**base, **values}


def test_one_source_reports_a_release_two_independent_ones_confirm_it() -> None:
    one = consolidate(
        [entry(1, "chat:-1", status="released", release_date="20 December 2026")], INTEL
    )
    assert one.status is ReleaseStatus.UNCONFIRMED  # «گزارش» never becomes a column
    assert one.release_date is None
    assert one.fields["release_date"][0].status is Verification.REPORTED
    two = consolidate(
        [
            entry(1, "chat:-1", status="released", release_date="20 December 2026",
                  featured=["Hichkas"], platforms=["Spotify"]),
            entry(2, "site:b", status="released", release_date="2026-12-20",
                  featured=["Hichkas"]),
        ],
        INTEL,
    )  # fmt: skip
    assert two.status is ReleaseStatus.RELEASED
    assert two.release_date == date(2026, 12, 20)  # one day, however each wrote it
    assert two.featured == ["Hichkas"]
    assert two.platforms == []  # one origin only: stays «گزارش» in facts
    assert {v["status"] for v in two.facts()["platforms"]} == {"reported"}
    assert two.facts()["release_date"][0]["origins"] == 2


def test_the_same_origin_twice_never_confirms_a_release() -> None:
    """Same channel, a forward of it, or a SimHash copy: one origin (D-35)."""
    same = [
        entry(1, "chat:-1", status="released"),
        entry(2, "chat:-1", status="released"),
    ]
    forwarded = [
        entry(1, "chat:-1", status="released"),
        entry(2, "chat:-2", status="released", forwarded_from=-1),
    ]
    copied = [
        entry(1, "chat:-1", status="released", simhash=12345),
        entry(2, "site:x", status="released", simhash=12345),
    ]
    for evidence in (same, forwarded, copied):
        view = consolidate(evidence, INTEL)
        assert view.status is ReleaseStatus.UNCONFIRMED
        assert view.fields["status"][0].status is Verification.REPORTED


def test_two_dates_for_one_release_conflict_and_an_official_source_decides_nothing_hedged() -> None:
    clash = consolidate(
        [entry(1, "chat:-1", release_date="2026-12-20"), entry(2, "site:b", release_date="2026-12-21")],
        INTEL,
    )  # fmt: skip
    assert {v.status for v in clash.fields["release_date"]} == {Verification.CONFLICTING}
    assert clash.release_date is None
    official = consolidate(
        [entry(1, "chat:-9", reliability="official", status="announced",
               release_date="1405/09/29", urls=["https://open.spotify.com/album/1"])],
        INTEL,
    )  # fmt: skip
    assert official.status is ReleaseStatus.ANNOUNCED
    assert official.release_date == date(2026, 12, 20)
    assert official.official_url == "https://open.spotify.com/album/1"
    hedged = consolidate(
        [entry(1, "chat:-9", reliability="official", hedged=True, status="released",
               urls=["https://open.spotify.com/album/1"])],
        INTEL,
    )  # fmt: skip
    assert hedged.status is ReleaseStatus.UNCONFIRMED
    assert hedged.official_url is None
    assert hedged.fields["status"][0].status is Verification.RUMOR


# ---------------------------------------------------------------- the AI's release details
TEXT = "آلبوم Mastermind از Sorena با همکاری Hichkas امروز در Spotify منتشر شد. کانال رسمی خبر داد."
QUOTE = "آلبوم Mastermind از Sorena با همکاری Hichkas امروز در Spotify منتشر شد"


def test_release_details_are_kept_only_inside_the_works_own_quote() -> None:
    work = FactWork(
        title="Mastermind",
        kind=WorkKind.ALBUM,
        artist="Sorena",
        status="released",
        featured=["Hichkas", "Tataloo"],
        platforms=["Spotify"],
        release_date="2026-12-20",
        label="Bamdad",
        quote=QUOTE,
    )
    facts = check_facts(FactsOutput(works=[work]), TEXT, rumor_in_text=False, cfg=INTEL)
    [release] = facts.releases
    assert release.status == "released"
    assert release.featured == ("Hichkas",)
    assert release.platforms == ("Spotify",)
    assert release.release_date is None and release.label is None  # the text has neither
    assert not release.hedged
    assert "featured not in release quote: Tataloo" in facts.dropped
    assert "release date not in release quote: 2026-12-20" in facts.dropped
    assert "label not in release quote: Bamdad" in facts.dropped
    assert "releases" in facts.summary()


def test_a_release_quote_must_be_in_the_text_and_name_its_work() -> None:
    invented = FactWork(
        title="Mastermind", kind=WorkKind.ALBUM, status="released",
        quote="آلبوم Mastermind دیروز در همهٔ پلتفرم‌ها منتشر شد",
    )  # fmt: skip
    facts = check_facts(FactsOutput(works=[invented]), TEXT, rumor_in_text=False, cfg=INTEL)
    assert facts.releases == []
    assert "release quote not in text: Mastermind" in facts.dropped
    text = "آلبوم Mastermind و آهنگ Shab هر دو آمدند. Shab امروز در Spotify منتشر شد."
    other = FactWork(
        title="Mastermind", kind=WorkKind.ALBUM, status="released",
        quote="Shab امروز در Spotify منتشر شد",
    )  # fmt: skip
    second = FactWork(title="Shab", kind=WorkKind.SINGLE)
    facts = check_facts(FactsOutput(works=[other, second]), text, rumor_in_text=False, cfg=INTEL)
    assert facts.releases == []  # two works: the quote must name this one
    assert "release quote does not name the work: Mastermind" in facts.dropped
    rumor = check_facts(
        FactsOutput(works=[FactWork(title="Mastermind", kind=WorkKind.ALBUM,
                                    status="released", quote=QUOTE)]),
        TEXT, rumor_in_text=True, cfg=INTEL,
    )  # fmt: skip
    assert rumor.releases[0].hedged


# ---------------------------------------------------------------- disses (D-41)
def test_a_diss_stands_only_on_a_diss_or_beef_claim_and_needs_a_strong_line() -> None:
    cfg = DissesConfig()
    claims = [
        ClaimLine("diss", "target", "reported", 1, value="Sorena"),
        ClaimLine("diss", "happened", "reported", 1),
        ClaimLine("release", "happened", "official", 2),
    ]
    stand = diss_claim(claims)
    assert stand is not None and stand.slot == "happened"
    assert diss_kind(claims, ["diss"]) is DissKind.DISS
    assert diss_kind(claims, ["diss", "diss_response"]) is DissKind.DISS_RESPONSE
    assert diss_kind([ClaimLine("beef", "happened", "reported", 1)], []) is DissKind.BEEF
    assert diss_kind([ClaimLine("release", "happened", "official", 2)], ["diss"]) is None
    assert diss_claim([ClaimLine("release", "happened", "official", 2)]) is None
    assert target_names(claims) == ["Sorena"]
    assert diss_status("reported", cfg) is DissStatus.UNCONFIRMED
    assert diss_status("rumor", cfg) is DissStatus.UNCONFIRMED
    assert diss_status(None, cfg) is DissStatus.UNCONFIRMED
    assert diss_status("confirmed", cfg) is DissStatus.CONFIRMED
    assert diss_status("official", cfg) is DissStatus.CONFIRMED


# ---------------------------------------------------------------- D-57: a work still to come
def upcoming() -> KeywordSet:
    return KeywordSet.of(load_config(ROOT / "config").classification.upcoming)


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        (
            "آلبوم Mastermind از Sorena به‌زودی منتشر می‌شود.",
            "آلبوم Mastermind از Sorena به‌زودی منتشر می‌شود",
        ),
        (
            "آلبوم Mastermind از Sorena بزودی منتشر میشود.",
            "آلبوم Mastermind از Sorena بزودی منتشر میشود",
        ),
        (
            "Sorena's album Mastermind is out soon on Spotify.",
            "Sorena's album Mastermind is out soon",
        ),
        ("Pre-save Mastermind by Sorena now.", "Pre-save Mastermind by Sorena now"),
        ("Альбом Mastermind скоро выйдет.", "Альбом Mastermind скоро выйдет"),
    ],
)
def test_a_work_still_to_come_is_never_released(text: str, quote: str) -> None:
    """The AI read «released»; its own quote says the work is still to come: no status from it
    (never turned into «announced» either — the AI's reading is dropped, not replaced)."""
    work = FactWork(title="Mastermind", kind=WorkKind.ALBUM, status="released", quote=quote)
    facts = check_facts(
        FactsOutput(works=[work]), text, rumor_in_text=False, cfg=INTEL, upcoming=upcoming()
    )
    assert all(release.status is None for release in facts.releases)
    assert any("says it is coming" in d for d in facts.dropped), facts.dropped


def test_a_released_work_and_its_own_name_stay_released() -> None:
    sets = upcoming()
    out = check_facts(
        FactsOutput(works=[FactWork(title="Mastermind", kind=WorkKind.ALBUM,
                                    status="released", quote=QUOTE)]),
        TEXT, rumor_in_text=False, cfg=INTEL, upcoming=sets,
    )  # fmt: skip
    assert out.releases[0].status == "released"
    titled = "آلبوم «به‌زودی» از Sorena امروز منتشر شد"  # its name is not a word about its time
    named = check_facts(
        FactsOutput(works=[FactWork(title="به‌زودی", kind=WorkKind.ALBUM,
                                    status="released", quote=titled)]),
        titled, rumor_in_text=False, cfg=INTEL, upcoming=sets,
    )  # fmt: skip
    assert named.releases[0].status == "released"
    announced = check_facts(
        FactsOutput(works=[FactWork(title="Mastermind", kind=WorkKind.ALBUM, status="announced",
                                    quote="آلبوم Mastermind از Sorena به‌زودی منتشر می‌شود")]),
        "آلبوم Mastermind از Sorena به‌زودی منتشر می‌شود.", rumor_in_text=False, cfg=INTEL,
        upcoming=sets,
    )  # fmt: skip
    assert announced.releases[0].status == "announced"


def test_a_release_claim_whose_quote_says_soon_is_dropped() -> None:
    text = "آلبوم Mastermind از Sorena به‌زودی منتشر می‌شود. Sorena اعلام کرد."
    said = "آلبوم Mastermind از Sorena به‌زودی منتشر می‌شود"
    claims = [
        FactClaim(kind=ClaimKind.RELEASE, slot=ClaimSlot.HAPPENED, quote=said, main=True),
        FactClaim(kind=ClaimKind.ANNOUNCEMENT, slot=ClaimSlot.HAPPENED, quote=said),
    ]
    out = check_facts(
        FactsOutput(claims=claims), text, rumor_in_text=False, cfg=INTEL, upcoming=upcoming()
    )
    assert [c.kind for c in out.claims] == [ClaimKind.ANNOUNCEMENT]
    assert "release quote says it is coming: به‌زودی" in out.dropped
    # without the word list (a config without it) nothing changes
    plain = check_facts(FactsOutput(claims=claims), text, rumor_in_text=False, cfg=INTEL)
    assert [c.kind for c in plain.claims] == [ClaimKind.RELEASE, ClaimKind.ANNOUNCEMENT]


# ---------------------------------------------------------------- D-58: an admin's own values
def test_an_admins_values_win_and_a_broken_one_changes_nothing() -> None:
    admin = {
        "release_date": {"value": "2026-12-16"},
        "status": {"value": "announced"},
        "official_url": {"value": None},
        "featured": {"value": ["یاس", "Hichkas"]},
        "artist_id": {"value": 9},
        "title": {"value": "not a field an admin sets"},
    }
    work = Album(
        title="سکوت",
        status="released",
        release_date=None,
        official_url="https://example.com/x",
        featured=["یاس"],
        producers=["X"],
        platforms=[],
        artist_id=3,
        facts={"admin": admin},
    )
    apply_admin(work)
    assert str(work.release_date) == "2026-12-16" and work.status == "announced"
    assert work.official_url is None and work.featured == ["یاس", "Hichkas"]
    assert work.producers == ["X"] and work.artist_id == 9 and work.title == "سکوت"
    work.facts = {"admin": {"release_date": {"value": "2026-13-45"}, "status": {"value": "maybe"}}}
    apply_admin(work)
    assert str(work.release_date) == "2026-12-16" and work.status == "announced"
