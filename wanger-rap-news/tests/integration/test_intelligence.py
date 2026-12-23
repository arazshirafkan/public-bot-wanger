"""Phase 3 end to end (docs/DECISIONS.md D-29 … D-35): events, semantic duplicates across
channels and sites, facts, multi-source verification, conflicts and the raised «📌» line.
FakeTelegram, FakeAIProvider (its ``vectors`` decide which texts mean the same news) and a fake
web — no network, no real AI. Every test runs on SQLite and, when configured, on PostgreSQL."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
import sqlalchemy as sa

from tests.conftest import (
    DEST_ID,
    OWNER,
    SOURCE2_ID,
    SOURCE_ID,
    STRANGER,
    Harness,
    make_harness,
)
from tests.fakes import rss
from tests.integration.test_sources import FEED, add_source, item, later
from wanger_rapnews.ai.fake import FakeAIProvider
from wanger_rapnews.ai.provider import FactArtist, FactClaim, FactsOutput, FactWork
from wanger_rapnews.bot.texts import ACCESS_DENIED
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.enums import ClaimKind, ClaimSlot, EntityRole, WorkKind
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import (
    Artist,
    Claim,
    Embedding,
    Event,
    EventMember,
    Evidence,
)
from wanger_rapnews.storage.repositories import short_id

#: "the same news" for the fake embedding model
SAME = [1.0, 0.0, 0.0, 0.0]
OTHER = [0.0, 1.0, 0.0, 0.0]

A1 = "آلبوم «سکوت» از هیچ‌کس امروز منتشر شد و در همهٔ پلتفرم‌ها در دسترس است"
A2 = "هیچ‌کس با «سکوت» برگشت؛ آلبوم تازه‌اش را امشب برای شنونده‌ها فرستاد"


@pytest.fixture
async def fake() -> FakeAIProvider:
    return FakeAIProvider()


@pytest.fixture
async def hi(db: Database, cfg: AppConfig, fake: FakeAIProvider) -> AsyncIterator[Harness]:
    """Two Persian source channels (@rap_source, @rap_two), @rap_dest, the fake AI."""
    h = make_harness(db, cfg, ai=fake)
    h.u.date = int(h.clock.now().timestamp())  # posts are as new as the articles
    await h.rt.start()
    await h.setup_channels()
    h.tg.add_channel(SOURCE2_ID, "rap_two", "Rap Two")
    replies = await h.command(OWNER, "/addsourcechannel @rap_two")
    assert any("✅" in r for r in replies), replies
    yield h
    await h.rt.close()


def intelligence(cfg: AppConfig, **values: Any) -> AppConfig:
    """The config with other ``pipeline.intelligence`` values (the models are frozen)."""
    changed = cfg.pipeline.intelligence.model_copy(update=values)
    return cfg.model_copy(
        update={"pipeline": cfg.pipeline.model_copy(update={"intelligence": changed})}
    )


def two(h: Harness) -> dict[str, Any]:
    return h.tg.chats[SOURCE2_ID]


async def rows(h: Harness, model: Any) -> list[Any]:
    async with h.rt.db.tx() as repos:
        return list(await repos.session.scalars(sa.select(model).order_by(model.id)))


def facts_for(*claims: FactClaim, artists: tuple[str, ...] = ()) -> Callable[[str], FactsOutput]:
    """The fake AI's facts: each claim only for the texts that contain its quote."""

    def answer(text: str) -> FactsOutput:
        return FactsOutput(
            artists=[FactArtist(name=a, role=EntityRole.MAIN) for a in artists if a in text],
            claims=[c for c in claims if c.quote in text],
        )

    return answer


def release(quote: str, **values: Any) -> FactClaim:
    return FactClaim(
        kind=ClaimKind.RELEASE, slot=ClaimSlot.HAPPENED, quote=quote, main=True, **values
    )


async def rewrite_both(h: Harness) -> None:
    for name in ("@rap_source", "@rap_two"):
        replies = await h.command(OWNER, f"/sourcesettings {name} mode rewrite")
        assert any("✅" in r for r in replies), replies


# ------------------------------------------------------------------ semantic duplicates


