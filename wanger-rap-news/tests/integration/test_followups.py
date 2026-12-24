"""Follow-ups of Phases 3 to 6 (PLAN.md's TODOs; docs/DECISIONS.md D-51 …). FakeTelegram and
FakeAIProvider: no network, no real AI."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from tests.conftest import OWNER, Harness, make_harness
from wanger_rapnews.ai.fake import FakeAIProvider
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.storage.db import Database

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
