"""Phase 4 end to end (docs/DECISIONS.md D-37 … D-41): importance, breaking news «🚨» (at publish
time and after a second source), the caps and the admins' switch, trends, the artist timeline,
release fields with their statuses, and disses that stay «تأییدنشده» until confirmed.
FakeTelegram, FakeAIProvider (``vectors`` decide which texts are one piece of news) — no network,
no real AI. Every test runs on SQLite and, when configured, on PostgreSQL."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

from tests.conftest import DEST_ID, OWNER, SOURCE2_ID, SOURCE_ID, STRANGER, Harness, make_harness
from tests.integration.test_intelligence import SAME, facts_for, release, rewrite_both, rows, two
from wanger_rapnews.ai.fake import FakeAIProvider
from wanger_rapnews.ai.provider import (
    FactArtist,
    FactClaim,
    FactsOutput,
    FactWork,
    VerifyOutput,
)
from wanger_rapnews.bot.texts import ACCESS_DENIED
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.enums import ClaimKind, ClaimSlot, EntityRole, Verification, WorkKind
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Album, Artist, Diss, Event, TrendingTopic

#: a third source channel (only the trending test needs three independent origins)
SOURCE3_ID = -1005555555555

T1 = "آلبوم «سکوت» از هیچ‌کس امروز منتشر شد و در همهٔ پلتفرم‌ها در دسترس است"
T2 = "هیچ‌کس با «سکوت» برگشت؛ آلبوم تازه‌اش را امشب برای شنونده‌ها فرستاد"
Q1 = "آلبوم «سکوت» از هیچ‌کس امروز منتشر شد"
Q2 = "هیچ‌کس با «سکوت» برگشت"


@pytest.fixture
async def fake() -> FakeAIProvider:
    return FakeAIProvider()


def tuned(cfg: AppConfig, section: str, **values: Any) -> AppConfig:
    """The config with other values in one ``pipeline`` section (the models are frozen)."""
    changed = getattr(cfg.pipeline, section).model_copy(update=values)
    return cfg.model_copy(update={"pipeline": cfg.pipeline.model_copy(update={section: changed})})


async def start(db: Database, cfg: AppConfig, fake: FakeAIProvider) -> Harness:
    """Two Persian source channels (@rap_source, @rap_two), @rap_dest, the fake AI."""
    h = make_harness(db, cfg, ai=fake)
    h.u.date = int(h.clock.now().timestamp())
    await h.rt.start()
    await h.setup_channels()
    h.tg.add_channel(SOURCE2_ID, "rap_two", "Rap Two")
    replies = await h.command(OWNER, "/addsourcechannel @rap_two")
    assert any("✅" in r for r in replies), replies
    return h


@pytest.fixture
async def hr(db: Database, cfg: AppConfig, fake: FakeAIProvider) -> AsyncIterator[Harness]:
    h = await start(db, cfg, fake)
    yield h
    await h.rt.close()


async def star(h: Harness, name: str = "هیچ‌کس", priority: int = 95) -> Artist:
    """A verified artist of the registry with a high NEWS priority."""
    assert "✅" in (await h.command(OWNER, f"/artists add {name}"))[0]
    artist = next(a for a in await rows(h, Artist) if a.stage_name == name)
    assert "✅" in (await h.command(OWNER, f"/artists priority {artist.id} {priority}"))[0]
    return artist


def official_unless_rumour(text: str) -> VerifyOutput:
    """The fake AI's verdict on one text: «رسمی» (capped by the source's reliability)."""
    if "شایعه" in text:
        return VerifyOutput(verification=Verification.RUMOR, reason="fake")
    return VerifyOutput(verification=Verification.OFFICIAL, reason="fake")


def edits_to_dest(h: Harness) -> list[dict[str, Any]]:
    return [p for m, p in h.tg.calls if m == "editMessageText" and p["chat_id"] == DEST_ID]


# ------------------------------------------------------------------ breaking news (D-37, D-38)


async def test_a_second_source_makes_it_breaking_and_the_published_post_gets_the_mark(
    hr: Harness, fake: FakeAIProvider
) -> None:
    h = hr
    await rewrite_both(h)
    await star(h)
    fake.vectors = {"سکوت": SAME}
    fake.outputs["extract_facts"] = facts_for(release(Q1), release(Q2), artists=("هیچ‌کس",))
    await h.deliver(h.u.post(h.source(), 1, text=T1))
    await h.run()
    (message,) = h.destination()
    assert "🚨" not in message["text"]  # one unconfirmed source is never breaking news
    await h.collect()
    (event,) = await rows(h, Event)
    assert event.importance is not None and event.breaking_at is None
    assert event.verification == "reported"
    assert set((event.importance_details or {})["parts"]) >= {"category", "artist", "sources"}
    assert (event.importance_details or {})["parts"]["artist"] == 95

    await h.deliver(h.u.post(two(h), 2, text=T2))
    await h.run()
    await h.collect()  # confirmed by a second origin → breaking → the message is edited
    (event,) = await rows(h, Event)
    assert event.verification == "confirmed", event.verification_details
    assert event.importance is not None and event.importance >= 75, event.importance_details
    assert event.breaking_at is not None
    (message,) = h.destination()
    assert message.get("edited") is True
    assert message["text"].startswith("🚨 خبر فوری")
    assert "📌 وضعیت: تأییدشده 🔵" in message["text"]
    post = await h.post(SOURCE_ID, 1)
    assert post.breaking_at is not None
    # each edit once: a later refresh sends nothing more
    done = len(edits_to_dest(h))
    await h.collect()
    await h.collect()
    assert len(edits_to_dest(h)) == done
    listing = (await h.command(OWNER, "/events"))[0]
    assert "🚨" in listing and "اهمیت" in listing
    details = (await h.command(OWNER, f"/event {event.id}"))[0]
    assert "اهمیت:" in details and "هنرمند ۹۵" in details and "🚨 خبر فوری از" in details


async def test_an_official_post_goes_out_breaking_and_a_rumour_never_does(
    db: Database, cfg: AppConfig, fake: FakeAIProvider
) -> None:
    """At publish time: an official source's news is «🚨» if important enough; a rumour is not,
    whatever its importance (golden rule 1)."""
    h = await start(db, tuned(cfg, "breaking", min_importance=40), fake)
    try:
        await rewrite_both(h)
        await star(h)
        reply = await h.command(OWNER, "/sourcesettings @rap_source reliability official")
        assert any("✅" in r for r in reply), reply
        fake.outputs["verify"] = official_unless_rumour
        await h.deliver(h.u.post(h.source(), 1, text=T1))
        await h.run()
        (message,) = h.destination()
        post = await h.post(SOURCE_ID, 1)
        assert post.verification == "official", post.verification
        assert message["text"].startswith("🚨 خبر فوری"), message["text"]
        assert post.breaking_at is not None
        (event,) = await rows(h, Event)
        assert event.breaking_at == post.breaking_at  # the event got its mark after the send
        assert event.importance is not None

        rumour = "شایعه: گفته می‌شود هیچ‌کس آلبوم «فردا» را آماده کرده؛ هنوز تأیید نشده"
        fake.vectors = {"فردا": [0.0, 0.0, 1.0, 0.0]}
        await h.deliver(h.u.post(two(h), 2, text=rumour))
        await h.run()
        second = await h.post(SOURCE2_ID, 2)
        assert second.breaking_at is None
        assert all("🚨" not in m["text"] for m in h.destination()[1:])
    finally:
        await h.rt.close()


async def test_the_caps_and_the_admins_switch(
    db: Database, cfg: AppConfig, fake: FakeAIProvider
) -> None:
    h = await start(db, tuned(cfg, "breaking", min_importance=40, max_per_hour=1), fake)
    try:
        await rewrite_both(h)
        await star(h)
        await h.command(OWNER, "/sourcesettings @rap_source reliability official")
        fake.outputs["verify"] = official_unless_rumour
        fake.vectors = {"سکوت": SAME, "کنسرت": [0.0, 0.0, 1.0, 0.0], "تور": [0, 0, 0, 1.0]}
        await h.deliver(h.u.post(h.source(), 1, text=T1))
        await h.run()
        concert = "هیچ‌کس کنسرت بزرگ خود را برای ماه آینده در تهران اعلام کرد"
        await h.deliver(h.u.post(h.source(), 2, text=concert))
        await h.run()
        first, second = h.destination()
        assert first["text"].startswith("🚨") and not second["text"].startswith("🚨")
        assert (await h.post(SOURCE_ID, 2)).breaking_at is None  # one an hour

        # the admins switch it off: nothing is marked, whatever its importance
        h.clock.advance(2 * 3600)
        h.u.date = int(h.clock.now().timestamp())
        reply = (await h.command(OWNER, "/settings breaking off"))[0]
        assert "breaking (🚨 خبر فوری): خاموش" in reply, reply
        tour = "هیچ‌کس تور اروپایی خود را با ده اجرا اعلام کرد"
        await h.deliver(h.u.post(h.source(), 3, text=tour))
        await h.run()
        assert not h.destination()[2]["text"].startswith("🚨")
        assert "❌" in (await h.command(OWNER, "/settings breaking maybe"))[0]
        assert (await h.command(STRANGER, "/settings breaking on")) == [ACCESS_DENIED]
    finally:
        await h.rt.close()


# ------------------------------------------------------------------ trends and timeline (D-39)


def mention(name: str) -> Callable[[str], FactsOutput]:
    return lambda text: FactsOutput(artists=[FactArtist(name=name, role=EntityRole.MAIN)])


async def test_trending_names_and_the_artist_timeline(hr: Harness, fake: FakeAIProvider) -> None:
    h = hr
    artist = await star(h, "یاس", 70)
    fake.outputs["extract_facts"] = mention("یاس")
    texts = [
        "یاس آلبوم تازه‌اش را اعلام کرد",
        "یاس در کنسرت تهران روی صحنه رفت",
        "یاس با یک موزیک‌ویدیو برگشت",
    ]
    # unrelated texts (the fake AI's vectors from their hash): three events
    for n, (chat, text) in enumerate(
        [(h.source(), texts[0]), (two(h), texts[1]), (h.source(), texts[2])], start=1
    ):
        await h.deliver(h.u.post(chat, n, text=text))
        await h.run()
    await h.collect()
    events = await rows(h, Event)
    assert len(events) == 3
    # three events, but only two independent origins: one channel's two posts are one origin
    reply = (await h.command(OWNER, "/trending"))[0]
    assert "چیزی بیش از معمول نیست" in reply, reply
    h.tg.add_channel(SOURCE3_ID, "rap_three", "Rap Three")
    assert any("✅" in r for r in await h.command(OWNER, "/addsourcechannel @rap_three"))
    third = h.tg.chats[SOURCE3_ID]
    await h.deliver(h.u.post(third, 4, text="یاس جایزهٔ بهترین آلبوم سال را برد"))
    await h.run()
    await h.collect()
    reply = (await h.command(OWNER, "/trending fa 6"))[0]
    assert "۱. یاس" in reply and "۳ منبع مستقل" in reply, reply
    assert "❌" in (await h.command(OWNER, "/trending fa 999"))[0]

    timeline = (await h.command(OWNER, f"/timeline {artist.id}"))[0]
    assert "خط زمانی یاس" in timeline and timeline.count("/event") == 4, timeline
    assert "نه ارزش هنری" in timeline
    by_name = (await h.command(OWNER, "/timeline یاس"))[0]
    assert by_name == timeline
    assert "پیدا نشد" in (await h.command(OWNER, "/timeline ناشناس"))[0]
    assert (await h.command(STRANGER, "/trending")) == [ACCESS_DENIED]


async def test_the_collector_stores_a_trending_snapshot(
    db: Database, cfg: AppConfig, fake: FakeAIProvider
) -> None:
    h = await start(db, tuned(cfg, "trending", min_mentions=1, min_ratio=1.0), fake)
    try:
        await star(h, "یاس", 70)
        fake.outputs["extract_facts"] = mention("یاس")
        fake.vectors = {"یاس": SAME}
        await h.deliver(h.u.post(h.source(), 1, text="یاس آلبوم تازه‌اش را اعلام کرد"))
        await h.run()
        await h.collect()
        await h.collect()  # once an hour: the second cycle stores nothing more
        stored = [t for t in await rows(h, TrendingTopic) if t.name == "یاس"]
        assert len(stored) == 1, stored
        assert stored[0].rank == 1 and stored[0].mentions == 1 and stored[0].events
        h.clock.advance(61 * 60)
        await h.collect()
        assert len([t for t in await rows(h, TrendingTopic) if t.name == "یاس"]) == 2
    finally:
        await h.rt.close()


# ------------------------------------------------------------------ releases (D-40)


def album_facts(quote_of: dict[str, str], **values: Any) -> Callable[[str], FactsOutput]:
    """The AI names the album «سکوت» with release details inside the quote of each text."""

    def answer(text: str) -> FactsOutput:
        quote = next((q for k, q in quote_of.items() if k in text), None)
        return FactsOutput(
            artists=[FactArtist(name="هیچ‌کس", role=EntityRole.MAIN)],
            works=[
                FactWork(title="سکوت", kind=WorkKind.ALBUM, artist="هیچ‌کس", quote=quote, **values)
            ],
            claims=[release(q) for q in quote_of.values() if q in text],
        )

    return answer


async def test_release_fields_each_with_its_status(hr: Harness, fake: FakeAIProvider) -> None:
    h = hr
    await rewrite_both(h)
    await star(h)
    r1 = "آلبوم «سکوت» از هیچ‌کس با همکاری یاس ۲۰ آذر ۱۴۰۵ در اسپاتیفای منتشر شد"
    r2 = "هیچ‌کس «سکوت» را با همکاری یاس ۲۰ آذر ۱۴۰۵ منتشر کرد"
    fake.vectors = {"سکوت": SAME}
    fake.outputs["extract_facts"] = album_facts(
        {"اسپاتیفای": r1, "را با همکاری": r2},
        status="released",
        featured=["یاس"],
        release_date="۲۰ آذر ۱۴۰۵",
        platforms=["اسپاتیفای"],
        label="بامداد",  # not in either text: dropped
    )
    await h.deliver(h.u.post(h.source(), 1, text=r1 + "\nhttps://open.spotify.com/album/abc"))
    await h.run()
    await h.collect()
    (album,) = await rows(h, Album)
    assert album.status == "unconfirmed" and album.release_date is None  # one source: «گزارش»
    fields = (album.facts or {})["fields"]
    assert fields["release_date"][0]["status"] == "reported"
    assert fields["release_date"][0]["value"] == "2026-12-11"
    assert {v["value"] for v in fields["platforms"]} == {"Spotify"}
    assert "label" not in fields
    details = (await h.command(OWNER, f"/release a{album.id}"))[0]
    assert "تأییدنشده" in details and "🟡 گزارش" in details and "@rap_source" in details

    await h.deliver(h.u.post(two(h), 2, text=r2))
    await h.run()
    await h.collect()
    (album,) = await rows(h, Album)
    assert album.status == "released"
    assert str(album.release_date) == "2026-12-11"
    assert album.featured == ["یاس"]
    assert album.platforms == []  # one origin named it: stays «گزارش»
    assert album.official_url is None  # no official source
    listing = (await h.command(OWNER, "/releases"))[0]
    assert f"a{album.id}" in listing and "منتشرشده" in listing and "2026-12-11" in listing
    details = (await h.command(OWNER, f"/release a{album.id}"))[0]
    assert "🔵 تأییدشده" in details and "تاریخ انتشار: 2026-12-11" in details
    assert "مثل" in (await h.command(OWNER, "/release 12"))[0]
    assert "چنین اثری نیست" in (await h.command(OWNER, "/release a999"))[0]


# ------------------------------------------------------------------ disses (D-41)


def diss_facts(*quotes: str) -> Callable[[str], FactsOutput]:
    def answer(text: str) -> FactsOutput:
        return FactsOutput(
            artists=[
                FactArtist(name=n, role=r)
                for n, r in (("هیچ‌کس", EntityRole.MAIN), ("یاس", EntityRole.TARGET))
                if n in text
            ],
            claims=[
                FactClaim(kind=ClaimKind.DISS, slot=ClaimSlot.HAPPENED, quote=q, main=True)
                for q in quotes
                if q in text
            ],
        )

    return answer


async def test_a_diss_is_unconfirmed_until_a_second_source(
    hr: Harness, fake: FakeAIProvider
) -> None:
    h = hr
    await rewrite_both(h)
    await star(h)
    await star(h, "یاس", 60)
    d1 = "هیچ‌کس در ترک تازه‌اش یاس را دیس کرد"
    d2 = "ترک دیس هیچ‌کس علیه یاس منتشر شد"
    fake.vectors = {"دیس": SAME}
    fake.outputs["extract_facts"] = diss_facts(d1, d2)
    similar = "یاس و هیچ‌کس هر دو امشب ترک تازه دادند"  # similar words, no diss in it
    fake.vectors["امشب"] = [0.0, 0.0, 1.0, 0.0]
    await h.deliver(h.u.post(h.source(), 3, text=similar))
    await h.run()
    await h.deliver(h.u.post(h.source(), 1, text=d1))
    await h.run()
    await h.collect()
    (diss,) = await rows(h, Diss)
    assert (diss.kind, diss.status, diss.line, diss.origins) == (
        "diss",
        "unconfirmed",
        "reported",
        1,
    )
    names = {a.id: a.stage_name for a in await rows(h, Artist)}
    assert (names[diss.from_artist_id or 0], names[diss.to_artist_id or 0]) == ("هیچ‌کس", "یاس")
    listing = (await h.command(OWNER, "/disses"))[0]
    assert "هیچ‌کس ← دیس → یاس" in listing and "تأییدنشده (Unconfirmed)" in listing, listing

    await h.deliver(h.u.post(two(h), 2, text=d2))
    await h.run()
    await h.collect()
    (diss,) = await rows(h, Diss)
    assert (diss.status, diss.line, diss.origins) == ("confirmed", "confirmed", 2)
    beef = (await h.command(OWNER, "/beef هیچ‌کس | یاس"))[0]
    assert (
        "خط زمانی دیس" in beef and "تأییدشده" in beef and "Unconfirmed" not in beef.split("\n")[1]
    )
    assert "شناسهٔ 999 نیست" in (await h.command(OWNER, "/beef 999"))[0]
    alone = (await h.command(OWNER, "/beef یاس"))[0]  # one side: all its disses
    assert "خط زمانی دیس — یاس" in alone
    timeline = (await h.command(OWNER, "/timeline هیچ‌کس"))[0]
    assert "⚔️" in timeline
    assert (await h.command(STRANGER, "/disses")) == [ACCESS_DENIED]