async def test_the_same_news_from_two_channels_is_published_once(
    hi: Harness, fake: FakeAIProvider
) -> None:
    """Spec §7: «فلان رپر آلبوم جدیدش را منتشر کرد» and «آلبوم جدید فلان رپر منتشر شد» are
    one post."""
    h = hi
    fake.vectors = {"سکوت": SAME}
    await h.deliver(h.u.post(h.source(), 1, text=A1))
    await h.run()
    await h.deliver(h.u.post(two(h), 2, text=A2))
    await h.run()
    assert len(h.destination()) == 1
    first, second = await h.post(SOURCE_ID, 1), await h.post(SOURCE2_ID, 2)
    assert first.processing_status == "published"
    assert second.processing_status == "ignored_duplicate"
    assert second.duplicate_of == first.id
    info = second.duplicate_info or {}
    assert info["level"] == "semantic" and info["match"]["same_event"] is True
    (event,) = await rows(h, Event)
    assert event.member_count == 2 and event.origin_count == 2
    assert event.lead_post_id == first.id
    members = await rows(h, EventMember)
    assert [(m.role, m.linked_by) for m in members] == [("lead", "new"), ("duplicate", "semantic")]
    # each text is embedded once, with the clustering task
    assert len(await rows(h, Embedding)) == 2
    assert {kw["task"] for name, kw in fake.kwargs if name == "embed"} == {"CLUSTERING"}
    # an admin can still publish the second one
    reply = (await h.command(OWNER, f"/approve {short_id(second.id)}"))[0]
    assert "✅" in reply
    await h.run()
    assert len(h.destination()) == 2


async def test_different_news_and_old_news_are_their_own_events(
    hi: Harness, fake: FakeAIProvider
) -> None:
    h = hi
    fake.vectors = {"سکوت": SAME, "کنسرت": OTHER}
    await h.deliver(h.u.post(h.source(), 1, text=A1))
    await h.run()
    await h.deliver(h.u.post(two(h), 2, text="کنسرت بزرگ رپ فارسی ماه آینده در تهران"))
    await h.run()
    assert len(h.destination()) == 2
    # the same news four days later is a new event (outside window_hours)
    h.clock.advance(4 * 24 * 3600)
    h.u.date += 4 * 24 * 3600
    await h.deliver(h.u.post(two(h), 3, text=A2))
    await h.run()
    assert len(h.destination()) == 3
    assert len(await rows(h, Event)) == 3


async def test_an_exact_copy_joins_its_originals_event(hi: Harness, fake: FakeAIProvider) -> None:
    h = hi
    fake.vectors = {"سکوت": SAME}
    await h.deliver(h.u.post(h.source(), 1, text=A1))
    await h.run()
    await h.deliver(h.u.post(two(h), 2, text=A1))
    await h.run()
    second = await h.post(SOURCE2_ID, 2)
    assert (second.duplicate_info or {})["level"] == "exact"
    members = await rows(h, EventMember)
    assert [(m.role, m.linked_by, m.facts_status) for m in members][1] == (
        "duplicate",
        "exact",
        "skipped",  # a copy has nothing new to say
    )
    assert len(h.destination()) == 1


async def test_an_article_about_a_published_post_is_not_published_again(
    hi: Harness, fake: FakeAIProvider
) -> None:
    """Cross-type dedup: a site's article and a channel's post about one release."""
    h = hi
    fake.vectors = {"سکوت": SAME}
    h.web.add(FEED, rss(item(h, 1, "خبر قدیمی", "متن قدیمی")), content_type="application/rss+xml")
    await add_source(h)
    await h.collect()  # the baseline
    await h.deliver(h.u.post(h.source(), 1, text=A1))
    await h.run()
    assert len(h.destination()) == 1
    h.web.add(
        FEED,
        rss(item(h, 2, "انتشار آلبوم «سکوت»", A2), item(h, 1, "خبر قدیمی", "متن قدیمی")),
        content_type="application/rss+xml",
    )
    later(h, 31)
    await h.collect()
    articles = [a for a in await h.articles() if a.status != "ignored_old"]
    assert [a.status for a in articles] == ["ignored_duplicate"]
    assert (articles[0].duplicate_info or {})["level"] == "semantic"
    assert len(h.destination()) == 1
    assert "summarize" not in [name for name, _ in fake.calls]  # no AI text was written
    (event,) = await rows(h, Event)
    assert event.member_count == 2


