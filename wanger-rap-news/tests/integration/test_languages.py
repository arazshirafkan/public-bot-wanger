"""Phase 2, docs/DECISIONS.md D-26: one destination channel per language. A Russian source's posts
and articles go to the Russian channel, in Russian, with the Russian templates and labels; the
Persian source's still go to the Persian channel. An edit goes to the channel its post was
published in. FakeTelegram, FakeAIProvider and a fake web: no network, no real AI."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from email.utils import format_datetime
from typing import Any

import pytest

from tests.conftest import DEST_ID, OWNER, SOURCE_ID, Harness, make_harness
from tests.fakes import rss
from tests.integration.test_sources import add_source
from wanger_rapnews.ai.fake import FakeAIProvider
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Channel, DestinationSettings

RU_DEST = -1005555555555
RU_DEST2 = -1006666666666
RU_SOURCE = -1007777777777
RU_FEED = "https://rap.example.ru/rss"


@pytest.fixture
async def fake() -> FakeAIProvider:
    return FakeAIProvider()


@pytest.fixture
async def hl(db: Database, cfg: AppConfig, fake: FakeAIProvider) -> AsyncIterator[Harness]:
    """The Persian source and channel of ``ready``, plus a Russian channel and source in
    Telegram (not registered yet)."""
    h = make_harness(db, cfg, ai=fake)
    await h.rt.start()
    await h.setup_channels()
    h.tg.add_channel(RU_DEST, "rus_rap", "Русский рэп")
    h.tg.add_channel(RU_DEST2, "rus_two", "Second Channel")
    h.tg.add_channel(RU_SOURCE, "ru_source", "Rap Source RU")
    yield h
    await h.rt.close()


async def channel(h: Harness, chat_id: int) -> Channel:
    async with h.rt.db.tx() as repos:
        found = await repos.channels.by_chat_id(chat_id)
    assert found is not None
    return found


async def destination_row(h: Harness, chat_id: int) -> DestinationSettings:
    async with h.rt.db.tx() as repos:
        found = await repos.channels.by_chat_id(chat_id)
        assert found is not None
        row = await repos.channels.destination_settings(found.id)
    assert row is not None
    return row


async def russian_pair(h: Harness) -> None:
    replies = await h.command(OWNER, "/setdestination @rus_rap ru")
    assert any("✅" in r for r in replies), replies
    replies = await h.command(OWNER, "/addsourcechannel @ru_source ru")
    assert any("✅" in r for r in replies), replies


def html(messages: list[dict[str, Any]]) -> list[str]:
    return [str(m.get("html") or "") for m in messages]


# ------------------------------------------------------------------ channels of a language


async def test_a_russian_channel_gets_the_russian_sources_posts_in_russian(hl: Harness) -> None:
    h = hl
    # no language in the command: the channel's title is Russian, so it is the Russian channel
    reply = (await h.command(OWNER, "/setdestination @rus_rap"))[0]
    assert "✅ کانال مقصد: @rus_rap — زبان روسی (ru)" in reply
    assert "/test ru" in reply
    assert (await channel(h, DEST_ID)).active  # the Persian channel stays
    assert (await channel(h, RU_DEST)).active
    reply = (await h.command(OWNER, "/addsourcechannel @ru_source ru"))[0]
    assert "زبان و کانال مقصد: روسی (ru)" in reply and "⚠️ هنوز کانال" not in reply

    status = (await h.command(OWNER, "/status"))[0]
    assert "• فارسی (fa): @rap_dest" in status and "• روسی (ru): @rus_rap" in status

    await h.deliver(
        h.u.post(h.tg.chats[RU_SOURCE], 5, text="Новый альбом Скриптонита выйдет в пятницу."),
        h.u.post(h.source(), 6, text="آلبوم تازهٔ یک رپر ایرانی جمعه منتشر می‌شود."),
    )
    await h.run()
    (ru,) = html(h.tg.sent(RU_DEST))
    assert "Новый альбом Скриптонита выйдет в пятницу." in ru
    assert "📰 Источник: @ru_source" in ru and "📢 Новости русского рэпа" in ru
    assert "@rus_rap" in ru and "منبع" not in ru
    (fa,) = html(h.tg.sent(DEST_ID))
    assert "آلبوم تازهٔ یک رپر ایرانی" in fa and "📰 منبع: @rap_source" in fa
    assert "Источник" not in fa
    assert (await h.post(RU_SOURCE, 5)).scene == "ru"
    assert (await h.post(SOURCE_ID, 6)).scene == "fa"


async def test_a_source_without_a_channel_for_its_language_is_flagged(hl: Harness) -> None:
    h = hl
    reply = (await h.command(OWNER, "/addsourcechannel @ru_source ru"))[0]
    assert "⚠️ هنوز کانال مقصدی برای زبان روسی (ru) تعیین نشده" in reply
    assert "/setdestination @channel ru" in reply
    reply = (await h.command(OWNER, "/addsourcechannel @ru_source de"))[0]
    assert "زبان‌های مجاز: fa, ru" in reply


async def test_setdestination_replaces_only_the_channel_of_the_same_language(
    hl: Harness,
) -> None:
    h = hl
    await russian_pair(h)
    reply = (await h.command(OWNER, "/setdestination @rus_two ru"))[0]
    assert "@rus_two — زبان روسی (ru)" in reply and "به‌جای @rus_rap" in reply
    assert not (await channel(h, RU_DEST)).active
    assert (await channel(h, RU_DEST2)).active
    assert (await channel(h, DEST_ID)).active  # another language: untouched
    reply = (await h.command(OWNER, "/setdestination @rus_two de"))[0]
    assert "زبان‌های مجاز: fa, ru" in reply


async def test_an_edit_goes_to_the_channel_the_post_was_published_in(hl: Harness) -> None:
    """Message ids belong to one chat: after another channel took over the language, the edit
    still goes to the old channel (in Phase 1 it went to the new one with the old id)."""
    h = hl
    await russian_pair(h)
    await h.deliver(h.u.post(h.tg.chats[RU_SOURCE], 7, text="Концерт пройдёт в субботу."))
    await h.run()
    (original,) = h.tg.sent(RU_DEST)
    await h.command(OWNER, "/setdestination @rus_two ru")
    await h.deliver(
        h.u.post(h.tg.chats[RU_SOURCE], 7, text="Концерт пройдёт в воскресенье.", edit=True)
    )
    await h.run()
    edited = h.tg.messages[RU_DEST][original["message_id"]]
    assert edited.get("edited") and "воскресенье" in edited["text"]
    assert "📰 Источник" in edited["text"]  # still the Russian template
    assert h.tg.sent(RU_DEST2) == []
    assert "edit_applied" in await h.events(await h.post(RU_SOURCE, 7))


async def test_duplicates_are_found_within_one_language_only(hl: Harness) -> None:
    h = hl
    await russian_pair(h)
    text = "Kanye West announced a new album that comes out on Friday night."
    await h.deliver(
        h.u.post(h.source(), 30, text=text), h.u.post(h.tg.chats[RU_SOURCE], 31, text=text)
    )
    await h.run()
    assert len(h.tg.sent(DEST_ID)) == 1 and len(h.tg.sent(RU_DEST)) == 1  # one per channel
    await h.deliver(h.u.post(h.source(), 32, text=text))  # the same channel again
    await h.run()
    assert len(h.tg.sent(DEST_ID)) == 1
    assert (await h.post(SOURCE_ID, 32)).processing_status == "ignored_duplicate"


async def test_destination_settings_per_language(hl: Harness) -> None:
    h = hl
    await russian_pair(h)
    listing = (await h.command(OWNER, "/destination"))[0]
    assert "کانال‌های مقصد" in listing and "/destination ru" in listing
    ask = (await h.command(OWNER, "/destination auto_publish off"))[0]
    assert "زبان را هم بنویسید" in ask
    assert (await destination_row(h, DEST_ID)).auto_publish  # nothing changed

    reply = (await h.command(OWNER, "/destination ru auto_publish off"))[0]
    assert "@rus_rap" in reply
    assert not (await destination_row(h, RU_DEST)).auto_publish
    assert (await destination_row(h, DEST_ID)).auto_publish
    assert "@rap_dest" in (await h.command(OWNER, "/destination @rap_dest"))[0]

    refused = (await h.command(OWNER, "/destination ru language fa"))[0]
    assert "از قبل کانال مقصد دارد (@rap_dest)" in refused
    assert (await destination_row(h, RU_DEST)).default_language == "ru"

    # the buttons name their channel; a Phase 1 button (no channel) is refused
    russian = await channel(h, RU_DEST)
    message = h.tg.sent(OWNER)[-1]
    await h.click(OWNER, f"ds:{russian.id}:auto_publish", message)
    assert (await destination_row(h, RU_DEST)).auto_publish
    await h.click(OWNER, "ds:auto_publish", message)
    answers = [p for m, p in h.tg.calls if m == "answerCallbackQuery"]
    assert answers[-1].get("text") == "این دکمه دیگر معتبر نیست."

    reply = (await h.command(OWNER, "/removedestination @rus_rap"))[0]
    assert "دیگر کانال مقصد نیست" in reply
    assert not (await channel(h, RU_DEST)).active
    assert (
        "برای زبان روسی (ru) کانال مقصدی تعیین نشده"
        in (await h.command(OWNER, "/destination ru"))[0]
    )


async def test_test_message_goes_to_every_channel_in_its_own_language(hl: Harness) -> None:
    h = hl
    await russian_pair(h)
    replies = await h.command(OWNER, "/test")
    assert "@rap_dest: ✅" in replies[0] and "@rus_rap: ✅" in replies[0]
    (ru,) = html(h.tg.sent(RU_DEST))
    assert "Тестовое сообщение" in ru and "Канал-источник (тест)" in ru
    (fa,) = html(h.tg.sent(DEST_ID))
    assert "پیام آزمایشی" in fa
    await h.command(OWNER, "/test ru")
    assert len(h.tg.sent(RU_DEST)) == 2 and len(h.tg.sent(DEST_ID)) == 1
    assert "زبان‌های مجاز" in (await h.command(OWNER, "/test de"))[0]


# ------------------------------------------------------------------ public sources


def ru_item(h: Harness, n: int, title: str, description: str) -> dict[str, str]:
    return {
        "title": title,
        "link": f"https://rap.example.ru/news/{n}",
        "description": description,
        "guid": f"ru-{n}",
        "pubDate": format_datetime(h.clock.now() - timedelta(hours=1)),
    }


async def test_russian_articles_are_read_only_with_a_russian_channel(
    hl: Harness, fake: FakeAIProvider
) -> None:
    h = hl
    first = ru_item(h, 1, "Oxxxymiron выпустил новый альбом", "Альбом вышел в пятницу.")
    h.web.add(RU_FEED, rss(first), content_type="application/rss+xml")
    await add_source(h, RU_FEED, name="Rap Example RU", scene="ru", language="ru")

    await h.collect()
    assert not any(host == "rap.example.ru" for host, *_ in h.web.requests)  # no ru channel

    await h.command(OWNER, "/setdestination @rus_rap ru")
    await h.collect()  # the first fetch is a baseline (D-16)
    assert [a.status for a in await h.articles()] == ["ignored_old"]
    assert (await h.articles())[0].scene == "ru"

    second = ru_item(
        h, 2, "Скриптонит объявил тур по России", "Тур начнётся весной в Москве и Казани."
    )
    h.web.add(RU_FEED, rss(second, first), content_type="application/rss+xml")
    h.clock.advance(31 * 60)
    await h.collect()
    new = [a for a in await h.articles() if a.status != "ignored_old"]
    assert [a.status for a in new] == ["published"]
    (sent,) = html(h.tg.sent(RU_DEST))
    assert "🎤 <b>" in sent and "📌 Статус: Не подтверждено" in sent
    assert "📰 Источник: Rap Example RU" in sent
    assert '<a href="https://rap.example.ru/news/2">Полный текст на сайте источника</a>' in sent
    assert "📝 Из текста источника:" in sent  # a Russian excerpt in the Russian channel
    assert h.tg.sent(DEST_ID) == []  # nothing in the Persian channel
    summaries = [kw for name, kw in fake.kwargs if name == "summarize"]
    assert summaries and all(kw["language"] == "ru" for kw in summaries)
    assert all(kw["glossary"] == "" for kw in summaries)  # the Persian terms are not for ru
