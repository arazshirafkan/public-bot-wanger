"""Extra channels and languages end to end with a fake AI."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from wanger_trade.ai.provider import AIInvalidOutput, AIUnavailable
from wanger_trade.db.tables import PublishedPost
from wanger_trade.domain.chatref import ChatRef
from wanger_trade.domain.enums import PublishMode
from wanger_trade.runtime import edition_chats

from .conftest import (
    BANK_URL,
    MULTI_URL,
    OWNER_ID,
    WIRE_URL,
    FakeClock,
    FakeTelegram,
    FeedServer,
    Harness,
    first_feeds,
    make_config,
    not_sent,
    rss,
    uncertain,
)
from .fake_ai import FakeAI
from .test_phase2_pipeline import HACK, ai, by_title, callback, message, step

RETAIL = "US retail sales rise 0.6% in November"
RETAIL_FA = {
    "title": "خرده‌فروشی آمریکا ۰٫۶ درصد افزایش یافت",
    "summary": "خرده‌فروشی آمریکا در نوامبر ۰٫۶ درصد افزایش یافت.",
}
ENGLISH = {
    "title": "US retail sales up 0.6%",
    "summary": "Retail sales in the US rose 0.6% in November.",
}
GERMAN = {
    "title": "US-Einzelhandel steigt um 0,6 Prozent",
    "summary": "Der Einzelhandelsumsatz in den USA ist im November um 0,6 Prozent gestiegen.",
}
EN_CHAT, DE_CHAT, MACRO_CHAT = (ChatRef.parse(f"-100200{i}") for i in range(3))
MAIN = ChatRef.parse("-1003000")


def with_channels(config: Any, *enabled: str, **changes: Any) -> Any:
    channels = [
        c.model_copy(update={"enabled": c.id in enabled, "min_importance": 0, **changes})
        for c in config.channels.channels
    ]
    new = config.channels.model_copy(update={"channels": channels})
    return config.model_copy(update={"channels": new})


@pytest.fixture
async def h(engine: Any) -> AsyncIterator[Harness]:
    server = FeedServer()
    first_feeds(server)
    fake = FakeAI(translations={"English": ENGLISH, "German": GERMAN})
    fake.drafts[RETAIL] = RETAIL_FA
    async with server.client() as http:
        yield Harness(
            engine=engine,
            config=with_channels(make_config(), "en", "de", "fa-macro"),
            clock=FakeClock(),
            server=server,
            telegram=FakeTelegram(),
            http=http,
            ai=fake,
            owner_id=OWNER_ID,
            admin_ids=frozenset({OWNER_ID}),
            mode=PublishMode.MAIN,
            chat=MAIN,
            edition_chats={"en": EN_CHAT, "de": DE_CHAT, "fa-macro": MACRO_CHAT},
        )


def to(h: Harness, chat: ChatRef) -> list[dict[str, Any]]:
    return [p for p in h.telegram.sent() if p["chat_id"] == chat.api_value]


async def retail(h: Harness) -> None:
    await h.run()
    h.server.add(WIRE_URL, rss([{"title": RETAIL, "link": "https://wire.example/s/1"}]))
    h.clock.advance(minutes=15)


async def test_every_channel_gets_its_language_once(h: Harness) -> None:
    await retail(h)
    summary = await h.run()
    assert summary.editions["sent"] == {"en": 1, "de": 1, "fa-macro": 1}
    (main,), (macro,) = to(h, MAIN), to(h, MACRO_CHAT)
    assert macro["text"] == main["text"]
    (en,), (de,) = to(h, EN_CHAT), to(h, DE_CHAT)
    assert "<b>US retail sales up 0.6%</b>" in en["text"] and "Status: Initial report" in en["text"]
    assert en["text"].endswith("ℹ️ News only, not financial advice.")
    assert "0,6 Prozent" in de["text"] and de["text"].endswith("keine Finanzberatung.")
    assert ai(h).count("translate") == 1 and ai(h).count("check_translation") == 1
    # the AI saw the checked Persian text, not the feed's
    (sent,) = [p for op, p in ai(h).payloads if op == "translate"]
    assert {i["title"] for i in sent} == {RETAIL_FA["title"]} and len(sent) == 2
    await step(h)
    assert len(h.telegram.sent()) == 4 and ai(h).count("translate") == 1


async def test_a_refused_translation_closes_only_its_language(h: Harness) -> None:
    ai(h).translations["English"] = {**ENGLISH, "title": "US retail sales up 0.9%"}
    await retail(h)
    summary = await h.run()
    assert summary.editions["refused"] == 1 and summary.editions["sent"] == {"de": 1, "fa-macro": 1}
    assert to(h, EN_CHAT) == []
    ai(h).translations["English"] = ENGLISH
    h.telegram.updates = [message(1, "/channels")]
    await step(h)
    assert to(h, EN_CHAT) == []  # not asked again
    answer = next(p["text"] for p in h.telegram.sent() if p["chat_id"] == OWNER_ID)
    assert "🟢 Wanger Trade English" in answer and "عدد تازه" in answer


async def test_the_ai_check_can_refuse_too(h: Harness) -> None:
    ai(h).translation_problems["German"] = ["the month is missing"]
    await retail(h)
    summary = await h.run()
    assert summary.editions["sent"] == {"en": 1, "fa-macro": 1} and to(h, DE_CHAT) == []


async def test_an_outage_waits_and_a_bad_answer_does_not(h: Harness) -> None:
    ai(h).fail("translate", AIUnavailable("gemini 503"))
    await retail(h)
    summary = await h.run()
    assert summary.editions["sent"] == {"fa-macro": 1} and summary.editions["waiting"] == 2
    ai(h).fail("check_translation", AIUnavailable("gemini 503"))
    h.clock.advance(minutes=15)
    assert (await h.run()).editions["sent"] == {}  # translated, but not checked: nothing goes out
    await step(h)
    assert len(to(h, EN_CHAT)) == 1
    ai(h).fail("translate", AIInvalidOutput("no json"))
    h.server.add(
        WIRE_URL, rss([{"title": "OPEC keeps output steady", "link": "https://wire.example/s/2"}])
    )
    h.clock.advance(minutes=15)
    assert (await h.run()).editions["refused"] == 2


async def test_the_owners_edit_reaches_every_language(h: Harness) -> None:
    await h.run()
    h.server.add(WIRE_URL, rss([{"title": HACK, "link": "https://wire.example/s/3"}]))
    ai(h).drafts[HACK] = {"title": "هک صرافی نمونه", "summary": "۴۰ میلیون دلار سرقت شد."}
    await step(h)
    row = (await by_title(h))[HACK]
    assert row.status == "pending_review"
    h.telegram.updates = [callback(1, f"rv:e:{row.id}")]
    await step(h)
    sent = h.telegram.sent()
    prompt = next(i for i, p in enumerate(sent) if (p.get("reply_markup") or {}).get("force_reply"))
    edited = "متن ویرایش‌شدهٔ مالک\n۴۰ میلیون دلار بیت‌کوین سرقت شد."
    h.telegram.updates.append(message(2, edited, reply_to=1001 + prompt))
    await step(h)
    h.telegram.updates.append(message(3, f"/publish {row.id}"))
    await step(h)
    (seen,) = [p for op, p in ai(h).payloads if op == "translate"]
    assert {i["title"] for i in seen} == {"متن ویرایش‌شدهٔ مالک"}


async def test_filters_and_the_owners_switches(h: Harness) -> None:
    h.config = with_channels(make_config(), "fa-crypto", "fa-macro", min_confidence=99)
    h.edition_chats = {"fa-crypto": EN_CHAT, "fa-macro": MACRO_CHAT}
    await retail(h)
    await h.run()
    assert len(h.telegram.sent()) == 1  # crypto: another market; macro: not sure enough
    h.config = with_channels(make_config(), "fa-crypto", "fa-macro")
    h.telegram.updates = [message(1, "/pause")]
    await step(h)
    assert to(h, MACRO_CHAT) == []
    h.telegram.updates.append(message(2, "/resume"))
    await step(h)
    assert len(to(h, MACRO_CHAT)) == 1 and to(h, EN_CHAT) == []


async def test_old_posts_do_not_reach_a_new_channel(h: Harness) -> None:
    channels = h.config
    h.config = make_config()
    await retail(h)
    await h.run()
    h.config = channels
    h.clock.advance(hours=4)
    assert (await h.run()).editions["sent"] == {}


async def test_test_mode_uses_only_the_test_channel(h: Harness) -> None:
    h.mode, h.chat = PublishMode.TEST, ChatRef.parse("-1009000")
    await retail(h)
    await h.run()
    assert {p["chat_id"] for p in h.telegram.sent()} == {h.chat.api_value}
    texts = [p["text"] for p in to(h, h.chat)]
    assert len(texts) == 4 and sum(t.startswith("🧪 Wanger Trade ") for t in texts) == 3
    await step(h)
    assert len(h.telegram.sent()) == 4


async def test_dry_run_sends_nothing(h: Harness) -> None:
    h.mode = PublishMode.DRY_RUN
    await retail(h)
    await h.run()
    assert h.telegram.sent() == [] and any("US retail sales up" in o for o in h.output)


async def test_a_wrong_channel_never_stops_the_others(h: Harness) -> None:
    h.edition_chats = {"en": MAIN, "fa-macro": MACRO_CHAT}  # en: the main chat; de: no chat
    await retail(h)
    summary = await h.run()
    assert summary.editions["sent"] == {"fa-macro": 1} and len(to(h, MAIN)) == 1
    assert len(summary.editions["problems"]) == 2


async def test_uncertain_and_failed_posts(h: Harness) -> None:
    h.config = with_channels(make_config(), "fa-macro")
    await retail(h)
    h.telegram.failures["sendMessage"] = []
    real = h.telegram.call
    outcomes = [uncertain(), None]

    async def call(method: str, payload: Any = None, *, idempotent: bool = False) -> Any:
        if method == "sendMessage" and payload["chat_id"] == MACRO_CHAT.api_value and outcomes:
            error = outcomes.pop(0)
            if error is not None:
                h.telegram.fail("sendMessage", error)
        return await real(method, payload, idempotent=idempotent)

    h.telegram.call = call  # type: ignore[method-assign]
    await h.run()
    h.clock.advance(minutes=15)
    await h.run()
    assert len(to(h, MACRO_CHAT)) == 1  # unknown outcome: never again


async def test_a_definite_failure_is_tried_again(h: Harness) -> None:
    h.config = with_channels(make_config(), "fa-macro")
    await retail(h)
    real = h.telegram.call
    failed = []

    async def call(method: str, payload: Any = None, *, idempotent: bool = False) -> Any:
        if method == "sendMessage" and payload["chat_id"] == MACRO_CHAT.api_value and not failed:
            failed.append(1)
            h.telegram.fail("sendMessage", not_sent())
        return await real(method, payload, idempotent=idempotent)

    h.telegram.call = call  # type: ignore[method-assign]
    await h.run()
    await step(h)
    async with h.repos() as repos:
        rows: list[PublishedPost] = await repos.posts.all()
    (edition,) = [r for r in rows if r.article_id is None]
    assert (edition.status, edition.attempts) == ("sent", 2)


async def test_an_update_is_a_reply_in_its_own_channel(h: Harness) -> None:
    wire, bank = (
        "Fed cuts rates by 25 basis points",
        "Federal Reserve cuts rates by 25 basis points",
    )
    h.config = with_channels(make_config(), "fa-macro")
    await h.run()
    h.server.add(WIRE_URL, rss([{"title": wire, "link": "https://wire.example/s/7"}]))
    await step(h)
    h.server.add(BANK_URL, rss([{"title": bank, "link": "https://bank.example/s/7"}]))
    await step(h)
    first, second = to(h, MACRO_CHAT)
    async with h.repos() as repos:
        rows = [r for r in await repos.posts.all() if r.article_id is None]
    assert "reply_parameters" not in first
    assert second["reply_parameters"]["message_id"] == rows[0].message_ids[0]


async def test_disputed_stories_stay_persian(h: Harness) -> None:
    other = "US retail sales rise 0.9% in November"
    await h.run()
    h.server.add(WIRE_URL, rss([{"title": RETAIL, "link": "https://wire.example/s/1"}]))
    h.server.add(MULTI_URL, rss([{"title": other, "link": "https://multi.example/s/1"}]))
    await step(h)
    row = (await by_title(h))[RETAIL]
    h.telegram.updates = [callback(1, f"rv:a:{row.id}")]
    await step(h)
    assert "⚠️" in to(h, MACRO_CHAT)[0]["text"]
    assert to(h, EN_CHAT) == [] and ai(h).count("translate") == 0


def test_chats_come_from_the_environment() -> None:
    config = with_channels(make_config(), "en", "de")
    env = {
        "WANGER_TRADE_CHANNEL_EN": " @wanger_en ",
        "WANGER_TRADE_CHANNEL_DE": "not a chat!",
        "WANGER_TRADE_CHANNEL_RU": "@off",
    }
    assert {k: str(v) for k, v in edition_chats(config, env).items()} == {"en": "@wanger_en"}