async def test_no_embedding_budget_means_no_semantic_match(
    db: Database, cfg: AppConfig, fake: FakeAIProvider
) -> None:
    h = make_harness(db, intelligence(cfg, max_embeddings_per_day=1), ai=fake)
    h.u.date = int(h.clock.now().timestamp())
    await h.rt.start()
    try:
        await h.setup_channels()
        h.tg.add_channel(SOURCE2_ID, "rap_two", "Rap Two")
        await h.command(OWNER, "/addsourcechannel @rap_two")
        fake.vectors = {"سکوت": SAME}
        await h.deliver(h.u.post(h.source(), 1, text=A1))
        await h.run()
        await h.deliver(h.u.post(two(h), 2, text=A2))
        await h.run()
        assert len(h.destination()) == 2  # unsure → its own post, never a wrong merge
        assert len([n for n, _ in fake.calls if n == "embed"]) == 1
    finally:
        await h.rt.close()


async def test_without_ai_every_item_is_its_own_event(ready: Harness) -> None:
    h = ready
    await h.deliver(h.u.post(h.source(), 1, text=A1), h.u.post(h.source(), 2, text=A2))
    await h.run()
    assert len(h.destination()) == 2
    members = await rows(h, EventMember)
    assert [m.role for m in members] == ["lead", "lead"]
    assert {m.facts_status for m in members} == {"skipped"}


# ------------------------------------------------------------------ facts and verification


async def test_two_independent_sources_confirm_and_the_published_line_is_raised(
    hi: Harness, fake: FakeAIProvider
) -> None:
    h = hi
    await rewrite_both(h)
    fake.vectors = {"سکوت": SAME}
    q1 = "آلبوم «سکوت» از هیچ‌کس امروز منتشر شد"
    q2 = "هیچ‌کس با «سکوت» برگشت"
    fake.outputs["extract_facts"] = facts_for(release(q1), release(q2), artists=("هیچ‌کس",))
    await h.deliver(h.u.post(h.source(), 1, text=A1))
    await h.run()
    (message,) = h.destination()
    assert "📌 وضعیت: تأییدنشده 🔴" in message["text"]  # one source, the AI was not sure
    await h.collect()  # the facts job of the first post (scheduler role)
    assert h.destination()[0].get("edited") is None  # one origin raises nothing
    (claim,) = await rows(h, Claim)
    assert (claim.claim_key, claim.status, claim.origins) == ("release:happened", "reported", 1)

    await h.deliver(h.u.post(two(h), 2, text=A2))
    await h.run()
    assert (await h.post(SOURCE2_ID, 2)).processing_status == "ignored_duplicate"
    await h.collect()  # its facts: a second origin → confirmed → the line is edited in place
    (claim,) = await rows(h, Claim)
    assert (claim.status, claim.origins, claim.confidence) == ("confirmed", 2, 85)
    assert len(await rows(h, Evidence)) == 2
    (event,) = await rows(h, Event)
    assert event.verification == "confirmed" and event.origin_count == 2
    (message,) = h.destination()
    assert message.get("edited") is True
    assert "📌 وضعیت: تأییدشده 🔵" in message["text"]
    assert (await h.post(SOURCE_ID, 1)).verification == "confirmed"
    # the artist the AI named is a candidate, never a verified fact (golden rule 9)
    (artist,) = await rows(h, Artist)
    assert artist.stage_name == "هیچ‌کس" and artist.verified is False
    assert artist.original_name is None and artist.city is None and artist.mentions == 2
    # the edit happened once: a later refresh finds nothing to do
    edits = [m for m, p in h.tg.calls if m == "editMessageText" and p["chat_id"] == DEST_ID]
    await h.collect()
    assert [m for m, p in h.tg.calls if m == "editMessageText" and p["chat_id"] == DEST_ID] == (
        edits
    )


