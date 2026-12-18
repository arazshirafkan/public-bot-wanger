"""Phase 2 end to end with a fake AI (no network, no real AI): Persian summary → guard →
scores → route → review cards → admin decisions over getUpdates → publish."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
import sqlalchemy as sa

from wanger_sports.ai.provider import AIBudgetExhausted, AIInvalidOutput
from wanger_sports.config.models import GlossaryEntry, GlossaryFile
from wanger_sports.db.tables import AIRun, Article, NameGlossary, ProcessingJob, Summary
from wanger_sports.domain.enums import PublishMode, RunStatus

from .conftest import (
    MAIN_CHANNEL,
    MULTI_URL,
    OWNER_ID,
    FakeClock,
    FakeTelegram,
    FeedServer,
    Harness,
    first_feeds,
    later_multi_items,
    make_config,
    rss,
)
from .fake_ai import FakeAI

LAKERS = "Lakers win as LeBron scores 40 in NBA thriller"
DARTS = "Littler wins the world darts title again"
DRAW = "Arsenal and Chelsea draw 2-2 in the Premier League"
PERSEPOLIS = "پرسپولیس در لیگ برتر خلیج فارس استقلال را شکست داد"
STRANGER = 777


@pytest.fixture
async def ai_harness(engine: Any) -> AsyncIterator[Harness]:
    server = FeedServer()
    first_feeds(server)
    async with server.client() as http:
        yield Harness(
            engine=engine,
            config=make_config(),
            clock=FakeClock(),
            server=server,
            telegram=FakeTelegram(),
            http=http,
            ai=FakeAI(),
        )


def fake(h: Harness) -> FakeAI:
    assert isinstance(h.ai, FakeAI)
    return h.ai


async def news_run(h: Harness) -> None:
    first = await h.run()
    assert first.status is RunStatus.OK, first.as_dict()
    h.server.add(MULTI_URL, rss(later_multi_items()))
    h.clock.advance(minutes=15)
    second = await h.run()
    assert second.status is RunStatus.OK, second.as_dict()


async def by_title(h: Harness) -> dict[str, Article]:
    async with h.repos() as repos:
        rows = (await repos.session.scalars(sa.select(Article))).all()
    return {a.title_original: a for a in rows}


def channel_posts(h: Harness, chat: int | str) -> list[str]:
    return [p["text"] for p in h.telegram.sent() if p["chat_id"] == chat]


def cards(h: Harness) -> list[dict[str, Any]]:
    return [p for p in h.telegram.sent() if p["chat_id"] == OWNER_ID and "reply_markup" in p]


def callback(update_id: int, data: str, user: int = OWNER_ID) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb{update_id}",
            "from": {"id": user, "first_name": "Admin"},
            "data": data,
        },
    }


def message(
    update_id: int, text: str, user: int = OWNER_ID, reply_to: int | None = None
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "message_id": 5000 + update_id,
        "date": 1,
        "chat": {"id": user, "type": "private"},
        "from": {"id": user, "first_name": "Admin"},
        "text": text,
    }
    if reply_to is not None:
        msg["reply_to_message"] = {
            "message_id": reply_to,
            "date": 1,
            "chat": {"id": user, "type": "private"},
        }
    return {"update_id": update_id, "message": msg}


# ------------------------------------------------------------------ auto publish


async def test_persian_posts_are_published_automatically(ai_harness: Harness) -> None:
    h = ai_harness
    await news_run(h)
    found = await by_title(h)
    for title in (LAKERS, DARTS, DRAW, PERSEPOLIS):
        assert found[title].status == "published", (title, found[title].status_reason)
        assert found[title].summary_id is not None
        assert found[title].importance_score is not None
        assert found[title].confidence_score == 69  # one source: never "confirmed"
    posts = channel_posts(h, h.chat.api_value if h.chat else "")
    assert len(posts) == 4
    for post in posts:
        assert "عنوان فارسی آزمایشی" in post  # the Persian summary, not the original title
        assert "📌 وضعیت: گزارش اولیه" in post  # one source is capped at 69
        assert "منبع:" in post and "<a href=" in post
        assert "utm_" not in post
        assert post.count("#") <= 3
    assert any(p.startswith("⚽") for p in posts)  # match_result template
    # one summarize + one verify call for the 4 items, both recorded
    assert fake(h).count("summarize") == 1 and fake(h).count("verify") == 1
    async with h.repos() as repos:
        runs = (await repos.session.scalars(sa.select(AIRun))).all()
    assert {r.operation for r in runs} == {"summarize", "verify"}
    assert all(r.status == "ok" and r.input_tokens == 100 for r in runs)
    assert cards(h) == []


async def test_the_ai_sees_the_text_as_data_with_glossary_names(ai_harness: Harness) -> None:
    h = ai_harness
    h.config = h.config.model_copy(
        update={
            "glossary": GlossaryFile(
                names=[GlossaryEntry(original="LeBron", fa="لبرون", kind="player", verified=True)]
            )
        }
    )
    await news_run(h)
    _, items = next(p for p in fake(h).payloads if p[0] == "summarize")
    lakers = next(i for i in items if LAKERS in i["text"])
    assert lakers["glossary"] == [{"original": "LeBron", "fa": "لبرون", "verified": True}]


# ------------------------------------------------------------------ human review (C9)


async def test_sensitive_news_waits_for_a_human_then_is_approved(ai_harness: Harness) -> None:
    h = ai_harness
    fake(h).drafts[LAKERS] = {"event_type": "injury"}
    await news_run(h)
    found = await by_title(h)
    lakers = found[LAKERS]
    assert lakers.status == "pending_review"
    assert lakers.review_reason == "sensitive:event:injury"
    sent_cards = cards(h)
    assert len(sent_cards) == 1
    card = sent_cards[0]
    assert f"#{lakers.id}".translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")) in card["text"]
    assert "خبر پزشکی/مصدومیت" in card["text"]
    assert "زمان بازگشت هنوز مشخص نیست." in card["text"]  # the injury template, in the preview
    buttons = [b["callback_data"] for row in card["reply_markup"]["inline_keyboard"] for b in row]
    assert buttons == [f"rv:{c}:{lakers.id}" for c in "aper"]
    assert all(LAKERS not in p for p in channel_posts(h, h.chat.api_value if h.chat else ""))

    # a stranger's tap is refused; the owner's approval publishes it in the next run
    h.telegram.updates = [
        callback(1, f"rv:a:{lakers.id}", user=STRANGER),
        callback(2, f"rv:a:{lakers.id}"),
    ]
    h.clock.advance(minutes=15)
    await h.run()
    found = await by_title(h)
    assert found[LAKERS].status == "published"
    assert found[LAKERS].approved_by == OWNER_ID
    assert found[LAKERS].confidence_score == 69  # "human" guard state, still one source
    closed = [p for m, p in h.telegram.calls if m == "editMessageReplyMarkup"]
    assert closed and "تأیید شد" in str(closed[0]["reply_markup"])
    answers = [p["text"] for m, p in h.telegram.calls if m == "answerCallbackQuery"]
    assert answers[0] == "اجازهٔ این کار را ندارید."
    # never twice: another run publishes nothing more
    before = len(h.telegram.sent())
    h.clock.advance(minutes=15)
    await h.run()
    assert len([p for p in h.telegram.sent()[before:] if p["chat_id"] != OWNER_ID]) == 0


async def test_reject_by_command_and_strangers_get_no_answer(ai_harness: Harness) -> None:
    h = ai_harness
    fake(h).drafts[LAKERS] = {"event_type": "suspension"}
    await news_run(h)
    lakers = (await by_title(h))[LAKERS]
    assert lakers.status == "pending_review"
    h.telegram.updates = [
        message(1, f"/reject {lakers.id}", user=STRANGER),
        message(2, f"/reject {lakers.id}"),
        message(3, "/pending"),
    ]
    h.clock.advance(minutes=15)
    await h.run()
    assert (await by_title(h))[LAKERS].status == "rejected"
    assert all(p["chat_id"] != STRANGER for p in h.telegram.sent())
    replies = [p["text"] for p in h.telegram.sent() if p["chat_id"] == OWNER_ID]
    assert any("رد شد" in r for r in replies)


async def test_edit_flow_replaces_the_text_and_still_needs_approval(ai_harness: Harness) -> None:
    h = ai_harness
    fake(h).drafts[LAKERS] = {"event_type": "legal_disciplinary"}
    await news_run(h)
    lakers = (await by_title(h))[LAKERS]
    h.telegram.updates = [callback(1, f"rv:e:{lakers.id}")]
    h.clock.advance(minutes=5)
    await h.run()
    prompt = next(
        p for p in h.telegram.sent() if p.get("reply_markup", {}).get("force_reply") is True
    )
    prompt_id = next(
        1000 + i + 1
        for i, (m, p) in enumerate(c for c in h.telegram.calls if c[0] == "sendMessage")
        if p is prompt
    )
    h.telegram.updates.append(
        message(2, "لیکرز برد\nلیکرز در بازی امشب پیروز شد.\n• نکته", reply_to=prompt_id)
    )
    h.clock.advance(minutes=5)
    await h.run()
    lakers = (await by_title(h))[LAKERS]
    assert lakers.status == "pending_review" and lakers.review_reason == "human_edit"
    async with h.repos() as repos:
        summary = await repos.summaries.get(lakers.summary_id)
    assert summary is not None and summary.origin == "human" and summary.created_by == OWNER_ID
    new_card = cards(h)[-1]
    assert "لیکرز در بازی امشب پیروز شد." in new_card["text"]
    h.telegram.updates.append(message(3, f"/publish {lakers.id}"))
    h.clock.advance(minutes=5)
    await h.run()
    assert (await by_title(h))[LAKERS].status == "published"
    post = channel_posts(h, h.chat.api_value if h.chat else "")[-1]
    assert "لیکرز در بازی امشب پیروز شد." in post and "• نکته" in post


async def test_waiting_items_expire_with_the_age_limit(ai_harness: Harness) -> None:
    h = ai_harness
    fake(h).drafts[LAKERS] = {"event_type": "death_obituary"}
    await news_run(h)
    assert (await by_title(h))[LAKERS].status == "pending_review"
    h.clock.advance(hours=7)  # older than max_article_age_hours (6)
    await h.run()
    assert (await by_title(h))[LAKERS].status == "expired"
    h.telegram.updates = [message(1, f"/approve {(await by_title(h))[LAKERS].id}")]
    h.clock.advance(minutes=5)
    await h.run()
    assert (await by_title(h))[LAKERS].status == "expired"


# ------------------------------------------------------------------ accuracy (A6)


async def test_an_invented_number_is_rewritten_once_then_published(ai_harness: Harness) -> None:
    h = ai_harness
    fake(h).drafts[DARTS] = {"summary": "لیتلر برای ۳ بار قهرمان جهان شد."}
    await news_run(h)
    darts = (await by_title(h))[DARTS]
    assert fake(h).count("rewrite") == 1
    assert darts.status == "published"
    async with h.repos() as repos:
        summary = await repos.summaries.get(darts.summary_id)
    assert summary is not None and summary.origin == "rewrite" and summary.valid
    assert "۳" not in summary.summary
    assert darts.scores and darts.scores["confidence"]["guard_state"] == "after_rewrite"


async def test_a_draft_that_stays_wrong_goes_to_a_human(ai_harness: Harness) -> None:
    h = ai_harness
    wrong = {"summary": "لیتلر برای ۳ بار قهرمان جهان شد."}
    fake(h).drafts[DARTS] = wrong
    fake(h).rewrites[DARTS] = wrong
    await news_run(h)
    darts = (await by_title(h))[DARTS]
    assert darts.status == "pending_review" and darts.review_reason == "guard_failed"
    assert darts.confidence_score is not None and darts.confidence_score <= 49
    card = cards(h)[-1]["text"]
    assert "عدد در منبع نیست" in card


async def test_the_verifier_catches_an_unsupported_statement(ai_harness: Harness) -> None:
    h = ai_harness
    fake(h).drafts[DRAW] = {"summary": "دو تیم مساوی کردند و آرسنال صدر جدول را از دست داد."}
    fake(h).unsupported[DRAW] = ["آرسنال صدر جدول را از دست داد"]
    fake(h).rewrites[DRAW] = {"summary": "دو تیم مساوی کردند و آرسنال صدر جدول را از دست داد."}
    await news_run(h)
    draw = (await by_title(h))[DRAW]
    assert draw.status == "pending_review"
    assert "جملهٔ بدون پشتوانه" in cards(h)[-1]["text"]


async def test_a_rumour_never_becomes_official(ai_harness: Harness) -> None:
    h = ai_harness
    fake(h).drafts[LAKERS] = {
        "event_type": "transfer",
        "transfer": {"level": "official", "player": "LeBron", "evidence": "$E"},
    }
    await news_run(h)
    lakers = (await by_title(h))[LAKERS]
    assert lakers.event_type == "transfer_rumor" and lakers.status == "pending_review"
    assert lakers.scores and lakers.scores["transfer_lowered_from"] == "official"
    card = cards(h)[-1]["text"]
    assert "🔄" in card and "🔴 شایعه" in card and "🔵 رسمی" in card


async def test_verified_glossary_spelling_is_mandatory(ai_harness: Harness) -> None:
    h = ai_harness
    h.config = h.config.model_copy(
        update={
            "glossary": GlossaryFile(
                names=[GlossaryEntry(original="Lakers", fa="لیکرز", kind="team", verified=True)]
            )
        }
    )
    wrong = {
        "summary": "لیکرزها برنده شدند.",
        "entities": [{"fa": "لیکرزها", "original": "Lakers", "type": "team"}],
    }
    fake(h).drafts[LAKERS] = wrong
    fake(h).rewrites[LAKERS] = wrong
    await news_run(h)
    lakers = (await by_title(h))[LAKERS]
    assert lakers.status == "pending_review"
    assert "املای نام با واژه‌نامه نمی‌خواند" in cards(h)[-1]["text"]


async def test_new_names_become_unverified_proposals(ai_harness: Harness) -> None:
    h = ai_harness
    fake(h).drafts[DARTS] = {
        "entities": [
            {"fa": "لوک لیتلر", "original": "Littler", "type": "player"},
            {"fa": "ساخته‌شده", "original": "Invented Name", "type": "player"},  # not in the text
        ]
    }
    await news_run(h)
    async with h.repos() as repos:
        rows = (await repos.session.scalars(sa.select(NameGlossary))).all()
    proposals = {r.original_name: r for r in rows if r.origin == "ai"}
    assert set(proposals) == {"Littler"}
    assert proposals["Littler"].verified_by_human is False
    entry = proposals["Littler"]
    h.telegram.updates = [message(1, "/names"), message(2, f"/name {entry.id} لوک لیتلر")]
    h.clock.advance(minutes=5)
    await h.run()
    async with h.repos() as repos:
        row = await repos.glossary.get(entry.id)
    assert row is not None and row.verified_by_human and row.verified_by == OWNER_ID


# ------------------------------------------------------------------ budget, failures, cache


async def test_no_budget_means_no_call_and_items_wait(ai_harness: Harness) -> None:
    h = ai_harness
    h.config = h.config.with_ai(max_calls_per_run=1)  # summarize + verify do not fit
    await news_run(h)
    assert fake(h).calls == []
    found = await by_title(h)
    assert found[LAKERS].status == "ai_pending"
    async with h.repos() as repos:
        job = await repos.session.scalar(
            sa.select(ProcessingJob).where(
                ProcessingJob.article_id == found[LAKERS].id, ProcessingJob.stage == "ai"
            )
        )
    assert job is not None and job.status == "pending" and job.attempts == 0


async def test_provider_quota_stops_the_stage_without_losing_items(ai_harness: Harness) -> None:
    h = ai_harness
    exc = AIBudgetExhausted("429 quota")
    exc.daily_limit = 20
    fake(h).fail("summarize", exc)
    await news_run(h)
    found = await by_title(h)
    assert found[LAKERS].status == "ai_pending"
    async with h.repos() as repos:
        assert await repos.settings.get("ai.daily_quota") == 20
        runs = (await repos.session.scalars(sa.select(AIRun))).all()
    assert [r.status for r in runs] == ["quota"]
    h.clock.advance(minutes=15)
    await h.run()  # the next run continues
    assert (await by_title(h))[LAKERS].status == "published"


async def test_invalid_output_retries_then_goes_to_a_human(ai_harness: Harness) -> None:
    h = ai_harness
    h.config = h.config.with_ai(max_attempts=2)
    for _ in range(2):
        fake(h).fail("summarize", AIInvalidOutput("not JSON"))
    await news_run(h)
    assert (await by_title(h))[LAKERS].status == "ai_pending"
    h.clock.advance(minutes=15)
    await h.run()
    lakers = (await by_title(h))[LAKERS]
    assert lakers.status == "pending_review" and lakers.summary_id is None
    assert (lakers.review_reason or "").startswith("ai_failed")
    card = next(c for c in cards(h) if f"rv:r:{lakers.id}" in str(c["reply_markup"]))
    assert "متن فارسی آماده نیست" in card["text"]
    buttons = [b["callback_data"] for row in card["reply_markup"]["inline_keyboard"] for b in row]
    assert buttons == [f"rv:e:{lakers.id}", f"rv:r:{lakers.id}"]  # no approve without a text


async def test_the_same_text_is_never_summarised_twice(ai_harness: Harness) -> None:
    h = ai_harness
    await news_run(h)
    darts = (await by_title(h))[DARTS]
    async with h.repos() as repos:
        article = await repos.articles.get(darts.id)
        assert article is not None
        from wanger_sports.domain.enums import ArticleStatus, Stage

        await repos.articles.set_status(article, ArticleStatus.AI_PENDING, h.clock.now())
        await repos.jobs.enqueue(article.id, Stage.AI, h.clock.now(), 50, reset=True)
        await repos.commit()
    calls = len(fake(h).calls)
    h.clock.advance(minutes=5)
    summary = await h.run()
    assert summary.ai["cached"] == 1 and len(fake(h).calls) == calls
    async with h.repos() as repos:
        n = await repos.session.scalar(
            sa.select(sa.func.count()).select_from(Summary).where(Summary.article_id == darts.id)
        )
    assert n == 1


# ------------------------------------------------------------------ main channel (B2)


async def test_main_channel_gets_persian_posts_only(engine: Any) -> None:
    server = FeedServer()
    first_feeds(server)
    async with server.client() as http:
        h = Harness(
            engine=engine,
            config=make_config(),
            clock=FakeClock(),
            server=server,
            telegram=FakeTelegram(),
            http=http,
            ai=None,  # no AI: nothing may reach the main channel
            mode=PublishMode.MAIN,
            chat=MAIN_CHANNEL,
        )
        await news_run(h)
        assert channel_posts(h, MAIN_CHANNEL.api_value) == []
        found = await by_title(h)
        assert found[LAKERS].status == "pending_review"
        assert found[LAKERS].review_reason == "no_persian_text"

        h.ai = FakeAI()
        h.server.add(
            MULTI_URL,
            rss(
                [
                    *later_multi_items(),
                    {"title": "Djokovic reaches the final", "link": "https://multi.example/n/9"},
                ]
            ),
        )
        h.clock.advance(minutes=15)
        await h.run()
        posts = channel_posts(h, MAIN_CHANNEL.api_value)
        assert len(posts) == 1 and "عنوان فارسی آزمایشی" in posts[0]
