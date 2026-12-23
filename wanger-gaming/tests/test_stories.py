"""Phase 3: stories, contradictions, evidence and the release history. No network, no real AI."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import yaml

from wanger_gaming.db.tables import Article, Delivery, ReleaseStatement, Story, StoryClaim
from wanger_gaming.domain import releases as rel
from wanger_gaming.domain import scoring
from wanger_gaming.domain import stories as st
from wanger_gaming.domain.base_text import BaseDraft, Certainty
from wanger_gaming.domain.guard import Source, figures
from wanger_gaming.domain.languages import PartialDate
from wanger_gaming.services.languages import Rules

from .conftest import FIXTURES, NOW, Harness, make_config, real_config, rss, source
from .fake_ai import FakeAI
from .test_multilingual import again, item, rows, with_languages
from .test_review import OWNER, ask, channel, private, tap

CFG = real_config().pipeline.stories
PAIRS = yaml.safe_load((FIXTURES / "story_pairs.yaml").read_text("utf-8"))

# ------------------------------------------------------------------ matching


def view(side: dict[str, Any], anchor: str) -> st.View:
    game = "" if anchor.startswith("@") else anchor
    return st.View(
        game=game,
        names=frozenset({anchor}) - {""},
        title=side["title"],
        title_words=st.content_words(side["title"]),
        words=frozenset(side["words"].split()),
        family=st.family(side["event"]),
        at=NOW,
    )


@pytest.mark.parametrize("pair", PAIRS, ids=lambda p: p["a"]["title"][:40] + "|" + p["b"]["source"])
def test_real_headlines(pair: dict[str, Any]) -> None:
    found = st.compare(view(pair["a"], pair["anchor"]), view(pair["b"], pair["anchor"]), CFG)
    assert (found is not None) is pair["same"], found


def simple(title: str, text: str = "", *, game: str = "fable", **extra: Any) -> st.View:
    data: dict[str, Any] = {"names": frozenset({game}), "family": "", "at": NOW, **extra}
    words = st.content_words(f"{title} {text}")
    return st.View(game=game, title=title, title_words=st.content_words(title), words=words, **data)


def test_what_never_joins() -> None:
    a = simple("Fable patch 1.2 adds a new hard mode for every player")
    assert st.compare(a, a, CFG) is not None
    other = simple(a.title, game="halo", names=frozenset({"fable"}))
    assert st.compare(a, other, CFG) is None  # another game, even with the same words
    patch = simple("Fable patch 1.3 adds a new hard mode for every player")
    assert st.compare(a, patch, CFG) is None
    assert st.compare(a, simple(a.title, at=NOW + timedelta(hours=49)), CFG) is None
    nameless = simple(a.title, game="", names=frozenset())
    assert st.compare(nameless, nameless, CFG) is None


def test_game_keys() -> None:
    aliases = CFG.game_aliases
    assert st.game_key("GTA VI", aliases) == st.game_key("Grand Theft Auto 6", aliases)
    assert st.game_key("The Witcher IV") == st.game_key("the witcher 4")
    assert st.game_key("Fable II") != st.game_key("Fable")
    assert st.game_key(None) == ""


# ------------------------------------------------------------------ independence


def report(n: int, **extra: Any) -> dict[str, Any]:
    return {
        "article_id": n,
        "source": f"S{n}",
        "group": f"g{n}",
        "text": f"unique{n} text{n} with{n} words{n}",
        "role": "lead" if n == 1 else "support",
        **extra,
    }


def test_independent_origins() -> None:
    def count(*reports: dict[str, Any]) -> int:
        return len(st.origins(reports, 0.8))

    assert count(report(1), report(2), report(3)) == 3
    assert count(report(1), report(2, group="g1")) == 1  # one owner
    assert count(report(1, text="same words here now"), report(2, text="same words here now")) == 1
    assert count(report(1), report(2, cites=["S1"])) == 1  # "according to S1"
    assert count(report(1, cites=["Bloomberg"]), report(2, cites=["Bloomberg"])) == 1
    # a third report that links two groups joins all of them
    assert count(report(1), report(2), report(3, cites=["S1", "S2"])) == 1


def test_confidence_with_a_story() -> None:
    cfg = real_config().pipeline.scoring

    def score(**extra: Any) -> int:
        data: dict[str, Any] = {"certainty": Certainty.REPORT, "guard_state": "passed", **extra}
        return scoring.confidence(reliability=85, official_source=False, cfg=cfg, **data).value

    assert score() == 69 < score(independent=2) <= 89 < score(independent=3)
    assert score(confirmed=True) >= 90
    # nothing lifts a rumour, a contradiction or a failed check over 49
    best = {"independent": 5, "confirmed": True}
    assert score(**best, certainty=Certainty.RUMOR) == 49
    assert score(**best, contradicted=True) == 49 == score(**best, guard_state="failed")


# ------------------------------------------------------------------ differences


def day(y: int, m: int | None = None, d: int | None = None, q: int | None = None) -> dict[str, Any]:
    return {"year": y, "month": m, "day": d, "quarter": q}


def kinds(old: dict[str, Any], new: dict[str, Any]) -> list[tuple[str, bool]]:
    return [(d.kind, d.is_change) for d in st.differences(old, new, 0.15)]


def test_differences() -> None:
    feb, mar = {"release": day(2027, 2, 18)}, {"release": day(2027, 3)}
    assert kinds(report(1, **feb), report(2, **mar)) == [("release", False)]
    assert kinds(report(1, **feb), report(2, release=day(2027, q=1))) == []  # less precise
    assert kinds(report(1, **feb), report(2, **mar, official=True)) == [("release", True)]
    assert kinds(report(1, **feb), report(2, **mar, group="g1")) == [("release", True)]
    assert kinds(report(1, **feb), report(2, **mar, event="delay")) == [("release", True)]
    both = {"event": "delay"}
    assert kinds(report(1, **feb, **both), report(2, **mar, **both)) == [("release", False)]
    apart = report(1, **feb, platforms=["PC"]), report(2, **mar, platforms=["Switch 2"])
    assert kinds(*apart) == []


def test_figures_and_denials() -> None:
    def cut(n: int, value: float, currency: str = "") -> dict[str, Any]:
        return report(n, figures={"layoffs": {"value": value, "currency": currency}})

    assert kinds(cut(1, 800), cut(2, 1200)) == [("layoffs", False)]
    assert kinds(cut(1, 800), cut(2, 830)) == []
    assert kinds(cut(1, 800, "$"), cut(2, 1200, "€")) == []  # cannot be compared
    assert kinds(report(1, rumor=True), report(2, denial=True)) == [("denial", False)]
    assert kinds(report(1), report(2, denial=True)) == []  # only another way to word it


def test_a_repeat_of_an_update_is_no_contradiction() -> None:
    first = report(1, release=day(2027, 2, 18), event="release_date")
    update = report(2, release=day(2027, 5), event="delay", role="update")
    late = report(3, release=day(2027, 5), event="release_date")
    assert st.against_story([first, update], late, 0.15) == []
    wrong = report(4, release=day(2027, 7), event="delay")
    assert [d.is_change for d in st.against_story([first, update], wrong, 0.15)] == [False]


def test_what_is_new() -> None:
    known = [report(1, release=day(2027), event="announcement")]
    assert st.news_in(known, report(2, release=day(2027, 2))) == "release_date"
    assert st.news_in(known, report(2, release=day(2027))) == ""
    assert st.news_in(known, report(2, event="delay")) == "delay"
    assert st.news_in(known, report(2, event="delay", release=day(2027))) == ""  # a label only
    rumor = [report(1, rumor=True)]
    assert st.news_in(rumor, report(2, official=True)) == "official_confirmation"
    assert st.news_in(rumor, report(2)) == ""


def test_claims() -> None:
    claim = "Playground Games has delayed Fable to February 18, 2027."
    assert st.supports(claim, "Fable is delayed to February 18, 2027, Playground Games says.")
    assert not st.supports(claim, "Fable is delayed to February 19, 2027, Playground Games says.")
    assert not st.supports(
        claim, "Playground Games denies that Fable is delayed to February 18, 2027"
    )
    assert not st.supports("The game is good.", "The game is good.")  # nothing to check
    base = {"denied": False, "evidence": True}
    assert st.claim_status(origins_supporting=2, rumor=False, **base) == "confirmed"
    assert st.claim_status(origins_supporting=9, rumor=True, **base) == "unverified"


def test_only_figures_of_the_source_count() -> None:
    config = real_config()
    rules = Rules(config)
    german = Source("Das Studio entlässt 1.250 Mitarbeiter für 3,5 Millionen Euro.", rules["de"])

    def found(kind: str, value: str, evidence: str) -> dict[str, Any]:
        item = {"kind": kind, "value": value, "evidence": evidence}
        draft = BaseDraft.model_validate({"title": "t", "summary": "s", "figures": [item]})
        return figures(draft, german, rules["en"], config.pipeline.guard)

    assert found("layoffs", "1,250", "entlässt 1.250 Mitarbeiter")["layoffs"]["value"] == 1250
    deal = found("deal_value", "€3.5 million", "für 3,5 Millionen Euro")["deal_value"]
    assert deal == {"value": 3_500_000, "currency": "€"}
    assert found("layoffs", "2,000", "entlässt 1.250 Mitarbeiter") == {}
    assert found("layoffs", "1,250", "words that are not in the source at all") == {}


# ------------------------------------------------------------------ release history


def said(n: int, date: PartialDate | None, event: str = "release_date", **extra: Any) -> Any:
    return rel.Statement(
        n, datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=n), event, date, **extra
    )


def test_the_history_of_a_game() -> None:
    changes = rel.history(
        [
            said(1, PartialDate(2026)),
            said(2, PartialDate(2026, 10)),
            said(3, PartialDate(2026, 10)),  # a repeat
            said(4, PartialDate(2027, 2, 18), "delay"),
            said(5, PartialDate(2027, 2)),  # less precise
            said(6, PartialDate(2027, 1, 20)),
            said(7, PartialDate(2028), disputed=True),
            said(8, None, "delay"),
        ]
    )
    steps = ["first", "precise", "delayed", "earlier", "disputed", "undated"]
    assert [c.step.value for c in changes] == steps
    assert rel.delays(changes) == 2 and rel.current_date(changes) is None
    now = rel.current_date(changes[:-1])
    assert now is not None and now.statement.date == PartialDate(2027, 1, 20)


def test_platforms_have_their_own_dates() -> None:
    changes = rel.history(
        [
            said(1, PartialDate(2027, 2), platforms=("PC",)),
            said(2, PartialDate(2027, 6), platforms=("Switch 2",)),
            said(3, PartialDate(2027, 3), platforms=("PC",)),
        ]
    )
    assert [c.step.value for c in changes] == ["first", "first", "delayed"]


def test_dates_without_a_year_are_not_compared() -> None:
    assert rel.relation(PartialDate(2027, 2, 18), PartialDate(None, 3, 1)) is rel.Relation.UNKNOWN


# ------------------------------------------------------------------ end to end

A, B, C, OFFICIAL = (f"https://{n}.example/rss" for n in ("alpha", "beta", "gamma", "maker"))
SOURCES = [
    source("alpha", A, name="Alpha Games", owner_group="alpha"),
    source("beta", B, name="Beta Play", owner_group="beta"),
    source("gamma", C, name="Gamma Post", owner_group="gamma"),
    source("maker", OFFICIAL, name="Maker Blog", source_type="official_publisher"),
]
DATE = "Fable will launch on February 18, 2027"
BODY = "Playground Games said Fable will launch on February 18, 2027 for PC and PS5."


def story(title: str, summary: str, **extra: Any) -> dict[str, Any]:
    return {
        "title": title,
        "summary": summary,
        "event_type": "release_date",
        "platforms": ["PC", "PS5"],
        "names": [
            {"name": "Fable", "kind": "game"},
            {"name": "Playground Games", "kind": "studio"},
        ],
        "claims": [{"text": summary, "evidence": summary}],
        **extra,
    }


def on(month: int, d: int, evidence: str) -> dict[str, Any]:
    return {"year": 2027, "month": month, "day": d, "evidence": evidence}


async def prepare(h: Harness) -> None:
    """Four feeds past their baseline, one language, a scripted AI."""
    h.config = make_config(SOURCES, max_posts_per_run=20)
    h.owner_id = OWNER
    h.ai = FakeAI()
    with_languages(h, "en")
    for url in (A, B, C, OFFICIAL):
        h.server.add(url, rss([]))
    await h.run()


@pytest.fixture
async def h(harness: Harness) -> Harness:
    await prepare(harness)
    return harness


async def publish(h: Harness, url: str, headline: str, body: str, /, **draft: Any) -> Article:
    """One new item on one feed, through a whole run."""
    assert h.ai is not None
    if draft:
        h.ai.drafts[headline] = draft
    slug = "".join(c for c in headline.lower() if c.isalnum())
    link = f"{url.removesuffix('/rss')}/{slug}"
    h.server.add(url, rss([{"title": headline, "link": link, "desc": body, "when": h.clock.now()}]))
    await again(h, minutes=10)
    return await item(h, headline)


async def first(h: Harness, url: str = A) -> Article:
    found = await publish(h, url, DATE, BODY, **story(DATE, BODY, release=on(2, 18, BODY)))
    assert found.status == "published" and found.story_role == "lead"
    return found


async def test_the_same_news_elsewhere_is_merged(h: Harness) -> None:
    lead = await first(h)
    body = "Fable comes to PC and PS5 on February 18, 2027, Playground Games has announced."
    second = await publish(h, B, "Fable gets its launch day", body, **story("Fable gets its launch day", body, release=on(2, 18, body)))  # fmt: skip
    assert (second.status, second.story_role) == ("merged", "support")
    assert second.story_id == lead.story_id and len(channel(h)) == 1
    (found,) = await rows(h, Story)
    assert found.independent_sources == 2 and not found.confirmed
    (claim,) = await rows(h, StoryClaim)
    assert claim.status == "confirmed" and claim.origins == 2
    text = await ask(h, f"/story {found.id}")
    assert "Alpha Games" in text and "Beta Play" in text and "تأییدشده" in text
    assert "۲ مستقل" in await ask(h, "/stories")
    assert len(await rows(h, Delivery)) == 1


REPEAT = "Playground Games says when Fable will launch"
REPEAT_BODY = (
    "The studio Playground Games says Fable will launch for PC and PS5 on February 18, 2027."
)


async def test_a_plain_repeat_costs_no_ai_request(h: Harness) -> None:
    await first(h)
    assert h.ai is not None
    before = len(h.ai.calls)
    copy = await publish(h, B, REPEAT, REPEAT_BODY)
    assert copy.status == "merged" and copy.base_text_id is None
    assert len(h.ai.calls) == before
    # words that may bring something new are always read by the AI
    for title, body in [
        ("Fable delayed: Playground Games statement", REPEAT_BODY),
        ("Playground Games dates Fable", REPEAT_BODY.replace("18", "19")),
        ("Playground Games gives Fable a day", REPEAT_BODY.replace("February", "March")),
        ("When Playground Games will launch Fable", REPEAT_BODY + " Xbox Series X too."),
    ]:
        before = len(h.ai.calls)
        await publish(h, C, title, body)
        assert len(h.ai.calls) > before, title


async def test_a_waiting_post_names_every_independent_source(h: Harness) -> None:
    await ask(h, "/pause")
    title = "Fable gets its launch day"
    body = "Fable comes to PC and PS5 on February 18, 2027, Playground Games has announced."
    await publish(h, A, DATE, BODY, **story(DATE, BODY, release=on(2, 18, BODY)))
    await publish(h, B, title, body, **story(title, body, release=on(2, 18, body)))
    assert channel(h) == []
    await ask(h, "/resume")
    (post,) = channel(h)
    assert "🔗 Source: <a" in post and ">Alpha Games</a> · <a" in post and ">Beta Play</a>" in post
    lead = await item(h, DATE)
    assert lead.confidence_score is not None and lead.confidence_score > 69


async def test_a_delay_is_an_update_and_a_reply(h: Harness) -> None:
    lead = await first(h)
    title = "Fable delayed to May 6, 2027"
    body = (
        "Playground Games has delayed Fable to May 6, 2027. The PC and PS5 game missed February 18."
    )
    later = await publish(h, B, title, body, **story(title, body, event_type="delay", release=on(5, 6, body)))  # fmt: skip
    assert (later.status, later.story_role) == ("published", "update")
    posts = [p for p in h.telegram.sent() if p["chat_id"] == -1001234567890]
    assert len(posts) == 2 and "reply_parameters" not in posts[0]
    assert posts[1]["reply_parameters"]["allow_sending_without_reply"] is True
    assert posts[1]["reply_parameters"]["message_id"] == 1001 + h.telegram.sent().index(posts[0])
    assert later.story_id == lead.story_id
    text = await ask(h, "/game fable")
    assert "۱ بار تأخیر" in text and "قبلاً ۱۸ فوریهٔ ۲۰۲۷" in text
    assert "۶ مهٔ ۲۰۲۷ — <b>Fable</b> · PC, PS5 · ⏳ ۱ بار تأخیر" in await ask(h, "/releases")


async def test_a_contradiction_waits_for_a_human_with_both_sides(h: Harness) -> None:
    await ask(h, "/pause")
    await publish(h, A, DATE, BODY, **story(DATE, BODY, release=on(2, 18, BODY)))
    title = "Fable launch day is set"
    body = "Playground Games said Fable will launch on March 9, 2027 for PC and PS5."
    other = await publish(h, B, title, body, **story(title, body, release=on(3, 9, body)))
    lead = await item(h, DATE)
    assert (other.status, other.review_reason) == ("pending_review", "contradiction")
    assert (lead.status, lead.review_reason) == ("pending_review", "contradiction")
    assert other.confidence_score == lead.confidence_score == 49
    assert await rows(h, ReleaseStatement) == []  # nothing of it is history yet
    cards = [p["text"] for p in private(h) if "نیاز به تصمیم" in p["text"]]
    assert any("منابع با هم اختلاف دارند" in c and "Beta Play: ۹ مارس ۲۰۲۷" in c for c in cards)
    await ask(h, "/resume")
    assert channel(h) == []
    tap(h, f"rv:a:{lead.id}")
    await again(h, minutes=1)
    (post,) = channel(h)
    assert "⚠️ Reports differ: Alpha Games: February 18, 2027 · Beta Play: March 9, 2027\n" in post


async def test_rejecting_the_wrong_side_ends_the_dispute(h: Harness) -> None:
    await ask(h, "/pause")
    await publish(h, A, DATE, BODY, **story(DATE, BODY, release=on(2, 18, BODY)))
    title = "Fable launch day is set"
    body = "Playground Games said Fable will launch on March 9, 2027 for PC and PS5."
    other = await publish(h, B, title, body, **story(title, body, release=on(3, 9, body)))
    tap(h, f"rv:r:{other.id}")
    tap(h, f"rv:a:{(await item(h, DATE)).id}")
    await again(h, minutes=1)
    await ask(h, "/resume")
    (post,) = channel(h)
    assert "Reports differ" not in post
    (statement,) = await rows(h, ReleaseStatement)
    assert statement.release["month"] == 2


RUMOR = "Fable will reportedly launch on February 18, 2027"
RUMOR_BODY = "Fable will reportedly launch on February 18, 2027 for PC and PS5, an insider claims."


async def rumor(h: Harness, url: str = A) -> Article:
    draft = story(RUMOR, RUMOR_BODY, rumor=True, release=on(2, 18, RUMOR_BODY))
    return await publish(h, url, RUMOR, RUMOR_BODY, **draft)


async def test_repeating_a_rumour_never_confirms_it(h: Harness) -> None:
    lead = await rumor(h)
    assert lead.status == "pending_review" and lead.certainty == "rumor"
    title = "Insider: Fable reportedly out in February"
    body = "Fable will reportedly launch on February 18, 2027 for PC and PS5, says an insider."
    second = await publish(h, B, title, body, **story(title, body, rumor=True))
    assert second.status == "merged"
    (found,) = await rows(h, Story)
    assert found.independent_sources == 1 and not found.confirmed
    assert {c.status for c in await rows(h, StoryClaim)} == {"unverified"}
    assert (await item(h, RUMOR)).confidence_score == 49
    tap(h, f"rv:a:{lead.id}")
    await again(h, minutes=1)
    assert "📌 Status: Rumor" in channel(h)[0]
    assert await rows(h, ReleaseStatement) == []  # a rumour is not history


async def test_the_company_confirms_a_waiting_rumour(h: Harness) -> None:
    lead = await rumor(h)
    found = await publish(h, OFFICIAL, DATE, BODY, **story(DATE, BODY, release=on(2, 18, BODY)))
    assert (found.status, found.story_role) == ("published", "lead")
    assert "📌 Status: Official" in channel(h)[0]
    old = await item(h, RUMOR)
    assert (old.id, old.status) == (lead.id, "merged")
    tap(h, f"rv:a:{lead.id}")  # its card is closed: a late tap publishes nothing
    await again(h, minutes=1)
    assert len(channel(h)) == 1


async def test_a_new_report_of_a_rejected_story_is_the_owners_decision(h: Harness) -> None:
    lead = await rumor(h)
    tap(h, f"rv:r:{lead.id}")
    await again(h, minutes=1)
    found = await publish(h, B, DATE, BODY, **story(DATE, BODY, release=on(2, 18, BODY)))
    assert found.status == "pending_review" and found.review_reason in (
        "known_rumor",
        "story_rejected",
    )
    assert channel(h) == []


async def test_a_clean_report_replaces_a_lead_with_a_bad_text(h: Harness) -> None:
    bad = story(DATE, BODY + " It sold 9,000,000 copies.")
    assert h.ai is not None
    h.ai.rewrites[DATE] = bad
    lead = await publish(h, A, DATE, BODY, **bad)
    assert (lead.review_reason, lead.status) == ("guard_failed", "pending_review")
    title = "Fable gets its launch day"
    body = "Fable comes to PC and PS5 on February 18, 2027, Playground Games has announced."
    good = await publish(h, B, title, body, **story(title, body, release=on(2, 18, body)))
    assert (good.status, good.story_role) == ("published", "lead")
    assert (await item(h, DATE)).status == "merged"


async def test_split_gives_an_item_its_own_card(h: Harness) -> None:
    lead = await first(h)
    title = "Fable gets its launch day"
    body = "Fable comes to PC and PS5 on February 18, 2027, Playground Games has announced at 9 am."
    second = await publish(h, B, title, body, **story(title, body, release=on(2, 18, body)))
    assert "فقط خبر ادغام" in await ask(h, f"/split {lead.id}")
    assert "جدا شد" in await ask(h, f"/split {second.id}")
    second = await item(h, title)
    assert second.status == "pending_review" and second.story_id is None
    (found,) = await rows(h, Story)
    assert found.independent_sources == 1 and len(found.reports) == 1
    tap(h, f"rv:a:{second.id}")
    await again(h, minutes=1)
    assert len(channel(h)) == 2


async def test_split_of_a_repeat_makes_its_own_text(h: Harness) -> None:
    await first(h)
    title = REPEAT
    copy = await publish(h, B, title, REPEAT_BODY)
    assert copy.base_text_id is None
    assert "متن خودش" in await ask(h, f"/split {copy.id}")
    copy = await item(h, title)
    assert copy.base_text_id is not None and copy.story_role == "lead"
    assert len(await rows(h, Story)) == 2


async def test_two_games_in_one_run_stay_two_stories(h: Harness) -> None:
    assert h.ai is not None
    await first(h)
    title, body = "Halo will launch on February 18, 2027", "Halo will launch on February 18, 2027."
    names = [{"name": "Halo", "kind": "game"}]
    found = await publish(h, B, title, body, **story(title, body, names=names, platforms=[]))
    assert (found.status, found.story_role) == ("published", "lead")
    assert len(await rows(h, Story)) == 2


async def test_two_patches_of_one_source_are_two_stories(h: Harness) -> None:
    fixes = ["Fixed a crash on the harbour map", "Reworked the crossbow and its reload speed"]
    for n, text in enumerate(fixes, start=1):
        title = f"Fable update {'released' if n == 1 else 'now available'}"
        body = f"An update to Fable has been released. {text}. It is applied on restart."
        draft = story(title, body, event_type="update_patch", platforms=[])
        found = await publish(h, OFFICIAL, title, body, **draft)
        assert found.story_role == "lead", found.status
    assert len(await rows(h, Story)) == 2


async def test_an_outlet_that_writes_again_is_read_by_the_ai(h: Harness) -> None:
    await first(h, B)
    assert h.ai is not None
    before = len(h.ai.calls)
    await publish(h, B, REPEAT, REPEAT_BODY)
    assert len(h.ai.calls) > before


async def test_retention_keeps_the_history_and_drops_the_texts(h: Harness) -> None:
    await first(h)
    h.clock.advance(days=31)
    await again(h)
    (found,) = await rows(h, Story)
    assert found.archived and found.reports[0]["text"] == ""
    assert await rows(h, StoryClaim) == []
    assert "۱۸ فوریهٔ ۲۰۲۷" in await ask(h, "/game fable")


async def test_stories_can_be_switched_off(h: Harness) -> None:
    pipeline = h.config.pipeline
    off = pipeline.model_copy(update={"stories": CFG.model_copy(update={"enabled": False})})
    h.config = h.config.model_copy(update={"pipeline": off})
    found = await publish(h, A, DATE, BODY, **story(DATE, BODY, release=on(2, 18, BODY)))
    assert found.status == "published" and await rows(h, Story) == []