async def test_one_channel_twice_is_one_origin(hi: Harness, fake: FakeAIProvider) -> None:
    """Spec §11: one source alone never confirms — even when it posts the news twice."""
    h = hi
    await rewrite_both(h)
    fake.vectors = {"سکوت": SAME}
    fake.outputs["extract_facts"] = facts_for(
        release("آلبوم «سکوت» از هیچ‌کس امروز منتشر شد"), release("هیچ‌کس با «سکوت» برگشت")
    )
    await h.deliver(h.u.post(h.source(), 1, text=A1))
    await h.run()
    await h.deliver(h.u.post(h.source(), 2, text=A2))
    await h.run()
    await h.collect()
    (claim,) = await rows(h, Claim)
    assert (claim.status, claim.origins) == ("reported", 1)
    assert "تأییدشده" not in h.destination()[0]["text"]


async def test_a_conflict_goes_to_the_admins_and_holds_the_unpublished_post(
    hi: Harness, fake: FakeAIProvider
) -> None:
    h = hi
    await rewrite_both(h)
    fake.vectors = {"سکوت": SAME}
    t1 = "کنسرت رونمایی آلبوم «سکوت» ۲۰ آذر در تهران برگزار می‌شود"
    t2 = "هیچ‌کس: کنسرت «سکوت» ۲۲ آذر در تهران است"
    fake.outputs["extract_facts"] = facts_for(
        FactClaim(kind=ClaimKind.CONCERT, slot=ClaimSlot.DATE, value="۲۰ آذر", quote=t1),
        FactClaim(kind=ClaimKind.CONCERT, slot=ClaimSlot.DATE, value="۲۲ آذر", quote=t2),
    )
    assert "متوقف" in (await h.command(OWNER, "/pause"))[0]  # the first post waits in the queue
    await h.deliver(h.u.post(h.source(), 1, text=t1))
    await h.run()
    await h.deliver(h.u.post(two(h), 2, text=t2))
    await h.run()
    before = len(h.tg.sent(OWNER))
    await h.collect()
    notices = [m["text"] for m in h.tg.sent(OWNER)[before:]]
    (notice,) = [n for n in notices if "تناقض" in n]
    assert "۲۰ آذر" in notice and "۲۲ آذر" in notice
    assert "@rap_source" in notice and "@rap_two" in notice and "/event" in notice
    (event,) = await rows(h, Event)
    assert event.verification == "conflicting"
    await h.collect()  # once per conflict
    assert len([m for m in h.tg.sent(OWNER)[before:] if "تناقض" in m["text"]]) == 1

    await h.command(OWNER, "/resume")
    await h.run()
    first = await h.post(SOURCE_ID, 1)
    assert first.processing_status == "pending_review"
    assert (first.review or {})["reasons"] == ["conflicting"]
    assert h.destination() == []
    cards = [m["text"] for m in h.tg.sent(OWNER) if "منتظر تأیید" in m["text"]]
    assert any("تناقض" in c for c in cards)
    # the admin decides: published, with the line it had (a conflict is never shown as fact)
    await h.command(OWNER, f"/approve {short_id(first.id)}")
    await h.run()
    (message,) = h.destination()
    assert "📌 وضعیت: تأییدنشده" in message["text"]


async def test_an_invented_quote_is_never_evidence(hi: Harness, fake: FakeAIProvider) -> None:
    h = hi
    fake.vectors = {"سکوت": SAME}
    fake.outputs["extract_facts"] = lambda text: FactsOutput(
        artists=[FactArtist(name="یاس")],
        works=[FactWork(title="آلبوم طلایی", kind=WorkKind.ALBUM)],
        claims=[release("هیچ‌کس اعلام کرد که بازنشسته می‌شود")],
    )
    await h.deliver(h.u.post(h.source(), 1, text=A1))
    await h.run()
    await h.collect()
    assert await rows(h, Claim) == [] and await rows(h, Artist) == []
    (member,) = await rows(h, EventMember)
    assert member.facts_status == "done"


# ------------------------------------------------------------------ admin commands


