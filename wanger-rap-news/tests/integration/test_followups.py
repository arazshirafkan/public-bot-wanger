"""Follow-ups of Phases 3 to 6 (PLAN.md's TODOs; docs/DECISIONS.md D-51 …). FakeTelegram and
FakeAIProvider: no network, no real AI."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from tests.conftest import OWNER, SOURCE2_ID, SOURCE_ID, Harness, make_harness
from tests.integration.test_intelligence import (
    A1,
    A2,
    OTHER,
    SAME,
    facts_for,
    release,
    rewrite_both,
    rows,
    two,
)
from tests.integration.test_rap import diss_facts, star, start
from wanger_rapnews.ai.fake import FakeAIProvider
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Claim, Diss, Event, EventEntity, EventMember, Evidence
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
