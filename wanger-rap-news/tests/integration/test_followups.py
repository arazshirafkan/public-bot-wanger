"""Follow-ups of Phases 3 to 6 (PLAN.md's TODOs; docs/DECISIONS.md D-51 …). FakeTelegram and
FakeAIProvider: no network, no real AI."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.conftest import (
    ADMIN2,
    OWNER,
    SOURCE2_ID,
    SOURCE_ID,
    STRANGER,
    Harness,
    make_harness,
    make_settings,
)
from tests.integration.test_intelligence import (
    A1,
    A2,
    OTHER,
    SAME,
    facts_for,
    intelligence,
    release,
    rewrite_both,
    rows,
    two,
)
from tests.integration.test_phase5 import NEWS, TEHRAN_21, briefs, correct, published
from tests.integration.test_phase6 import (
    ALBUM,
    DASH_TOKEN,
    ROUTE_FA,
    ROUTE_RU,
    RU_HEADLINE,
    RU_TEXT,
    copies,
    login,
    said,
    tick,
)
from tests.integration.test_rap import (
    SOURCE3_ID,
    album_facts,
    diss_facts,
    star,
    start,
    tuned,
)
from wanger_rapnews.ai.fake import FakeAIProvider
from wanger_rapnews.ai.provider import (
    AIFailed,
    FactArtist,
    FactClaim,
    FactsOutput,
    FactWork,
    RewriteOutput,
    SensitiveOutput,
    TranslateOutput,
)
from wanger_rapnews.api.app import create_app
from wanger_rapnews.bot.texts import ACCESS_DENIED
from wanger_rapnews.config.models import AppConfig, LanguageTerm, TerminologyConfig
from wanger_rapnews.core.telegram_client import TelegramNotSent, TelegramUncertain
from wanger_rapnews.enums import ClaimKind, ClaimSlot, EntityRole, WorkKind
from wanger_rapnews.observability.dashboard import LOGIN_FAILURES_PREFIX, DashboardData
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import (
    Album,
    Artist,
    Claim,
    Diss,
    Event,
    EventEntity,
    EventMember,
    Evidence,
    PublishedPost,
    SystemLog,
    Translation,
)
from wanger_rapnews.storage.repositories import short_id

RU_DEST = -1005555555555
RU_SOURCE = -1007777777777


@pytest.fixture
async def fake() -> FakeAIProvider:
    return FakeAIProvider()


@pytest.fixture
async def hf(db: Database, cfg: AppConfig, fake: FakeAIProvider) -> AsyncIterator[Harness]:
    """``ready``'s Persian source and channel with AI, plus a Russian channel and a Russian
    source in Telegram (not registered yet)."""
    h = make_harness(db, cfg, ai=fake)
    await h.rt.start()
    await h.setup_channels()
    h.tg.add_channel(RU_DEST, "rus_rap", "Русский рэп")
    h.tg.add_channel(RU_SOURCE, "ru_source", "Rap Source RU")
    yield h
    await h.rt.close()


# ------------------------------------------------- D-51: a post waits for its language's channel
async def test_a_post_waits_for_its_channel_without_asking_the_ai(
    hf: Harness, fake: FakeAIProvider
) -> None:
    h = hf
    reply = (await h.command(OWNER, "/addsourcechannel @ru_source ru"))[0]
    assert "⚠️ هنوز کانال مقصدی برای زبان روسی (ru)" in reply
    assert "پستی که بیش از ۴۸ ساعت منتظر بماند، منتشر نمی‌شود" in reply
    asked = len(fake.calls)
    await h.deliver(h.u.post(h.tg.chats[RU_SOURCE], 5, text="Новый альбом выйдет в пятницу."))
    await h.run()
    h.clock.advance(11 * 60)  # looked at again after its wait: still no channel
    await h.run()
    assert (await h.post(RU_SOURCE, 5)).processing_status == "received"
    assert len(fake.calls) == asked  # nothing was asked of the AI for a missing channel
    assert h.tg.sent(RU_DEST) == []
    await h.command(OWNER, "/setdestination @rus_rap ru")
    await h.run()  # the channel wakes its waiting post at once
    assert len(h.tg.sent(RU_DEST)) == 1
    assert (await h.post(RU_SOURCE, 5)).processing_status == "published"


async def test_a_post_that_waited_too_long_is_never_published(hf: Harness) -> None:
    h = hf
    await h.command(OWNER, "/addsourcechannel @ru_source ru")
    await h.deliver(h.u.post(h.tg.chats[RU_SOURCE], 6, text="Старая новость."))
    await h.run()
    h.clock.advance(49 * 3600)
    await h.command(OWNER, "/setdestination @rus_rap ru")
    await h.run()
    post = await h.post(RU_SOURCE, 6)
    assert post.processing_status == "rejected"
    assert post.status_reason == "too old when first processed"
    assert h.tg.sent(RU_DEST) == []  # a new channel does not start with old news
    # a post that arrives now is fresh and goes out as usual
    await h.deliver(h.u.post(h.tg.chats[RU_SOURCE], 7, text="Свежая новость."))
    await h.run()
    assert len(h.tg.sent(RU_DEST)) == 1


# ------------------------------------------------- an event with a diss can be merged
@pytest.fixture
async def hd(db: Database, cfg: AppConfig, fake: FakeAIProvider) -> AsyncIterator[Harness]:
    """Two Persian source channels (@rap_source, @rap_two), @rap_dest, the fake AI."""
    h = await start(db, cfg, fake)
    yield h
    await h.rt.close()


async def test_an_event_with_a_diss_can_be_merged(hd: Harness, fake: FakeAIProvider) -> None:
    """The merged event's diss follows it with its claim (PostgreSQL refused the merge: the
    merged event's claims were deleted while its diss still pointed at one)."""
    h = hd
    await rewrite_both(h)
    await star(h)
    await star(h, "یاس", 60)
    d1 = "هیچ‌کس در ترک تازه‌اش یاس را دیس کرد"
    fake.vectors = {"دیس": SAME, "کنسرت": OTHER}
    fake.outputs["extract_facts"] = diss_facts(d1)
    await h.deliver(h.u.post(h.source(), 1, text=d1))
    await h.run()
    await h.deliver(h.u.post(two(h), 2, text="کنسرت بزرگ رپ فارسی ماه آینده در تهران"))
    await h.run()
    await h.collect()
    (diss,) = await rows(h, Diss)
    first, second = await rows(h, Event)
    assert diss.event_id == first.id and diss.claim_id is not None
    reply = (await h.command(OWNER, f"/event {second.id} merge {first.id}"))[0]
    assert "✅" in reply, reply
    (diss,) = await rows(h, Diss)
    claims = {c.id: c for c in await rows(h, Claim)}
    assert diss.event_id == second.id
    assert diss.claim_id in claims and claims[diss.claim_id].event_id == second.id


# ------------------------------------------------- D-52: an item split out of its event
def edits(h: Harness) -> int:
    return len([m for m, _ in h.tg.calls if m == "editMessageText"])


async def test_an_item_split_from_its_event_gets_its_own(hd: Harness, fake: FakeAIProvider) -> None:
    """The second source was not this news after all: it leaves with its evidence, the
    published «📌» line stays as it was raised, and the item is still not published until an
    admin approves it."""
    h = hd
    await rewrite_both(h)
    assert "✅" in (await h.command(OWNER, "/artists add هیچ‌کس"))[0]
    fake.vectors = {"سکوت": SAME}
    q1 = "آلبوم «سکوت» از هیچ‌کس امروز منتشر شد"
    q2 = "هیچ‌کس با «سکوت» برگشت"
    fake.outputs["extract_facts"] = facts_for(release(q1), release(q2), artists=("هیچ‌کس",))
    await h.deliver(h.u.post(h.source(), 1, text=A1))
    await h.run()
    await h.collect()
    await h.deliver(h.u.post(two(h), 2, text=A2))
    await h.run()
    await h.collect()
    first, second = await h.post(SOURCE_ID, 1), await h.post(SOURCE2_ID, 2)
    assert second.processing_status == "ignored_duplicate"
    assert first.verification == "confirmed"  # two origins raised the published line
    (event,) = await rows(h, Event)
    edited = edits(h)
    sid = short_id(second.id)

    # what an admin cannot split
    assert "مثل" in (await h.command(OWNER, f"/event {event.id} split"))[0]
    lead = (await h.command(OWNER, f"/event {event.id} split {short_id(first.id)}"))[0]
    assert "پست اصلیِ رویداد جدا نمی‌شود" in lead
    assert "پیدا نشد" in (await h.command(OWNER, f"/event 999 split {sid}"))[0]
    assert "معتبر نیست" in (await h.command(OWNER, f"/event {event.id} split xyz"))[0]
    assert len(await rows(h, Event)) == 1

    reply = (await h.command(OWNER, f"/event {event.id} split {sid}"))[0]
    assert "✅" in reply and f"/approve {sid}" in reply, reply
    old, new = await rows(h, Event)
    assert (old.member_count, old.origin_count) == (1, 1)
    assert (new.member_count, new.origin_count, new.lead_post_id) == (1, 1, second.id)
    assert new.scene == old.scene and new.published_at is None
    members = await rows(h, EventMember)
    assert [(m.event_id, m.role, m.linked_by) for m in members] == [
        (old.id, "lead", "new"),
        (new.id, "lead", "admin"),
    ]
    assert members[1].similarity is None
    # each event has its own claim and evidence now
    claims = await rows(h, Claim)
    assert sorted((c.event_id, c.origins) for c in claims) == [(old.id, 1), (new.id, 1)]
    by_id = {c.id: c for c in claims}
    evidence = {e.member_id: e for e in await rows(h, Evidence)}
    assert by_id[evidence[members[1].id].claim_id].event_id == new.id
    assert by_id[evidence[members[1].id].claim_id].main is True
    # the old event computes one origin again, but a published line is never lowered
    assert old.verification == "reported"
    assert (await h.post(SOURCE_ID, 1)).verification == "confirmed"
    assert edits(h) == edited and len(h.destination()) == 1
    # the registry artist its own text names is linked to its new event too
    links = {(e.event_id, e.role) for e in await rows(h, EventEntity) if e.kind == "artist"}
    assert (old.id, "main") in links and (new.id, "mentioned") in links
    # it is not a member of the old event any more, and still a duplicate until approved
    assert "عضو رویداد" in (await h.command(OWNER, f"/event {old.id} split {sid}"))[0]
    assert (await h.post(SOURCE2_ID, 2)).processing_status == "ignored_duplicate"
    assert "@rap_two" in (await h.command(OWNER, f"/event {new.id}"))[0]
    assert "✅" in (await h.command(OWNER, f"/approve {sid}"))[0]
    await h.run()
    assert len(h.destination()) == 2


