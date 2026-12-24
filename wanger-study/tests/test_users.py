"""Phase 5: the private chat for everyone, mandatory membership, personal reminders, broadcast."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa

from tests.conftest import FUND_URL, UNI_URL, Harness, make_config, not_sent, rss, source, uncertain
from wanger_study.config.models import LocalesFile
from wanger_study.core.telegram.client import TelegramRateLimited
from wanger_study.db.tables import (
    BroadcastDelivery,
    Notice,
    RequiredChannel,
    SavedCall,
    TelegramUpdate,
    User,
)
from wanger_study.domain.search import Query, QueryReader, match

OWNER, ADMIN, SARA, OMID = 111, 112, 501, 502
UK = "Applications open for the Rosalind Master's Scholarship in engineering 2027"
DE = "Applications open for the Curie Scholarship 2027"
REQUIRED = -1009876543210


# ------------------------------------------------------------------------------ rules


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("آلمان ارشد مهندسی", Query("DE", "master", "engineering")),
        ("آلمان کارشناسی ارشد مهندسی", Query("DE", "master", "engineering")),
        ("PhD in law, UK", Query("GB", "phd", "law")),
        ("master in the United Kingdom", Query("GB", "master")),
        ("ترکیه", Query("TR")),
        ("سلام خوبی؟", False),
    ],
)
def test_a_text_is_read_with_the_configured_words(text: str, expected: Any) -> None:
    found = QueryReader(make_config()).read(text)
    assert found == (expected or None)


def test_what_a_source_leaves_open_is_marked_not_hidden() -> None:
    query = Query("GB", "master", "law")
    assert match(query, ["GB"], ["master", "phd"], ["law"]) is True
    assert match(query, ["GB"], [], ["law"]) is False
    assert match(query, ["INT"], ["master"], ["law"]) is False
    assert match(query, ["DE"], ["master"], ["law"]) is None
    assert match(Query(), ["DE"], [], []) is True


def test_every_language_needs_the_same_texts() -> None:
    raw = make_config().locales.model_dump()
    assert LocalesFile.model_validate(raw)
    raw["languages"]["xx"] = {**raw["languages"]["fa"], "texts": {"welcome": "hi"}}
    with pytest.raises(ValueError, match="language xx"):
        LocalesFile.model_validate(raw)


# ------------------------------------------------------------------------------ the pipeline


def _item(title: str, desc: str, link: str) -> dict[str, Any]:
    return {"title": title, "desc": desc, "link": link}


@pytest.fixture
async def h(harness: Harness) -> Harness:
    """Two open calls on the channel: UK until 31 January, Germany until 28 February 2027."""
    harness.config = make_config(
        [
            source("fund", FUND_URL, name="Rosalind Trust", source_type="official_scholarship"),
            source("uni", UNI_URL, name="Uni Curie", country="DE"),
        ]
    )
    weekly = harness.config.pipeline.weekly_report.model_copy(update={"enabled": False})
    pipeline = harness.config.pipeline.model_copy(update={"weekly_report": weekly})
    harness.config = harness.config.model_copy(update={"pipeline": pipeline})
    harness.owner_id, harness.admin_ids = OWNER, frozenset({OWNER, ADMIN})
    for url in (FUND_URL, UNI_URL):
        harness.server.add(url, rss([_item("Baseline news of the day", "", url + "/0")]))
    await harness.run()
    uk = _item(UK, "Application deadline: 31 January 2027.", "https://fund.example/1")
    de = _item(DE, "Application deadline: 28 February 2027.", "https://uni.example/1")
    harness.server.add(FUND_URL, rss([uk]))
    harness.server.add(UNI_URL, rss([de]))
    await later(harness)
    assert len(harness.telegram.sent()) == 2
    return harness


async def later(h: Harness) -> None:
    h.clock.advance(minutes=30)
    assert (await h.run()).errors == []


async def write(h: Harness, text: str, user: int = SARA, reply_to: int | None = None) -> str:
    h.telegram.write(text, user, reply_to)
    await later(h)
    return last(h, user)


async def tap(h: Harness, data: str, user: int = SARA) -> str:
    h.telegram.tap(data, user)
    await later(h)
    return last(h, user)


def screens(h: Harness, user: int) -> list[dict[str, Any]]:
    return [
        p
        for m, p in h.telegram.calls
        if m in ("sendMessage", "editMessageText", "copyMessage") and p["chat_id"] == user
    ]


def last(h: Harness, user: int) -> str:
    return str(screens(h, user)[-1].get("text", ""))


def buttons(h: Harness, user: int = SARA) -> dict[str, str]:
    keyboard = screens(h, user)[-1]["reply_markup"]["inline_keyboard"]
    return {b["text"]: b.get("callback_data", b.get("url")) for row in keyboard for b in row}


async def rows(h: Harness, table: Any) -> list[Any]:
    async with h.repos() as repos:
        return list((await repos.session.scalars(sa.select(table))).all())


async def test_search_with_buttons(h: Harness) -> None:
    assert "Wanger Study Abroad" in await write(h, "/start")
    assert "کدام کشور" in await tap(h, buttons(h)["🔎 جست‌وجو"])
    assert "کدام مقطع" in await tap(h, buttons(h)["🇬🇧 بریتانیا"])
    assert "کدام رشته" in await tap(h, buttons(h)["کارشناسی ارشد"])
    text = await tap(h, buttons(h)["مهندسی"])
    assert "۱ فرصت باز" in text and "Rosalind" in text and "Curie" not in text
    assert "۳۱ ژانویه ۲۰۲۷" in text and "❔" not in text
    detail = await tap(h, buttons(h)["۱"])
    assert "وضعیت: رسمی" in detail and "پیش از اقدام" in detail
    assert buttons(h)["📣 پست در کانال"].startswith("https://t.me/c/1234567890/")


async def test_search_with_words(h: Harness) -> None:
    text = await write(h, "Germany law")
    assert "Curie" in text and "❔" in text  # the source names no field
    assert "بازی با این مشخصات" in await write(h, "ترکیه")
    assert "پیدا نشد" in await write(h, "سلام")


async def test_an_expired_call_is_not_found(h: Harness) -> None:
    h.clock.current = datetime(2027, 2, 2, 12, tzinfo=UTC)
    assert "Rosalind" not in await write(h, "UK")


async def save_uk(h: Harness, user: int = SARA) -> None:
    await write(h, "UK", user)
    await tap(h, buttons(h, user)["۱"], user)
    await tap(h, buttons(h, user)["⭐ ذخیره و یادآوری"], user)


async def test_saved_calls_are_reminded_on_the_chosen_days(h: Harness) -> None:
    await save_uk(h)
    assert "Rosalind" in await write(h, "/saved")
    await write(h, "/settings")
    await tap(h, "u:day:30")
    before = len(screens(h, SARA))
    for month, day in ((1, 1), (1, 24), (1, 24), (1, 30)):
        h.clock.current = datetime(2027, month, day, 12, tzinfo=UTC)
        await later(h)
    new = [p["text"].split("\n")[0] for p in screens(h, SARA)[before:]]
    assert new == [
        "⏰ <b>یادآوری فرصت ذخیره‌شده: ۷ روز مانده</b>",
        "⏰ <b>یادآوری فرصت ذخیره‌شده: ۱ روز مانده</b>",
    ]
    assert all(n.text is None for n in await rows(h, Notice) if n.kind == "personal")
    h.clock.current = datetime(2027, 2, 5, 12, tzinfo=UTC)
    await later(h)
    assert await rows(h, SavedCall) == []  # over


async def test_a_changed_deadline_is_told_once_to_who_saved_it(h: Harness) -> None:
    await save_uk(h)
    item = _item(UK, "Application deadline: 15 March 2027.", "https://fund.example/1")
    h.server.add(FUND_URL, rss([item]))
    before = len(screens(h, SARA))
    await later(h)
    await later(h)
    (message,) = screens(h, SARA)[before:]
    assert "عوض شد" in message["text"] and "۱۵ مارس ۲۰۲۷" in message["text"]


async def test_delete_removes_everything_about_the_user(h: Harness) -> None:
    await save_uk(h)
    await save_uk(h, OMID)
    h.clock.current = datetime(2027, 1, 24, 12, tzinfo=UTC)
    await later(h)
    assert "حذف شود" in await write(h, "/delete")
    assert "حذف شد" in await tap(h, buttons(h)["بله، همه را حذف کن"])
    assert [u.id for u in await rows(h, User)] == [OMID]
    assert [s.user_id for s in await rows(h, SavedCall)] == [OMID]
    assert str(SARA) not in {n.chat for n in await rows(h, Notice)}
    assert "Wanger Study Abroad" in await write(h, "/start")  # and they may come back


async def test_what_users_write_is_not_kept(h: Harness) -> None:
    h.telegram.write("UK, my name is Sara", SARA)
    h.telegram._update(message={"message_id": 1, "date": 0, "chat": {"id": -5, "type": "group"}})
    async with h.repos() as repos:  # stored, not answered yet: no name even now
        pipeline = h.pipeline()
        await pipeline.inbox.poll(repos, pipeline._context("t"))
        found = (await repos.session.scalars(sa.select(TelegramUpdate))).all()
        assert "first_name" not in str(found[0].payload) and found[1].payload is None
    await later(h)
    assert all(u.payload is None for u in await rows(h, TelegramUpdate))


async def test_membership_is_required_but_never_for_deletion(h: Harness) -> None:
    await write(h, "UK")
    h.telegram.chats["@wanger_news"] = {
        "id": REQUIRED,
        "type": "channel",
        "title": "Wanger",
        "username": "wanger_news",
    }
    assert "فقط برای مالک" in await write(h, "/addchannel @wanger_news", ADMIN)
    assert "اجباری شد" in await write(h, "/addchannel @wanger_news", OWNER)
    assert "اول در این کانال‌ها" in await write(h, "UK")
    assert buttons(h)["📣 Wanger"] == "https://t.me/wanger_news"
    assert "اول در این کانال‌ها" in await tap(h, "u:joined")
    assert "داده‌های شما" in await write(h, "/privacy")
    h.telegram.members.add((REQUIRED, SARA))
    assert "Wanger Study Abroad" not in await tap(h, "u:joined")
    assert "Rosalind" in await write(h, "UK")
    assert "Wanger" in await write(h, "/channels", OWNER)
    assert "حذف شد" in await write(h, "/removechannel ۱", OWNER)
    assert "Rosalind" in await write(h, "UK", OMID)


async def test_our_own_mistake_does_not_lock_users_out(h: Harness) -> None:
    async with h.repos() as repos:
        await repos.required.add(
            RequiredChannel(
                chat=str(REQUIRED), title="X", url="https://t.me/x", created_at=h.clock.now()
            )
        )
        await repos.commit()
    # the next getChatMember is the publish check's own; the one after it is the user's
    h.telegram.write("UK", SARA)
    h.telegram.fail("getChatMember", not_sent(400, "Bad Request: member list is inaccessible"))
    await later(h)
    assert "Rosalind" in last(h, SARA)


async def test_channels_the_bot_cannot_check_are_refused(h: Harness) -> None:
    assert "دیده نشد" in await write(h, "/addchannel @unknown_one", OWNER)
    h.telegram.chats[REQUIRED] = {"id": REQUIRED, "type": "channel", "title": "P"}
    assert "لینک دعوت" in await write(h, f"/addchannel {REQUIRED}", OWNER)
    assert "لینک باید" in await write(h, f"/addchannel {REQUIRED} https://evil.example", OWNER)
    assert "اجباری شد" in await write(h, f"/addchannel {REQUIRED} https://t.me/+abcDEF123", OWNER)
    async with h.repos() as repos:
        for i in range(9):
            row = RequiredChannel(chat=f"-10{i}", title="t", url="u", created_at=h.clock.now())
            await repos.required.add(row)
        await repos.commit()
    assert "حداکثر ۱۰" in await write(h, "/addchannel @another", OWNER)


def copies(h: Harness) -> list[int]:
    return [p["chat_id"] for m, p in h.telegram.calls if m == "copyMessage"]


async def test_a_broadcast_reaches_everyone_once(h: Harness) -> None:
    for user in (SARA, OMID, 503):
        await write(h, "/start", user)
    assert "Reply" in await write(h, "/broadcast", OWNER)
    assert "۳ کاربر" in await write(h, "/broadcast", OWNER, reply_to=77)
    go = buttons(h, OWNER)["📣 بفرست"]
    assert copies(h) == []
    h.telegram.tap(go, ADMIN)
    await later(h)
    assert copies(h) == []  # only the owner
    h.telegram.fail("copyMessage", not_sent(403, "Forbidden: bot was blocked by the user"))
    h.telegram.fail("copyMessage", uncertain())
    await tap(h, go, OWNER)
    assert copies(h) == [SARA, OMID, 503]
    assert "۱ رسید، ۲ نرسید" in last(h, OWNER)
    await tap(h, go, OWNER)
    await later(h)
    assert len(copies(h)) == 3
    assert {u.id for u in await rows(h, User) if u.blocked_at} == {SARA}


async def test_a_broadcast_goes_on_after_a_rate_limit_and_can_be_stopped(h: Harness) -> None:
    for user in (SARA, OMID):
        await write(h, "/start", user)
    await write(h, "/broadcast", OWNER, reply_to=77)
    keys = buttons(h, OWNER)
    h.telegram.fail("copyMessage", TelegramRateLimited(60, "Too Many Requests"))
    await tap(h, keys["📣 بفرست"], OWNER)
    assert [d.status for d in await rows(h, BroadcastDelivery)] == ["pending", "pending"]
    await tap(h, keys["❌ لغو"], OWNER)
    await later(h)
    assert len(copies(h)) == 1  # the refused try


async def test_who_blocked_the_bot_is_forgotten_after_a_while(h: Harness) -> None:
    await save_uk(h)
    h.clock.current = datetime(2027, 1, 24, 12, tzinfo=UTC)
    async with h.repos() as repos:
        await repos.users.block(SARA, h.clock.now())
        await repos.commit()
    before = len(screens(h, SARA))
    await later(h)
    assert len(screens(h, SARA)) == before
    h.clock.advance(days=31)
    await later(h)
    assert await rows(h, User) == []


async def test_a_flood_is_ignored(h: Harness) -> None:
    for _ in range(25):
        h.telegram.write("UK", SARA)
    await later(h)
    assert len(screens(h, SARA)) == 20


async def test_button_data_fits_telegrams_limit(h: Harness) -> None:
    config = h.config
    longest = max(len(t.id) for t in config.levels.levels) + max(
        len(t.id) for t in config.fields_of_study.fields
    )
    assert len("u:add:9999999999:GB:::99") + longest <= 64


async def test_the_server_answers_between_the_runs(h: Harness) -> None:
    h.telegram.write("UK", SARA)
    h.telegram.write("/status", OWNER)
    await h.pipeline().listen(0.05, asyncio.Lock())
    assert "Rosalind" in last(h, SARA) and "وضعیت" in last(h, OWNER)


async def test_admins_wait_for_a_run_and_users_do_not(h: Harness) -> None:
    busy = asyncio.Lock()
    h.telegram.write("UK", SARA)
    h.telegram.write("/pause", OWNER)
    async with busy:
        await h.pipeline().listen(0.05, busy)
        assert "Rosalind" in last(h, SARA) and screens(h, OWNER) == []
    await later(h)  # the run does it
    assert "متوقف" in last(h, OWNER)


async def test_a_run_leaves_telegram_to_the_servers_loop(h: Harness) -> None:
    pipeline = h.pipeline()
    assert await pipeline.deps.lock.acquire("inbox", "loop", timedelta(minutes=45))
    calls = len([m for m, _ in h.telegram.calls if m == "getUpdates"])
    await later(h)
    assert len([m for m, _ in h.telegram.calls if m == "getUpdates"]) == calls


async def test_users_can_be_switched_off(h: Harness) -> None:
    users = h.config.pipeline.users.model_copy(update={"enabled": False})
    pipeline = h.config.pipeline.model_copy(update={"users": users})
    h.config = h.config.model_copy(update={"pipeline": pipeline})
    h.telegram.write("UK", SARA)
    await later(h)
    assert screens(h, SARA) == [] and await rows(h, User) == []


# ------------------------------------------------------------------------------ languages


def test_every_language_names_every_country_level_and_field() -> None:
    config = make_config()
    for code, language in config.locales.languages.items():
        if code == config.locales.default:
            continue
        assert set(language.countries) == {c.id for c in config.countries.countries}, code
        assert set(language.levels) == {t.id for t in config.levels.levels}, code
        assert set(language.fields) == {t.id for t in config.fields_of_study.fields}, code


@pytest.mark.parametrize("code", ["en", "ar"])
async def test_another_language_shows_the_sources_own_words(h: Harness, code: str) -> None:
    texts = h.config.locales.languages[code].texts
    await write(h, "/start")
    assert texts["welcome"] in await tap(h, f"u:lang:{code}")
    listing = await write(h, "UK")
    assert UK.replace("'", "&#x27;") in listing or UK in listing
    detail = await tap(h, buttons(h)["1"])
    assert texts["closing"] in detail and texts["status_official"] in detail
    assert texts["not_stated"] in detail and "2027" in detail
    if code == "en":
        assert not any("\u0600" <= c <= "\u06ff" for c in detail)
        assert "31 January 2027" in detail


async def test_the_apps_language_is_the_first_choice(h: Harness) -> None:
    person = {"id": SARA, "is_bot": False, "language_code": "en-US"}
    chat = {"id": SARA, "type": "private"}
    h.telegram._update(
        message={"message_id": 1, "date": 0, "chat": chat, "from": person, "text": "/start"}
    )
    await later(h)
    assert "Search the scholarships" in last(h, SARA)
    assert [u.language for u in await rows(h, User)] == ["en"]


async def test_reminders_come_in_the_users_language(h: Harness) -> None:
    await write(h, "/start")
    await tap(h, "u:lang:en")
    await write(h, "UK")
    await tap(h, buttons(h)["1"])
    await tap(h, buttons(h)["⭐ Save and remind me"])
    h.clock.current = datetime(2027, 1, 24, 12, tzinfo=UTC)
    await later(h)
    assert "Reminder for a saved call: days left: 7" in last(h, SARA)