async def test_the_artist_registry_is_the_admins(hi: Harness) -> None:
    h = hi
    reply = (await h.command(OWNER, "/artists add هیچ‌کس"))[0]
    assert "✅" in reply
    (artist,) = await rows(h, Artist)
    assert artist.verified is True and artist.added_by == OWNER and artist.scene == "fa"
    assert "از قبل هست" in (await h.command(OWNER, "/artists add هیچکس"))[0]  # one key
    assert "هیچ‌کس" in (await h.command(OWNER, "/artists"))[0]
    assert "✅" in (await h.command(OWNER, f"/artists alias {artist.id} Hichkas"))[0]
    assert "✅" in (await h.command(OWNER, f"/artist {artist.id} city تهران"))[0]
    assert "✅" in (await h.command(OWNER, f"/artist {artist.id} category producer"))[0]
    details = (await h.command(OWNER, "/artist hich kas"))[0]  # any spelling finds it
    assert "شهر: تهران" in details and "پرودیوسر" in details and "Hichkas" in details
    # every input is validated
    assert "❌" in (await h.command(OWNER, f"/artists priority {artist.id} 101"))[0]
    assert "❌" in (await h.command(OWNER, f"/artist {artist.id} category singerx"))[0]
    assert "❌" in (await h.command(OWNER, f"/artist {artist.id} link javascript:alert(1)"))[0]
    assert "❌" in (await h.command(OWNER, f"/artist {artist.id} colour red"))[0]
    assert "عدد" in (await h.command(OWNER, "/artists verify abc"))[0]
    assert "✅" in (await h.command(OWNER, f"/artists priority {artist.id} ۸۰"))[0]
    (artist,) = await rows(h, Artist)
    assert artist.news_priority_score == 80 and artist.city == "تهران"
    # a candidate from the news joins the registry only when an admin says so
    reply = (await h.command(OWNER, "/artists add Моргенштерн ru"))[0]
    assert "(ru)" in reply
    second = (await rows(h, Artist))[1]
    assert "دو زبانِ مختلف" in (await h.command(OWNER, f"/artists merge {second.id} {artist.id}"))[0]
    assert (await h.command(STRANGER, "/artists")) == [ACCESS_DENIED]


async def test_candidates_events_and_a_merge(hi: Harness, fake: FakeAIProvider) -> None:
    h = hi
    await rewrite_both(h)
    fake.vectors = {"سکوت": SAME, "کنسرت": OTHER}
    fake.outputs["extract_facts"] = facts_for(
        release("آلبوم «سکوت» از هیچ‌کس امروز منتشر شد"), artists=("هیچ‌کس",)
    )
    await h.deliver(h.u.post(h.source(), 1, text=A1))
    await h.run()
    await h.deliver(h.u.post(two(h), 2, text="کنسرت بزرگ رپ فارسی ماه آینده در تهران"))
    await h.run()
    await h.collect()
    listing = (await h.command(OWNER, "/artists candidates"))[0]
    assert "هیچ‌کس" in listing and "پیشنهادی" in listing
    (candidate,) = await rows(h, Artist)
    assert "✅" in (await h.command(OWNER, f"/artists verify {candidate.id}"))[0]

    events = await rows(h, Event)
    assert len(events) == 2
    listing = (await h.command(OWNER, "/events"))[0]
    assert f"• {events[0].id} 🟡 گزارش" in listing and f"• {events[1].id} بدون ادعا" in listing
    details = (await h.command(OWNER, f"/event {events[0].id}"))[0]
    assert "@rap_source" in details and "انتشار · رخ‌داد" in details and "هیچ‌کس" in details
    assert "عدد" in (await h.command(OWNER, "/event abc"))[0]
    assert "مثل" in (await h.command(OWNER, f"/event {events[0].id} merge x"))[0]

    # an admin says the two events are one piece of news
    reply = (await h.command(OWNER, f"/event {events[0].id} merge {events[1].id}"))[0]
    assert "✅" in reply
    keep, gone = await rows(h, Event)
    assert keep.member_count == 2 and gone.state == "merged" and gone.merged_into == keep.id
    members = await rows(h, EventMember)
    assert {m.event_id for m in members} == {keep.id}
    assert [m.linked_by for m in members] == ["new", "admin"]
    assert "ادغام‌شده" in (await h.command(OWNER, f"/event {keep.id} merge {gone.id}"))[0]
    assert len(h.destination()) == 2  # nothing already out is touched