async def test_a_copy_is_never_split(hd: Harness, fake: FakeAIProvider) -> None:
    """An exact copy is the same text, so the same news: /approve is the way to publish it."""
    h = hd
    fake.vectors = {"سکوت": SAME}
    await h.deliver(h.u.post(h.source(), 1, text=A1))
    await h.run()
    await h.deliver(h.u.post(two(h), 2, text=A1))
    await h.run()
    copy = await h.post(SOURCE2_ID, 2)
    assert copy.status_reason == "exact duplicate"
    (event,) = await rows(h, Event)
    reply = (await h.command(OWNER, f"/event {event.id} split {short_id(copy.id)}"))[0]
    assert "کپی متنیِ همان خبر" in reply and f"/approve {short_id(copy.id)}" in reply
    assert len(await rows(h, Event)) == 1


async def test_a_wrong_merge_is_undone_with_split(hd: Harness, fake: FakeAIProvider) -> None:
    h = hd
    fake.vectors = {"سکوت": SAME, "کنسرت": OTHER}
    await h.deliver(h.u.post(h.source(), 1, text=A1))
    await h.run()
    await h.deliver(h.u.post(two(h), 2, text="کنسرت بزرگ رپ فارسی ماه آینده در تهران"))
    await h.run()
    keep, gone = await rows(h, Event)
    assert "✅" in (await h.command(OWNER, f"/event {keep.id} merge {gone.id}"))[0]
    concert = await h.post(SOURCE2_ID, 2)
    sid = short_id(concert.id)
    assert "ادغام شده" in (await h.command(OWNER, f"/event {gone.id} split {sid}"))[0]
    reply = (await h.command(OWNER, f"/event {keep.id} split {sid}"))[0]
    assert "✅" in reply and "/approve" not in reply  # it is out: nothing to approve
    keep, gone, new = await rows(h, Event)
    assert (keep.member_count, keep.embedded_members) == (1, 1)
    assert (new.member_count, new.lead_post_id) == (1, concert.id)
    assert new.published_at is not None  # its new event is already out
    assert [round(float(x), 6) for x in keep.centroid or []] == SAME
    assert [round(float(x), 6) for x in new.centroid or []] == OTHER
    assert len(h.destination()) == 2


# ------------------------------------------------- D-53: a note under a translated copy
NOTE = "تاریخ انتشار آلبوم اصلاح شد"
RU_NOTE = "Дата выхода альбома исправлена"


@pytest.fixture
async def hn(db: Database, cfg: AppConfig, fake: FakeAIProvider) -> AsyncIterator[Harness]:
    """``ready`` with AI and a Russian routed channel (@rus_route) for the Persian news."""
    h = make_harness(db, cfg, ai=fake)
    await h.rt.start()
    await h.setup_channels()
    h.tg.add_channel(ROUTE_RU, "rus_route", "Русский рэп")
    assert said(await h.command(OWNER, "/route add @rus_route ru"), "✅")
    assert said(await h.command(OWNER, "/route @rus_route scenes fa"), "✅")
    fake.outputs["rewrite"] = RewriteOutput(headline=RU_HEADLINE, text=RU_TEXT)
    fake.outputs["translate"] = lambda text: TranslateOutput(
        text=RU_NOTE if NOTE in text else text, source_language="fa"
    )
    yield h
    await h.rt.close()


def notes_in(h: Harness) -> list[dict[str, object]]:
    return [m for m in h.tg.sent(ROUTE_RU) if "Исправление" in str(m.get("text"))]


async def test_an_admins_note_is_translated_under_a_translated_copy(hn: Harness) -> None:
    h = hn
    post = await published(h, 10, ALBUM)
    await tick(h)
    (copy_msg,) = h.tg.sent(ROUTE_RU)
    assert said(await correct(h, f"{short_id(post.id)} {NOTE}"), "اصلاح خبر", "منتشر شد")
    await tick(h)
    (note,) = notes_in(h)
    text = str(note.get("text"))
    assert RU_NOTE in text and NOTE not in text  # never the Persian note in the Russian channel
    assert "@rap_source" in text  # the attribution under it (golden rule 4)
    assert note.get("reply_to") == copy_msg["message_id"]
    await tick(h)  # never twice
    assert len(notes_in(h)) == 1
    translations = [t for t in await rows(h, Translation) if t.text == RU_NOTE]
    assert len(translations) == 1 and translations[0].target_language == "ru"  # audited (D-24)


async def test_a_reviewed_news_note_waits_for_an_admins_ok(hn: Harness) -> None:
    h = hn
    await h.deliver(h.u.post(h.source(), 10, text="جنجال تازه میان دو رپر بعد از یک مصاحبه"))
    await h.run()
    post = await h.post(SOURCE_ID, 10)
    assert post.processing_status == "pending_review"
    await h.command(OWNER, f"/approve {short_id(post.id)}")
    await tick(h)
    (card,) = [m for m in h.tg.sent(OWNER) if "rc:a:" in str(m.get("reply_markup"))]
    (copy,) = await copies(h)
    await h.click(OWNER, f"rc:a:{copy.id}", card)
    await tick(h)
    assert len(h.tg.sent(ROUTE_RU)) == 1  # the copy, after its own ✅
    before = len(h.tg.sent(OWNER))
    await correct(h, f"{short_id(post.id)} {NOTE}")
    await tick(h)
    assert notes_in(h) == []  # the news was reviewed: its translated note waits for a human
    cards = [m for m in h.tg.sent(OWNER)[before:] if "ترجمهٔ یادداشت" in str(m.get("text"))]
    assert len(cards) == 1 and RU_NOTE in cards[0]["text"] and NOTE in cards[0]["text"]
    button = cards[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    assert button.startswith(f"rn:a:{copy.id}.")
    assert said(await h.click(OWNER, button, cards[0]), "✅")
    await tick(h)
    (note,) = notes_in(h)
    assert RU_NOTE in str(note.get("text"))
    assert said(await h.click(OWNER, button, cards[0]), "منتظر تصمیم نیست")
    # a second note an admin rejects never reaches the channel
    before = len(h.tg.sent(OWNER))
    await correct(h, f"{short_id(post.id)} {NOTE} دوباره")
    await tick(h)
    (second,) = [m for m in h.tg.sent(OWNER)[before:] if "ترجمهٔ یادداشت" in str(m.get("text"))]
    reject = second["reply_markup"]["inline_keyboard"][0][1]["callback_data"]
    assert reject.startswith("rn:r:")
    assert said(await h.click(OWNER, reject, second), "❌")
    await tick(h)
    assert len(notes_in(h)) == 1


async def test_without_ai_a_note_waits_for_it(hn: Harness, fake: FakeAIProvider) -> None:
    h = hn
    post = await published(h, 10, ALBUM)
    await tick(h)
    await h.command(OWNER, "/settings ai off")
    await correct(h, f"{short_id(post.id)} {NOTE}")
    asked = len(fake.calls)
    await tick(h)
    await tick(h)
    assert notes_in(h) == [] and len(fake.calls) == asked
    assert [m for m in h.tg.sent(ROUTE_RU) if NOTE in str(m.get("text"))] == []
    await h.command(OWNER, "/settings ai on")
    await tick(h)
    (note,) = notes_in(h)
    assert RU_NOTE in str(note.get("text"))


async def test_a_note_the_ai_cannot_translate_is_given_up_and_the_admins_told(
    hn: Harness, fake: FakeAIProvider
) -> None:
    h = hn
    post = await published(h, 10, ALBUM)
    await tick(h)
    fake.errors["translate"] = AIFailed("bad answer")
    await correct(h, f"{short_id(post.id)} {NOTE}")
    routing = h.rt.cfg.pipeline.routing
    before = len(h.tg.sent(OWNER))
    await tick(h)
    asked = translate_calls(fake)
    await tick(h)
    assert translate_calls(fake) == asked  # not again before routing.retry_minutes
    for _ in range(routing.max_attempts):
        h.clock.current += timedelta(minutes=routing.retry_minutes + 1)
        await tick(h)
    (state,) = (await note_states(h)).values()
    assert state["status"] == "failed" and state["attempts"] == routing.max_attempts, state
    assert notes_in(h) == []
    told = [m for m in h.tg.sent(OWNER)[before:] if "ترجمه نشد" in str(m.get("text"))]
    assert len(told) == 1, h.tg.sent(OWNER)[before:]
    del fake.errors["translate"]
    asked = translate_calls(fake)
    h.clock.current += timedelta(minutes=routing.retry_minutes + 1)
    await tick(h)
    assert notes_in(h) == [] and translate_calls(fake) == asked  # given up: never again


def translate_calls(fake: FakeAIProvider) -> int:
    return [op for op, _ in fake.calls].count("translate")


async def note_states(h: Harness) -> dict[str, Any]:
    async with h.rt.db.tx() as repos:
        return await repos.settings.many("route.note.")


async def test_a_note_translated_too_long_is_not_sent(hn: Harness, fake: FakeAIProvider) -> None:
    h = hn
    post = await published(h, 10, ALBUM)
    await tick(h)
    fake.outputs["translate"] = lambda text: TranslateOutput(
        text=("Очень длинная заметка. " * 300) if NOTE in text else text, source_language="fa"
    )
    before = len(h.tg.sent(OWNER))
    await correct(h, f"{short_id(post.id)} {NOTE}")
    await tick(h)
    await tick(h)
    assert notes_in(h) == []
    told = [m for m in h.tg.sent(OWNER)[before:] if "سقف پیام" in str(m.get("text"))]
    assert len(told) == 1, h.tg.sent(OWNER)[before:]


# ------------------------------------------------- D-54: the AI's look at a non-Persian post
RU_NEWS = "Рэпер дал большое интервью о новом альбоме."
RU_EDIT = "Рэпер дал большое интервью о новом альбоме и о своём прошлом."


@pytest.fixture
async def hs(hf: Harness) -> Harness:
    """``hf`` with the Russian source and channel registered."""
    await hf.command(OWNER, "/setdestination @rus_rap ru")
    await hf.command(OWNER, "/addsourcechannel @ru_source ru")
    return hf


def looks(fake: FakeAIProvider) -> list[str]:
    return [text for op, text in fake.calls if op == "detect_sensitive_content"]


def review_cards(h: Harness) -> list[dict[str, Any]]:
    return [
        m
        for m in h.tg.sent(OWNER)
        if str(m.get("text", "")).startswith(("🕵️ پست منتظر تأیید", "✏️ ویرایش حساس"))
    ]


async def test_a_russian_post_the_ai_calls_sensitive_waits_for_a_human(
    hs: Harness, fake: FakeAIProvider
) -> None:
    h = hs
    fake.outputs["detect_sensitive_content"] = SensitiveOutput(
        sensitive=True, topics=["legal"], reason="a court case"
    )
    await h.deliver(h.u.post(h.tg.chats[RU_SOURCE], 5, text=RU_NEWS))
    await h.run()
    post = await h.post(RU_SOURCE, 5)
    assert post.processing_status == "pending_review", post.status_reason
    assert "sensitive_ai" in (post.review or {}).get("reasons", [])
    assert (post.ai_output or {}).get("sensitive_check", {}).get("topics") == ["legal"]
    assert h.tg.sent(RU_DEST) == []
    (card,) = review_cards(h)
    assert "هوش مصنوعی آن را خبر حساس دانست" in card["text"]
    await h.command(OWNER, f"/approve {short_id(post.id)}")
    await h.run()
    assert len(h.tg.sent(RU_DEST)) == 1  # a human looked: it goes out


async def test_a_russian_post_the_ai_finds_harmless_goes_out_after_one_look(
    hs: Harness, fake: FakeAIProvider
) -> None:
    h = hs
    await h.deliver(h.u.post(h.tg.chats[RU_SOURCE], 5, text=RU_NEWS))
    await h.run()
    post = await h.post(RU_SOURCE, 5)
    assert post.processing_status == "published"
    assert looks(fake) == [RU_NEWS]
    assert (post.ai_output or {}).get("sensitive_check", {}).get("sensitive") is False
    checked = [e for e in await rows(h, SystemLog) if e.event == "sensitive_checked"]
    assert len(checked) == 1 and checked[0].telegram_post_id == post.id  # in /post <id>
    # a Persian post: the keyword lists cover it, the AI is not asked
    await h.deliver(h.u.post(h.source(), 6, text="آلبوم تازهٔ یک رپر فردا منتشر می‌شود"))
    await h.run()
    assert (await h.post(SOURCE_ID, 6)).processing_status == "published"
    assert looks(fake) == [RU_NEWS]


async def test_unanswered_a_russian_post_waits_for_a_human(
    hs: Harness, fake: FakeAIProvider
) -> None:
    h = hs
    await h.command(OWNER, "/settings ai off")
    await h.deliver(h.u.post(h.tg.chats[RU_SOURCE], 5, text=RU_NEWS))
    await h.run()
    post = await h.post(RU_SOURCE, 5)
    assert post.processing_status == "pending_review"
    assert "sensitive_unchecked" in (post.review or {}).get("reasons", [])
    assert looks(fake) == [] and h.tg.sent(RU_DEST) == []
    # an AI that fails is no answer either
    await h.command(OWNER, "/settings ai on")
    fake.errors["detect_sensitive_content"] = AIFailed("bad answer")
    await h.deliver(h.u.post(h.tg.chats[RU_SOURCE], 6, text="Новый трек выйдет завтра."))
    await h.run()
    post = await h.post(RU_SOURCE, 6)
    assert post.processing_status == "pending_review"
    assert "sensitive_unchecked" in (post.review or {}).get("reasons", [])
    assert h.tg.sent(RU_DEST) == []


async def test_a_bot_without_ai_keeps_the_keyword_lists(db: Database, cfg: AppConfig) -> None:
    h = make_harness(db, cfg)  # no AI provider (D-07)
    await h.rt.start()
    try:
        await h.setup_channels()
        h.tg.add_channel(RU_DEST, "rus_rap", "Русский рэп")
        h.tg.add_channel(RU_SOURCE, "ru_source", "Rap Source RU")
        await h.command(OWNER, "/setdestination @rus_rap ru")
        await h.command(OWNER, "/addsourcechannel @ru_source ru")
        await h.deliver(h.u.post(h.tg.chats[RU_SOURCE], 5, text=RU_NEWS))
        await h.run()
        assert (await h.post(RU_SOURCE, 5)).processing_status == "published"
        # the Russian keyword list still holds a sensitive post
        await h.deliver(h.u.post(h.tg.chats[RU_SOURCE], 6, text="Рэпер арестован в Москве."))
        await h.run()
        assert (await h.post(RU_SOURCE, 6)).processing_status == "pending_review"
    finally:
        await h.rt.close()


async def test_a_russian_edit_the_ai_calls_sensitive_waits_for_a_human(
    hs: Harness, fake: FakeAIProvider
) -> None:
    h = hs
    fake.outputs["detect_sensitive_content"] = lambda text: SensitiveOutput(
        sensitive="прошлом" in text, topics=["personal"] if "прошлом" in text else []
    )
    await h.deliver(h.u.post(h.tg.chats[RU_SOURCE], 5, text=RU_NEWS))
    await h.run()
    assert (await h.post(RU_SOURCE, 5)).processing_status == "published"
    await h.deliver(h.u.post(h.tg.chats[RU_SOURCE], 5, text=RU_EDIT, edit=True))
    await h.run()
    assert "editMessageText" not in h.tg.methods(RU_DEST)
    post = await h.post(RU_SOURCE, 5)
    assert (post.pending_edit or {}).get("reasons") == ["sensitive_ai"], post.pending_edit
    cards = [m for m in review_cards(h) if "ویرایش حساس" in m["text"]]
    assert len(cards) == 1
    approve = next(
        b["callback_data"]
        for row in cards[0]["reply_markup"]["inline_keyboard"]
        for b in row
        if b["callback_data"].startswith("ed:a:")
    )
    await h.click(OWNER, approve, cards[0])
    await h.run()
    assert RU_EDIT in h.tg.sent(RU_DEST)[0]["text"]  # a human looked: the edit goes out
    assert looks(fake) == [RU_NEWS, RU_EDIT]  # the approved edit is not asked again


# ------------------------------------------------- small follow-ups: /analytics, /status
async def test_analytics_names_a_routed_channel(hn: Harness) -> None:
    h = hn
    await published(h, 10, ALBUM)
    await tick(h)
    assert len(h.tg.sent(ROUTE_RU)) == 1
    (reply,) = await h.command(OWNER, "/analytics")
    line = next(line for line in reply.splitlines() if "نسخهٔ کانال مسیر" in line)
    assert "@rus_route" in line and "روسی (ru)" in line and "کانال مسیر)" in line, line
    assert str(ROUTE_RU) not in reply  # never a bare chat id for a channel the bot knows


async def test_status_does_not_count_its_own_request(hf: Harness) -> None:
    h = hf
    replies = await h.command(OWNER, "/status")
    assert replies and all("به‌روزرسانی پردازش‌نشده" not in r for r in replies), replies


# ------------------------------------------------- a long translation's review card
async def test_a_long_translations_card_is_cut_by_what_telegram_counts(
    hn: Harness, fake: FakeAIProvider
) -> None:
    """Telegram counts a message after its entities are parsed: «&amp;» is one character. The
    card is cut only past that limit, and never inside an entity or a tag."""
    h = hn
    signs = "&" * 3500  # 17 500 characters of HTML, 3 500 that Telegram counts
    fake.outputs["rewrite"] = RewriteOutput(headline=RU_HEADLINE, text=signs)
    await h.deliver(h.u.post(h.source(), 10, text="جنجال تازه میان دو رپر بعد از یک مصاحبه"))
    await h.run()
    post = await h.post(SOURCE_ID, 10)
    await h.command(OWNER, f"/approve {short_id(post.id)}")
    await tick(h)
    (card,) = [m for m in h.tg.sent(OWNER) if "rc:a:" in str(m.get("reply_markup"))]
    assert signs in card["text"]  # whole: within Telegram's limit
    assert re.search(r"&(?!amp;|lt;|gt;|quot;)", str(card["html"])) is None


# ------------------------------------------------- D-55: what still waits after an admin's merge
#: a sensitive post (it waits for an admin) about a concert: its own event until the merge
WAITING_TEXT = "خبر بازداشت هیچ‌کس بعد از کنسرت امشب"
#: the merged event's centroid is halfway between SAME and OTHER: a third report about it
MID = [1.0, 1.0, 0.0, 0.0]


async def a_published_and_a_waiting_event(h: Harness, fake: FakeAIProvider) -> tuple[Any, Any]:
    fake.vectors = {"سکوت": SAME, "کنسرت": OTHER, "میانه": MID}
    await h.deliver(h.u.post(h.source(), 1, text=A1))
    await h.run()
    await h.deliver(h.u.post(two(h), 2, text=WAITING_TEXT))
    await h.run()
    first, waiting = await h.post(SOURCE_ID, 1), await h.post(SOURCE2_ID, 2)
    assert first.processing_status == "published"
    assert waiting.processing_status == "pending_review"
    assert len(await rows(h, Event)) == 2
    return first, waiting


async def test_a_waiting_post_merged_into_a_published_event_is_a_duplicate(
    hd: Harness, fake: FakeAIProvider
) -> None:
    """The machine missed that the two are one piece of news; the admin's merge says so, and the
    post still waiting is the published one's duplicate — never approved by mistake later."""
    h = hd
    first, waiting = await a_published_and_a_waiting_event(h, fake)
    sid = short_id(waiting.id)
    async with h.rt.db.tx() as repos:  # as if its review level were semi-automatic
        post = await repos.posts.get_for_update(waiting.id)
        assert post is not None
        post.auto_approve_at = h.clock.now() + timedelta(minutes=10)
    keep, gone = await rows(h, Event)
    reply = (await h.command(OWNER, f"/event {keep.id} merge {gone.id}"))[0]
    assert "«تکراری»" in reply and f"/approve {sid}" in reply, reply
    assert "خبر اصلیِ رویداد حالا" not in reply
    waiting = await h.post(SOURCE2_ID, 2)
    assert waiting.processing_status == "ignored_duplicate"
    assert waiting.status_reason == "semantic duplicate"
    assert waiting.duplicate_of == first.id and waiting.auto_approve_at is None
    info = waiting.duplicate_info or {}
    assert (info["level"], info["event"], info["merged"], info["by"]) == (
        "semantic",
        keep.id,
        gone.id,
        OWNER,
    )
    keep, _ = await rows(h, Event)
    assert keep.lead_post_id == first.id
    assert sid not in (await h.command(OWNER, "/pending"))[0]
    h.clock.advance(30 * 60)
    await h.run()
    assert len(h.destination()) == 1  # its moment passed: nothing more went out
    logs = [log.context for log in await rows(h, SystemLog) if log.event == "events_merged"]
    assert logs[-1]["duplicates"] == [sid]
    # the admin can still publish it, as any semantic duplicate
    assert "✅" in (await h.command(OWNER, f"/approve {sid}"))[0]
    await h.run()
    assert len(h.destination()) == 2


async def test_merged_the_other_way_what_is_out_becomes_the_lead(
    hd: Harness, fake: FakeAIProvider
) -> None:
    """The kept event's lead only waited and the other was published: the published post is
    the merged event's lead, so the waiting one and later reports are its duplicates."""
    h = hd
    first, waiting = await a_published_and_a_waiting_event(h, fake)
    out, held = await rows(h, Event)
    reply = (await h.command(OWNER, f"/event {held.id} merge {out.id}"))[0]
    assert f"خبر اصلیِ رویداد حالا پست {short_id(first.id)} است" in reply, reply
    assert "منتشر شده بود" in reply and f"/approve {short_id(waiting.id)}" in reply
    out, held = await rows(h, Event)
    assert (out.state, held.state) == ("merged", "open")
    assert held.lead_post_id == first.id and held.title == out.title
    roles = {m.telegram_post_id: m.role for m in await rows(h, EventMember)}
    assert roles == {first.id: "lead", waiting.id: "duplicate"}
    assert (await h.post(SOURCE2_ID, 2)).processing_status == "ignored_duplicate"
    changed = [log for log in await rows(h, SystemLog) if log.event == "event_lead_changed"]
    assert changed[-1].telegram_post_id == first.id
    # a third report of the same news joins the merged event as a duplicate of what is out
    await h.deliver(h.u.post(h.source(), 3, text="میانهٔ شب خبر تازه‌ای از هیچ‌کس رسید"))
    await h.run()
    third = await h.post(SOURCE_ID, 3)
    assert third.processing_status == "ignored_duplicate" and third.duplicate_of == first.id
    assert len(h.destination()) == 1


async def test_two_waiting_leads_leave_one_to_decide(hd: Harness, fake: FakeAIProvider) -> None:
    """Neither is out: the kept event's post still waits for an admin, the other is its
    duplicate — approving both would post the same news twice."""
    h = hd
    fake.vectors = {"سکوت": SAME, "کنسرت": OTHER}
    await h.deliver(h.u.post(h.source(), 1, text="خبر بازداشت هیچ‌کس بعد از انتشار «سکوت»"))
    await h.run()
    await h.deliver(h.u.post(two(h), 2, text=WAITING_TEXT))
    await h.run()
    kept, other = await h.post(SOURCE_ID, 1), await h.post(SOURCE2_ID, 2)
    assert {kept.processing_status, other.processing_status} == {"pending_review"}
    keep, gone = await rows(h, Event)
    reply = (await h.command(OWNER, f"/event {keep.id} merge {gone.id}"))[0]
    assert f"/approve {short_id(other.id)}" in reply and short_id(kept.id) not in reply
    assert (await h.post(SOURCE_ID, 1)).processing_status == "pending_review"
    other = await h.post(SOURCE2_ID, 2)
    assert other.processing_status == "ignored_duplicate" and other.duplicate_of == kept.id
    assert "✅" in (await h.command(OWNER, f"/approve {short_id(kept.id)}"))[0]
    await h.run()
    assert len(h.destination()) == 1


async def test_an_approved_post_is_left_alone_and_named(hd: Harness, fake: FakeAIProvider) -> None:
    """An admin already decided it (it may be on its way out): the merge never touches it,
    and the reply says how to take it down if it goes out twice."""
    h = hd
    _, waiting = await a_published_and_a_waiting_event(h, fake)
    sid = short_id(waiting.id)
    assert "✅" in (await h.command(OWNER, f"/approve {sid}"))[0]
    keep, gone = await rows(h, Event)
    reply = (await h.command(OWNER, f"/event {keep.id} merge {gone.id}"))[0]
    assert f"/correct {sid} delete" in reply and "«تکراری»" not in reply, reply
    assert (await h.post(SOURCE2_ID, 2)).processing_status in ("approved", "published")
    await h.run()
    assert len(h.destination()) == 2


# ------------------------------------------------- D-56: a source edit is read again
Q_RELEASE = "آلبوم «سکوت» از هیچ‌کس امروز منتشر شد"  # in A1
Q_CONCERT = "کنسرت هیچ‌کس در تهران برگزار می‌شود"
EDITED = "هیچ‌کس با «سکوت» برگشت؛ کنسرت هیچ‌کس در تهران برگزار می‌شود"


def concert(quote: str) -> FactClaim:
    return FactClaim(kind=ClaimKind.CONCERT, slot=ClaimSlot.HAPPENED, quote=quote, main=True)


def reads(fake: FakeAIProvider) -> list[str]:
    return [text for name, text in fake.calls if name == "extract_facts"]


async def quotes(h: Harness) -> list[tuple[str, str]]:
    claims = {c.id: c for c in await rows(h, Claim)}
    return sorted((claims[e.claim_id].kind, e.quote) for e in await rows(h, Evidence))


async def a_published_post_with_facts(h: Harness, fake: FakeAIProvider) -> None:
    fake.vectors = {"سکوت": SAME}
    fake.outputs["extract_facts"] = facts_for(
        release(Q_RELEASE), concert(Q_CONCERT), artists=("هیچ‌کس",)
    )
    await h.deliver(h.u.post(h.source(), 1, text=A1))
    await h.run()
    await h.collect()
    assert len(h.destination()) == 1
    assert await quotes(h) == [("release", Q_RELEASE)]
    assert len(reads(fake)) == 1


async def test_an_edited_post_is_read_again(hd: Harness, fake: FakeAIProvider) -> None:
    """The quote the edit took away is no longer evidence; the AI reads the edited text (once
    the burst of edits is over) and what it says now is."""
    h = hd
    await a_published_post_with_facts(h, fake)
    await h.deliver(h.u.post(h.source(), 1, text=EDITED, edit=True))
    await h.run()
    await h.collect()  # not yet: a burst of edits is read once
    assert len(reads(fake)) == 1 and await quotes(h) == [("release", Q_RELEASE)]
    h.clock.advance(121)
    await h.collect()
    assert reads(fake)[-1] == EDITED and len(reads(fake)) == 2
    assert await quotes(h) == [("concert", Q_CONCERT)]
    assert [c.kind for c in await rows(h, Claim)] == ["concert"]  # nothing stands on the old one
    (member,) = await rows(h, EventMember)
    assert member.facts_status == "done"
    logs = [log.context for log in await rows(h, SystemLog) if log.event == "facts_edited"]
    assert (logs[-1]["dropped"], logs[-1]["kept"]) == (1, 0)
    # a job again for the same edit does nothing more
    await h.collect()
    assert len(reads(fake)) == 2


async def test_a_quote_the_edit_kept_stays_evidence(hd: Harness, fake: FakeAIProvider) -> None:
    h = hd
    await a_published_post_with_facts(h, fake)
    await h.deliver(h.u.post(h.source(), 1, text=A1 + " — " + Q_CONCERT, edit=True))
    await h.run()
    h.clock.advance(121)
    await h.collect()
    assert await quotes(h) == [("concert", Q_CONCERT), ("release", Q_RELEASE)]
    logs = [log.context for log in await rows(h, SystemLog) if log.event == "facts_edited"]
    assert (logs[-1]["dropped"], logs[-1]["kept"]) == (0, 1)


async def test_only_the_last_of_quick_edits_is_read(hd: Harness, fake: FakeAIProvider) -> None:
    h = hd
    await a_published_post_with_facts(h, fake)
    await h.deliver(h.u.post(h.source(), 1, text=A1 + " (۱)", edit=True))
    await h.run()
    h.u.date += 30
    await h.deliver(h.u.post(h.source(), 1, text=EDITED, edit=True))
    await h.run()
    h.clock.advance(121)
    await h.collect()
    assert reads(fake)[1:] == [EDITED]  # the first edit's job found a newer one
    assert await quotes(h) == [("concert", Q_CONCERT)]


async def test_without_ai_what_the_edit_took_away_still_goes(
    hd: Harness, fake: FakeAIProvider
) -> None:
    """The AI is off: nothing is read again, but the source no longer says it — its quote is not
    evidence any more (golden rule 11: what is not sure is not confirmed)."""
    h = hd
    await a_published_post_with_facts(h, fake)
    await h.deliver(h.u.post(h.source(), 1, text=EDITED, edit=True))
    await h.run()
    assert "✅" in (await h.command(OWNER, "/settings ai off"))[0]
    h.clock.advance(121)
    await h.collect()
    assert len(reads(fake)) == 1 and await quotes(h) == []
    (member,) = await rows(h, EventMember)
    assert member.facts_status == "skipped"


async def test_edits_are_read_again_only_so_often(
    db: Database, cfg: AppConfig, fake: FakeAIProvider
) -> None:
    h = await start(db, intelligence(cfg, facts_max_edits=1), fake)
    try:
        await a_published_post_with_facts(h, fake)
        await h.deliver(h.u.post(h.source(), 1, text=A1 + " (۱)", edit=True))
        await h.run()
        h.clock.advance(121)
        await h.collect()
        h.u.date += 300
        await h.deliver(h.u.post(h.source(), 1, text=EDITED, edit=True))
        await h.run()
        h.clock.advance(121)
        await h.collect()
        assert len(reads(fake)) == 2  # the first read and the first edit
        assert "facts_edit_not_read" in [log.event for log in await rows(h, SystemLog)]
    finally:
        await h.rt.close()


async def test_a_diss_keeps_its_claim_when_an_edit_takes_its_quote(
    hd: Harness, fake: FakeAIProvider
) -> None:
    """PostgreSQL: a diss stands on its claim (a foreign key) — the claim stays without
    evidence, and the next refresh decides about the diss."""
    h = hd
    await star(h)
    await star(h, "یاس", 60)
    d1 = "هیچ‌کس در ترک تازه‌اش یاس را دیس کرد"
    fake.vectors = {"یاس": SAME}
    fake.outputs["extract_facts"] = diss_facts(d1)
    await h.deliver(h.u.post(h.source(), 1, text=d1))
    await h.run()
    await h.collect()
    (diss,) = await rows(h, Diss)
    assert diss.claim_id is not None
    await h.deliver(h.u.post(h.source(), 1, text="هیچ‌کس و یاس امشب با هم حرف زدند", edit=True))
    await h.run()
    h.clock.advance(121)
    await h.collect()
    assert await rows(h, Evidence) == []
    claims = {c.id for c in await rows(h, Claim)}
    (diss,) = await rows(h, Diss)
    assert diss.claim_id is None or diss.claim_id in claims


# ------------------------------------------------- D-57: a work still to come is not «released»
async def test_a_coming_album_the_ai_calls_released_is_not(
    hd: Harness, fake: FakeAIProvider
) -> None:
    h = hd
    said = "آلبوم «سکوت» از هیچ‌کس به‌زودی منتشر می‌شود"
    fake.vectors = {"سکوت": SAME}
    fake.outputs["extract_facts"] = FactsOutput(
        artists=[FactArtist(name="هیچ‌کس", role=EntityRole.MAIN)],
        works=[
            FactWork(
                title="سکوت", kind=WorkKind.ALBUM, artist="هیچ‌کس", status="released", quote=said
            )
        ],
        claims=[release(said)],
    )
    await h.deliver(h.u.post(h.source(), 1, text=said + " و همه منتظرند"))
    await h.run()
    await h.collect()
    (album,) = await rows(h, Album)
    assert album.status != "released" and not (album.facts or {}).get("evidence")
    assert await rows(h, Claim) == []  # «منتشر شد» is not what the source said
    (found,) = [log.context for log in await rows(h, SystemLog) if log.event == "facts"]
    assert any("coming" in d for d in found["found"]["dropped"]), found


# ------------------------------------------------- D-58: an admin's own value for a work's field
R1 = "آلبوم «سکوت» از هیچ‌کس با همکاری یاس ۲۰ آذر ۱۴۰۵ در اسپاتیفای منتشر شد"
R2 = "هیچ‌کس «سکوت» را با همکاری یاس ۲۰ آذر ۱۴۰۵ منتشر کرد"


async def an_album(h: Harness, fake: FakeAIProvider) -> Album:
    """The album «سکوت» from one source: every field only «گزارش» so far."""
    await rewrite_both(h)
    await star(h)
    fake.vectors = {"سکوت": SAME}
    fake.outputs["extract_facts"] = album_facts(
        {"اسپاتیفای": R1, "را با همکاری": R2},
        status="released",
        featured=["یاس"],
        release_date="۲۰ آذر ۱۴۰۵",
        platforms=["اسپاتیفای"],
    )
    await h.deliver(h.u.post(h.source(), 1, text=R1))
    await h.run()
    await h.collect()
    (album,) = await rows(h, Album)
    return album


async def say(h: Harness, args: str) -> str:
    return (await h.command(OWNER, f"/release {args}"))[0]


async def test_an_admins_date_stays_whatever_the_sources_say_later(
    hd: Harness, fake: FakeAIProvider
) -> None:
    h = hd
    album = await an_album(h, fake)
    ref = f"a{album.id}"
    assert album.release_date is None and album.status == "unconfirmed"
    reply = await say(h, f"{ref} date ۱۴۰۵/۰۹/۲۵")
    assert "✅" in reply and "2026-12-16" in reply and f"/release {ref} date -" in reply
    (album,) = await rows(h, Album)
    assert str(album.release_date) == "2026-12-16"
    assert album.facts["admin"]["release_date"]["by"] == OWNER

    # a second source confirms 20 Azar: the sources' other fields move, the date stays the admin's
    await h.deliver(h.u.post(two(h), 2, text=R2))
    await h.run()
    await h.collect()
    (album,) = await rows(h, Album)
    assert album.status == "released" and album.featured == ["یاس"]
    assert str(album.release_date) == "2026-12-16"
    details = await say(h, ref)
    assert "اصلاح ادمین" in details and "تاریخ انتشار: 2026-12-16" in details
    assert "«2026-12-11» — 🔵 تأییدشده" in details  # what the sources said, still listed

    # back to the sources
    assert "منبع‌ها" in await say(h, f"{ref} date -")
    (album,) = await rows(h, Album)
    assert str(album.release_date) == "2026-12-11" and not album.facts["admin"]
    assert "اصلاح ادمین" not in await say(h, ref)
    logs = [log.context for log in await rows(h, SystemLog) if log.event == "release_edited"]
    assert [(c["field"], c.get("cleared", False)) for c in logs] == [
        ("release_date", False),
        ("release_date", True),
    ]


async def test_an_admins_status_link_and_names(hd: Harness, fake: FakeAIProvider) -> None:
    h = hd
    album = await an_album(h, fake)
    ref = f"a{album.id}"
    assert "✅" in await say(h, f"{ref} status announced")
    assert "همین حالا همین است" in await say(h, f"{ref} status اعلام‌شده")
    assert "✅" in await say(h, f"{ref} url https://example.com/sokoot")
    assert "✅" in await say(h, f"{ref} feat یاس، Hichkas, یاس")
    assert "✅" in await say(h, f"{ref} producer none")
    (album,) = await rows(h, Album)
    assert album.status == "announced" and album.official_url == "https://example.com/sokoot"
    assert album.featured == ["یاس", "Hichkas"] and album.producers == []
    details = await say(h, ref)
    assert "• وضعیت انتشار: «اعلام‌شده»" in details and "• پرودیوسر: ندارد" in details

    # the second source: «منتشرشده» from two origins, still the admin's «اعلام‌شده»
    await h.deliver(h.u.post(two(h), 2, text=R2))
    await h.run()
    await h.collect()
    (album,) = await rows(h, Album)
    assert album.status == "announced" and str(album.release_date) == "2026-12-11"
    assert "✅" in await say(h, f"{ref} url none")
    assert "✅" in await say(h, f"{ref} status -")
    (album,) = await rows(h, Album)
    assert album.official_url is None and album.status == "released"


async def test_release_edits_are_checked(hd: Harness, fake: FakeAIProvider) -> None:
    h = hd
    album = await an_album(h, fake)
    ref = f"a{album.id}"
    assert "مثل" in await say(h, f"{ref} date")
    assert "مثل" in await say(h, f"{ref} colour red")
    assert "مثل" in await say(h, "x12 date 2026-12-20")
    assert "تاریخ کامل" in await say(h, f"{ref} date آذر")
    assert "وضعیت یکی از" in await say(h, f"{ref} status maybe")
    assert "unconfirmed" in await say(h, f"{ref} status none")
    for bad in ("javascript:alert(1)", "ftp://example.com/a", "https://", "https://a b.com"):
        assert "http" in await say(h, f"{ref} url {bad}"), bad
    assert "http" in await say(h, f"{ref} url https://example.com/" + "a" * 2100)
    assert "نویسه" in await say(h, f"{ref} feat " + "ی" * 101)
    assert "نام بنویسید" in await say(h, f"{ref} feat " + "، ".join(f"n{i}" for i in range(13)))
    assert "چنین اثری نیست" in await say(h, "a999 date 2026-12-20")
    assert "اصلاح ادمین ندارد" in await say(h, f"{ref} url -")
    assert "پیدا نشد" in await say(h, f"{ref} artist کسی‌که‌نیست")
    assert await h.command(STRANGER, f"/release {ref} status released") == [ACCESS_DENIED]
    (album,) = await rows(h, Album)
    assert not (album.facts or {}).get("admin") and album.status == "unconfirmed"
    assert not [log for log in await rows(h, SystemLog) if log.event == "release_edited"]


async def test_an_admin_names_the_works_artist(hd: Harness, fake: FakeAIProvider) -> None:
    h = hd
    album = await an_album(h, fake)
    ref = f"a{album.id}"
    first = album.artist_id
    yas = await star(h, "یاس", 60)
    reply = await say(h, f"{ref} artist یاس")
    assert "✅" in reply and "«یاس»" in reply
    (album,) = await rows(h, Album)
    assert album.artist_id == yas.id and album.facts["admin"]["artist_id"]["was"] == first
    assert "سکوت" in (await h.command(OWNER, f"/artist {yas.id}"))[0]
    assert "✅" in await say(h, f"{ref} artist -")
    (album,) = await rows(h, Album)
    assert album.artist_id == first


# ------------------------------------------------- D-59: the weekly report after a send error
FRIDAY_20 = datetime(2026, 12, 25, 16, 31, tzinfo=UTC)  # Friday (weekday 5), 20:01 in Tehran


def blocked() -> TelegramNotSent:
    return TelegramNotSent(
        "403 blocked", code=403, description="Forbidden: bot was blocked by the user"
    )


def reports(h: Harness, admin: int) -> list[str]:
    return [m.get("text", "") for m in h.tg.sent(admin) if "🗓 گزارش هفتگی" in m.get("text", "")]


async def weekly_rows(h: Harness) -> list[PublishedPost]:
    return [r for r in await rows(h, PublishedPost) if r.kind == "report"]


async def test_a_refused_weekly_report_goes_again_and_never_twice(ready: Harness) -> None:
    h = ready
    await published(h, 50, NEWS[0])
    h.clock.current = FRIDAY_20
    h.tg.fail_chat(ADMIN2, blocked())
    await h.rt.scheduler.tick()
    assert len(reports(h, OWNER)) == 1 and reports(h, ADMIN2) == []
    await h.rt.scheduler.tick()  # too soon: weekly.retry_minutes (30)
    assert reports(h, ADMIN2) == []
    async with h.rt.db.tx() as repos:
        assert await repos.settings.get("weekly.last") is None  # not done: one part waits

    h.clock.advance(31 * 60)
    await h.rt.scheduler.tick()
    assert len(reports(h, ADMIN2)) == 1 and len(reports(h, OWNER)) == 1  # the owner: once
    for _ in range(3):
        h.clock.advance(3600)
        await h.rt.scheduler.tick()
    assert len(reports(h, ADMIN2)) == 1 and len(reports(h, OWNER)) == 1
    async with h.rt.db.tx() as repos:
        assert await repos.settings.get("weekly.last") == "2026-W52"
    (log,) = [x for x in await rows(h, SystemLog) if x.event == "weekly_report_sent"]
    assert log.level == "info" and log.context["counts"] == {"sent": 2}
    sends = await weekly_rows(h)
    assert {r.idempotency_key for r in sends} == {
        f"weekly:2026-W52:{OWNER}:0",
        f"weekly:2026-W52:{ADMIN2}:0",
    }
    report = (await h.command(OWNER, "/analytics"))[0]
    assert str(ADMIN2) not in report and str(OWNER) not in report  # never «a channel»


async def test_a_weekly_report_of_unknown_outcome_is_never_sent_again(ready: Harness) -> None:
    h = ready
    await published(h, 50, NEWS[0])
    h.clock.current = FRIDAY_20
    h.tg.fail_chat(ADMIN2, TelegramUncertain("sendMessage: ReadTimeout"))
    await h.rt.scheduler.tick()
    h.clock.advance(2 * 3600)
    await h.rt.scheduler.tick()
    assert reports(h, ADMIN2) == [] and len(reports(h, OWNER)) == 1
    (log,) = [x for x in await rows(h, SystemLog) if x.event == "weekly_report_sent"]
    assert log.level == "warning" and log.context["counts"] == {"sent": 1, "uncertain": 1}


async def test_a_weekly_report_is_given_up_after_its_attempts(ready: Harness) -> None:
    h = ready
    await published(h, 50, NEWS[0])
    h.clock.current = FRIDAY_20
    h.tg.fail_chat(ADMIN2, blocked(), times=20)
    for _ in range(7):
        await h.rt.scheduler.tick()
        h.clock.advance(31 * 60)
    attempts = [r.attempts for r in await weekly_rows(h) if r.destination_chat_id == ADMIN2]
    assert attempts == [h.rt.cfg.pipeline.publish.max_attempts]
    (log,) = [x for x in await rows(h, SystemLog) if x.event == "weekly_report_sent"]
    assert log.context["counts"] == {"sent": 1, "failed": 1}
    assert len(reports(h, OWNER)) == 1


async def test_without_a_bot_token_nothing_is_claimed(db: Database, cfg: AppConfig) -> None:
    """``run-once --no-telegram`` at the report's or the brief's time claims nothing, so the
    server still sends them (a claim without a send would turn «uncertain»: never sent)."""
    h = make_harness(db, cfg)
    await h.rt.start()
    bare = make_harness(db, cfg, with_api=False)
    await bare.rt.start()
    try:
        await h.setup_channels()
        for n, text in enumerate(NEWS):
            await published(h, 30 + n, text)
        for moment in (TEHRAN_21 + timedelta(minutes=1), FRIDAY_20):
            bare.clock.current = moment
            await bare.rt.scheduler.tick()
        assert [r.kind for r in await rows(h, PublishedPost) if r.kind in ("daily", "report")] == []
        async with h.rt.db.tx() as repos:
            assert await repos.settings.get("weekly.parts") is None

        h.clock.current = TEHRAN_21 + timedelta(minutes=1)
        await h.rt.scheduler.tick()
        assert len(briefs(h)) == 1
        h.clock.current = FRIDAY_20
        await h.rt.scheduler.tick()
        assert len(reports(h, OWNER)) == 1 and len(reports(h, ADMIN2)) == 1
    finally:
        await bare.rt.close()
        await h.rt.close()


# ------------------------------------------------- D-60: a routed channel's own daily brief
RU_LINES = {NEWS[0]: "Новый альбом", NEWS[1]: "Концерт в Тегеране", NEWS[2]: "Новый клип"}


@pytest.fixture
async def hroute(db: Database, cfg: AppConfig, fake: FakeAIProvider) -> AsyncIterator[Harness]:
    """``ready`` with AI, plus @rap_release (Persian) and @rus_route (Russian) in Telegram."""
    h = make_harness(db, cfg, ai=fake)
    await h.rt.start()
    await h.setup_channels()
    h.tg.add_channel(ROUTE_FA, "rap_release", "Rap Releases")
    h.tg.add_channel(ROUTE_RU, "rus_route", "Русский рэп")
    yield h
    await h.rt.close()


def routed_briefs(h: Harness, chat_id: int) -> list[dict[str, Any]]:
    """The briefs (a copy starts with «🎤» too, then its headline)."""
    return [m for m in h.tg.sent(chat_id) if m.get("text", "").startswith("🎤 Wanger")]


async def three_copies(h: Harness) -> None:
    for n, text in enumerate(NEWS):
        await published(h, 30 + n, text)
    await tick(h)


async def test_a_routed_channel_gets_its_own_brief_of_its_copies(hroute: Harness) -> None:
    h = hroute
    assert said(await h.command(OWNER, "/route add @rap_release"), "✅")
    await three_copies(h)
    ids = [m["message_id"] for m in h.tg.sent(ROUTE_FA)]
    assert len(ids) == 3
    h.clock.current = TEHRAN_21 + timedelta(minutes=1)
    await h.rt.scheduler.tick()
    (brief,) = routed_briefs(h, ROUTE_FA)
    assert brief["text"].startswith("🎤 Wanger Persian Rap Daily\n۳۰ آذر ۱۴۰۵")
    for message_id, text in zip(ids, NEWS, strict=True):
        assert f'<a href="https://t.me/rap_release/{message_id}">' in brief["html"]
        assert text[:20] in brief["text"]
    assert "rap_dest" not in brief["html"] and "@rap_source" in brief["text"]
    assert len(briefs(h)) == 1  # the main channel's own, as before
    await h.rt.scheduler.tick()
    h.clock.advance(3600)
    await h.rt.scheduler.tick()
    assert len(routed_briefs(h, ROUTE_FA)) == 1  # once a day
    (row,) = [r for r in await rows(h, PublishedPost) if r.destination_chat_id == ROUTE_FA
              and r.kind == "daily"]  # fmt: skip
    assert row.idempotency_key == f"daily:{ROUTE_FA}:2026-12-21:0"


async def test_a_translated_routed_channel_gets_its_brief_in_its_language(
    hroute: Harness, fake: FakeAIProvider
) -> None:
    h = hroute
    assert said(await h.command(OWNER, "/route add @rus_route ru"), "✅")
    assert said(await h.command(OWNER, "/route @rus_route scenes fa"), "✅")

    def answer(text: str) -> RewriteOutput:
        headline = next(v for k, v in RU_LINES.items() if k[:15] in text)
        return RewriteOutput(headline=headline, text=headline + " — новости рэпа")

    fake.outputs["rewrite"] = answer
    await three_copies(h)
    assert len(h.tg.sent(ROUTE_RU)) == 3
    calls = len(fake.calls)
    h.clock.current = TEHRAN_21 + timedelta(minutes=1)
    await h.rt.scheduler.tick()
    briefs_ru = routed_briefs(h, ROUTE_RU)
    if not briefs_ru:  # Moscow is 30 minutes behind Tehran: 21:00 there comes later
        h.clock.advance(3600)
        await h.rt.scheduler.tick()
        briefs_ru = routed_briefs(h, ROUTE_RU)
    (brief,) = briefs_ru
    for headline in RU_LINES.values():
        assert headline in brief["text"]
    assert not any(text[:15] in brief["text"] for text in NEWS)  # never the Persian text
    assert brief["text"].startswith("🎤 Wanger Russian Rap Daily")
    assert len(fake.calls) == calls  # no AI for a brief: the copies' own headlines


async def test_daily_for_a_routed_channel_by_hand_and_off(
    db: Database, cfg: AppConfig, fake: FakeAIProvider
) -> None:
    h = make_harness(db, tuned(cfg, "daily", routed=False), ai=fake)
    await h.rt.start()
    try:
        await h.setup_channels()
        h.tg.add_channel(ROUTE_FA, "rap_release", "Rap Releases")
        assert said(await h.command(OWNER, "/route add @rap_release"), "✅")
        await three_copies(h)
        h.clock.current = TEHRAN_21 + timedelta(minutes=1)
        await h.rt.scheduler.tick()
        assert routed_briefs(h, ROUTE_FA) == [] and len(briefs(h)) == 1  # daily.routed: false

        preview = await h.command(OWNER, "/daily @rap_release")
        assert said(preview, "پیش‌نمایش", "@rap_release", "/daily send @rap_release"), preview
        assert said(await h.command(OWNER, "/daily @nobody"), "قاعدهٔ مسیر فعالی ندارد")
        assert said(await h.command(OWNER, "/daily send @rap_release"), "✅")
        assert len(routed_briefs(h, ROUTE_FA)) == 1
        assert said(await h.command(OWNER, "/daily send @rap_release"), "قبلاً")
        assert len(routed_briefs(h, ROUTE_FA)) == 1
    finally:
        await h.rt.close()


# ------------------------------------------------- D-61: the dashboard's login lock is stored
NEW_TOKEN = "another-dash-Token_for-tests-9876543210zyx"


def dash_client(h: Harness, address: str = "127.0.0.1") -> httpx.AsyncClient:
    """The dashboard as one client address sees it."""
    app = create_app(stats=h.rt.stats, dashboard=h.rt.dashboard)
    transport = httpx.ASGITransport(app=app, client=(address, 4711))
    return httpx.AsyncClient(transport=transport, base_url="https://bot")


def with_dashboard(db: Database, cfg: AppConfig, token: str = DASH_TOKEN) -> Harness:
    settings = make_settings(dashboard_token=token, webhook_secret="x" * 20)
    return make_harness(db, cfg, settings=settings)


async def login_failures(h: Harness) -> dict[str, Any]:
    async with h.rt.db.tx() as repos:
        return await repos.settings.many(LOGIN_FAILURES_PREFIX)


async def test_a_restart_does_not_lift_a_dashboard_lock(db: Database, cfg: AppConfig) -> None:
    h = with_dashboard(db, cfg)
    await h.rt.start()
    again = with_dashboard(db, cfg)  # the same bot after a restart: nothing in its memory
    await again.rt.start()
    tries = cfg.pipeline.dashboard.max_failures
    try:
        async with dash_client(h) as client:
            for _ in range(tries):
                assert (await login(client, "y" * 40)).status_code == 401
        ((key, moments),) = (await login_failures(h)).items()
        assert "127.0.0.1" not in key and re.fullmatch(r"dashboard\.fail\.[0-9a-f]{40}", key)
        assert len(moments) == tries and all(isinstance(m, int | float) for m in moments)

        async with dash_client(again) as client:
            locked = await login(client)  # even the right token waits after the restart
            assert locked.status_code == 429 and int(locked.headers["retry-after"]) > 0
            assert "set-cookie" not in locked.headers
        async with dash_client(again, "10.1.2.3") as client:
            assert (await login(client)).status_code == 303  # another address is not locked
        again.clock.current += timedelta(minutes=cfg.pipeline.dashboard.lockout_minutes + 1)
        async with dash_client(again) as client:
            assert (await login(client)).status_code == 303
        assert await login_failures(h) == {}  # a good login clears its address
    finally:
        await again.rt.close()
        await h.rt.close()


async def test_a_new_dashboard_token_starts_afresh_and_old_failures_go(
    db: Database, cfg: AppConfig
) -> None:
    h = with_dashboard(db, cfg)
    await h.rt.start()
    renewed = with_dashboard(db, cfg, NEW_TOKEN)
    await renewed.rt.start()
    try:
        async with dash_client(h) as client:
            for _ in range(cfg.pipeline.dashboard.max_failures):
                await login(client, "y" * 40)
        async with dash_client(renewed) as client:
            assert (await login(client, NEW_TOKEN)).status_code == 303  # a new key, a new name
        (old,) = await login_failures(h)
        renewed.clock.current += timedelta(minutes=cfg.pipeline.dashboard.lockout_minutes + 1)
        async with dash_client(renewed, "10.1.2.3") as client:
            assert (await login(client, "y" * 40)).status_code == 401
        now = await login_failures(h)
        assert old not in now and len(now) == 1  # out of the window: forgotten
    finally:
        await renewed.rt.close()
        await h.rt.close()


async def test_at_most_so_many_addresses_are_stored(db: Database, cfg: AppConfig) -> None:
    h = with_dashboard(db, cfg)
    await h.rt.start()
    try:
        assert h.rt.reports is not None
        data = DashboardData(h.rt.db, h.rt.cfg, h.clock, h.rt.stats, h.rt.reports)
        window = timedelta(minutes=15)
        for n in range(4):
            assert len(await data.add_login_failure(f"n{n}", 5, window, 3)) == 1
            h.clock.advance(1)
        assert sorted(await login_failures(h)) == [
            LOGIN_FAILURES_PREFIX + f"n{n}" for n in (1, 2, 3)
        ]
        for _ in range(7):
            moments = await data.add_login_failure("n3", 5, window, 3)
        assert len(moments) == 5 and moments == sorted(moments)  # only the latest ``keep``
        await data.clear_login_failures("n3")
        assert LOGIN_FAILURES_PREFIX + "n3" not in await login_failures(h)

        # a prefix is literal ("_" and "%" are no wildcards) and other rows are never touched
        async with h.rt.db.tx() as repos:
            for key in ("a_b.1", "a_b.2", "aXb.3", "a%b.4"):
                await repos.settings.set(key, 1, h.clock.now())
                h.clock.advance(1)
            assert await repos.settings.keep_newest("a_b.", 1) == 1
            assert await repos.settings.delete_older("a%b.", h.clock.now()) == 1
            assert set(await repos.settings.many("a")) == {"a_b.2", "aXb.3"}
            assert await repos.settings.get("weekly.last") is None
    finally:
        await h.rt.close()


# ------------------------------------------------- D-62: a terminology dictionary per language
async def test_each_language_has_its_own_terms(hroute: Harness) -> None:
    h = hroute
    added = await h.command(OWNER, "/addterm ru Diss Track = дисс-трек | ответный трек")
    assert said(added, "✅ اصطلاح ذخیره شد: Diss Track ← дисс-трек — فرهنگ روسی"), added
    assert said(await h.command(OWNER, "/addterm Diss Track = دیس ترک"), "✅")  # beside it
    russian = await h.rt.terms.glossary_for("a new Diss Track", "ru")
    persian = await h.rt.terms.glossary_for("a new Diss Track", "fa")
    assert russian == "- Diss Track → дисс-трек (ответный трек)"
    assert "دیس ترک" in persian and "дисс" not in persian
    # a Persian text finds it through the Persian form; only the Russian form goes in
    via = await h.rt.terms.glossary_for("یک دیس‌ترک تازه منتشر شد", "ru")
    assert via == "- Diss Track → дисс-трек (ответный трек)"

    listed = "\n".join(await h.command(OWNER, "/terms ru"))
    assert "📚 فرهنگ اصطلاحات روسی (ru)" in listed
    assert "✍️ Diss Track ← дисс-трек — ответный трек" in listed and "دیس ترک" not in listed
    assert "/addterm ru Term = معادل" in listed
    persian_list = "\n".join(await h.command(OWNER, "/terms"))
    assert "✍️ Diss Track ← دیس ترک" in persian_list and "дисс" not in persian_list
    assert "/terms ru" in persian_list

    removed = await h.command(OWNER, "/removeterm ru Diss Track")
    assert said(removed, "دیگر به کار نمی‌رود", "فرهنگ روسی")
    assert await h.rt.terms.glossary_for("a new Diss Track", "ru") == ""
    assert "دیس ترک" in await h.rt.terms.glossary_for("a new Diss Track", "fa")  # Persian stays
    assert said(await h.command(OWNER, "/removeterm ru Diss Track"), "در فرهنگ نیست", "/terms ru")
    assert said(await h.command(OWNER, "/removeterm ru"), "/removeterm ru Diss Track")
    assert said(await h.command(OWNER, "/terms xx"), "زبان‌های مجاز")
    assert said(await h.command(OWNER, "/addterm ru no equals sign"), "❌", "/addterm ru")
    # a Persian term that starts with a language code is written after «fa»
    ru_style = await h.command(OWNER, "/addterm fa ru style = سبک روسی")
    assert said(ru_style, "✅ اصطلاح ذخیره شد: ru style ← سبک روسی")
    # 500+ characters with the language: never cut (D-62); a note over 300 is refused
    long = "/addterm ru " + "T" * 100 + " = " + "ф" * 100 + " | " + "n" * 300
    assert said(await h.command(OWNER, long), "✅")
    assert said(await h.command(OWNER, long + "n"), "❌")


async def test_a_russian_copy_is_written_with_the_russian_terms(
    hn: Harness, fake: FakeAIProvider
) -> None:
    h = hn
    assert said(await h.command(OWNER, "/addterm ru Album = альбом"), "✅")
    await published(h, 40, ALBUM)
    await tick(h)
    assert len(h.tg.sent(ROUTE_RU)) == 1
    rewrites = [kw for name, kw in fake.kwargs if name == "rewrite"]
    russian = [kw["glossary"] for kw in rewrites if kw["language"] == "ru"]
    assert russian == ["- Album → альбом"]  # found through «آلبوم» in the Persian text
    assert all("альбом" not in kw["glossary"] for kw in rewrites if kw["language"] == "fa")


async def test_a_dictionary_in_the_config_file(
    db: Database, cfg: AppConfig, fake: FakeAIProvider
) -> None:
    feature = LanguageTerm(term="Feature", form="фит", note="یا «при участии»")
    terms = TerminologyConfig(terms=cfg.terminology.terms, languages={"ru": [feature]})
    h = make_harness(db, cfg.model_copy(update={"terminology": terms}), ai=fake)
    await h.rt.start()
    try:
        await h.setup_channels()
        found = await h.rt.terms.glossary_for("a new feature with Hichkas", "ru")
        assert found == "- Feature → фит (یا «при участии»)"
        assert "• Feature ← фит" in "\n".join(await h.command(OWNER, "/terms ru"))
        assert said(await h.command(OWNER, "/removeterm ru Feature"), "دیگر به کار نمی‌رود")
        assert await h.rt.terms.glossary_for("a new feature", "ru") == ""
        assert "فیت" in await h.rt.terms.glossary_for("a new feature", "fa")  # Persian untouched
    finally:
        await h.rt.close()


# ------------------------------------------------- D-63: registry mentions without the AI
@pytest.fixture
async def hx(db: Database, cfg: AppConfig) -> AsyncIterator[Harness]:
    """Two Persian source channels (@rap_source, @rap_two) and @rap_dest, WITHOUT the AI."""
    h = make_harness(db, cfg)
    h.u.date = int(h.clock.now().timestamp())
    await h.rt.start()
    await h.setup_channels()
    h.tg.add_channel(SOURCE2_ID, "rap_two", "Rap Two")
    assert said(await h.command(OWNER, "/addsourcechannel @rap_two"), "✅")
    yield h
    await h.rt.close()


async def linked(h: Harness, artist_id: int) -> list[int]:
    """The events the artist is linked to, as «mentioned»."""
    return sorted(
        e.event_id
        for e in await rows(h, EventEntity)
        if e.kind == "artist" and e.entity_id == artist_id and e.role == "mentioned"
    )


async def post(h: Harness, chat: Any, message_id: int, text: str) -> None:
    await h.deliver(h.u.post(chat, message_id, text=text))
    await h.run()
    await h.collect()


async def test_without_ai_the_registry_feeds_the_trends_and_the_timeline(hx: Harness) -> None:
    h = hx
    artist = await star(h, "Hichkas", 80)
    assert said(await h.command(OWNER, f"/artists alias {artist.id} هیچ‌کس"), "✅")
    await post(h, h.source(), 1, "آلبوم تازهٔ Hichkas امروز منتشر شد")
    await post(h, two(h), 2, "کنسرت Hichkas در تهران برگزار می‌شود")
    # «هیچ‌کس» is also "nobody", and a lower-case Latin word is not the name: no link
    await post(h, h.source(), 3, "هیچ‌کس نمی‌داند این ترک کی منتشر می‌شود")
    await post(h, two(h), 4, "ترک تازه با نام hichkas style منتشر شد")
    events = {e.id: e for e in await rows(h, Event)}
    assert len(events) == 4  # without the AI's vectors every item is its own event
    found = await linked(h, artist.id)
    assert len(found) == 2
    assert all(e.kind != "artist" or e.role == "mentioned" for e in await rows(h, EventEntity))

    h.tg.add_channel(SOURCE3_ID, "rap_three", "Rap Three")
    assert said(await h.command(OWNER, "/addsourcechannel @rap_three"), "✅")
    await post(h, h.tg.chats[SOURCE3_ID], 5, "Hichkas جایزهٔ بهترین آلبوم سال را برد")
    assert len(await linked(h, artist.id)) == 3
    reply = (await h.command(OWNER, "/trending fa 6"))[0]
    assert "۱. Hichkas" in reply and "۳ منبع مستقل" in reply, reply
    timeline = (await h.command(OWNER, f"/timeline {artist.id}"))[0]
    assert "خط زمانی Hichkas" in timeline and timeline.count("/event") == 3, timeline
    (row,) = [a for a in await rows(h, Artist) if a.id == artist.id]
    assert row.mentions == 3


async def test_a_title_case_headline_names_the_artist_and_the_timeline_shows_each_event_once(
    hx: Harness,
) -> None:
    h = hx
    artist = await star(h, "Hichkas", 80)
    await post(h, h.source(), 1, "Hichkas Releases New Album Tonight — آلبوم تازه")
    (event_id,) = await linked(h, artist.id)
    async with h.rt.db.tx() as repos:  # the AI's later reading names him «main» in it too
        await repos.events.add_entity(event_id, "artist", artist.id, "main", h.clock.now())
    timeline = (await h.command(OWNER, f"/timeline {artist.id}"))[0]
    assert timeline.count(f"/event {event_id}") == 1, timeline
    assert "— اصلی" in timeline and "نام برده شده" not in timeline, timeline


async def test_an_admin_chooses_which_spellings_match_without_ai(hx: Harness) -> None:
    h = hx
    artist = await star(h, "Hichkas", 80)
    assert said(await h.command(OWNER, f"/artists alias {artist.id} هیچ‌کس"), "✅")
    shown = await h.command(OWNER, f"/artists match {artist.id}")
    assert said(shown, "«Hichkas»", "«هیچ‌کس»", f"/artists match {artist.id} on"), shown
    assert said(await h.command(OWNER, f"/artists match {artist.id} on"), "همهٔ نوشتارها", "⚠️")
    await post(h, h.source(), 1, "هیچ‌کس امشب در تهران کنسرت دارد")
    assert len(await linked(h, artist.id)) == 1  # the admin vouched for the Persian spelling

    assert said(await h.command(OWNER, f"/artists match {artist.id} off"), "هیچ نوشتاری")
    await post(h, h.source(), 2, "آلبوم تازهٔ Hichkas منتشر شد")
    assert len(await linked(h, artist.id)) == 1  # off: not even the capitalised Latin one
    default = await h.command(OWNER, f"/artists match {artist.id} default")
    assert said(default, "فقط وقتی با حرف بزرگ", "«Hichkas»")
    await post(h, two(h), 3, "کنسرت Hichkas در شیراز")
    assert len(await linked(h, artist.id)) == 2
    async with h.rt.db.tx() as repos:
        assert await repos.settings.get("artists.match") == {}
    assert said(await h.command(OWNER, f"/artists match {artist.id} maybe"), "مثل")
    assert said(await h.command(OWNER, "/artists match 999999"), "هنرمندی با شناسهٔ")
    assert said(await h.command(OWNER, "/artists help"), "/artists match")  # in the usage too


async def test_with_the_ai_the_registry_adds_nothing_and_a_candidate_never_matches(
    hd: Harness, fake: FakeAIProvider
) -> None:
    h = hd
    artist = await star(h, "Hichkas", 80)
    await post(h, h.source(), 1, "آلبوم تازهٔ Hichkas امروز منتشر شد")
    assert await linked(h, artist.id) == []  # the AI read it (and named no one): it decides
    fake.outputs["extract_facts"] = FactsOutput(
        artists=[FactArtist(name="Sorena", role=EntityRole.MAIN)]
    )
    await post(h, two(h), 2, "کنسرت Sorena در تهران")
    (candidate,) = [a for a in await rows(h, Artist) if a.stage_name == "Sorena"]
    assert not candidate.verified

    assert "✅" in (await h.command(OWNER, "/settings ai off"))[0]
    await post(h, h.source(), 3, "Hichkas و Sorena کنسرت مشترک دارند")
    assert len(await linked(h, artist.id)) == 1  # the AI off: the facts job skipped
    mentions = [e for e in await rows(h, EventEntity) if e.entity_id == candidate.id]
    assert all(e.role != "mentioned" for e in mentions)  # an AI candidate is never matched
    skipped = [log for log in await rows(h, SystemLog) if log.event == "facts_skipped"]
    assert skipped and skipped[-1].context.get("registry") == [artist.id]
