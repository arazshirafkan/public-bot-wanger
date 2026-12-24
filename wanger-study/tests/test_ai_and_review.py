"""Phase 2 end to end (offline): Persian texts, the guard's gate, the owner's cards and panel."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from tests.conftest import (
    AMBIGUOUS,
    FEES,
    FULL,
    FUND_URL,
    NOW,
    PUBLISHABLE,
    ROLLING,
    VISA,
    Harness,
    later_items,
    rss,
    uncertain,
)
from tests.fake_ai import FakeAI, says
from wanger_study.config.models import AIConfig
from wanger_study.core.ai.provider import AIBudgetExhausted, AIInvalidOutput, AIUnavailable
from wanger_study.db.tables import Article
from wanger_study.domain.enums import ArticleStatus, PublishMode
from wanger_study.services.pipeline import RunSummary
from wanger_study.services.posts import version_of

OWNER, ADMIN, STRANGER = 111, 222, 999
FULL_FA: dict[str, Any] = {
    "title": says("بورسیهٔ کامل کارشناسی ارشد برای دانشجویان بین‌المللی", FULL),
    "summary": [says("ایرانی‌ها واجد شرایط این بورسیه هستند.", "Iranian citizens are eligible.")],
    "funding": says(
        "شهریهٔ کامل و ماهانه ۹۹۲ یورو کمک‌هزینه",
        "covers full tuition and a monthly stipend of 992 euros",
    ),
    "conditions": [says("مدرک کارشناسی لازم است.", "Applicants must have a bachelor's degree.")],
}


@pytest.fixture
def bot(harness: Harness) -> Harness:
    harness.ai = FakeAI(drafts={FULL: FULL_FA})
    harness.owner_id, harness.admin_ids = OWNER, frozenset({OWNER, ADMIN})
    return harness


async def news(h: Harness, *titles: str) -> RunSummary:
    """The baseline run, then a run in which (only) these items arrive."""
    await h.run()
    h.clock.advance(minutes=30)
    items = later_items()
    if titles:
        items = [i for i in items if i["title"] in titles or i["title"].startswith("Baseline")]
    h.server.add(FUND_URL, rss(items))
    return await h.run()


async def again(h: Harness, minutes: int = 30) -> RunSummary:
    h.clock.advance(minutes=minutes)
    return await h.run()


async def article(h: Harness, title: str) -> Article:
    async with h.repos() as repos:
        for status in ArticleStatus:
            for row in await repos.articles.by_status(status, 200):
                if row.title_original == title:
                    return row
    raise AssertionError(f"no article {title!r}")


def button(message: dict[str, Any], label: str) -> str:
    for row in message["reply_markup"]["inline_keyboard"]:
        for item in row:
            if label in item["text"]:
                return str(item["callback_data"])
    raise AssertionError(f"no button {label!r}")


def answers(h: Harness) -> list[str]:
    return [p["text"] for m, p in h.telegram.calls if m == "answerCallbackQuery"]


# ------------------------------------------------------------------------------ Persian texts


async def test_a_checked_persian_text_is_published(bot: Harness) -> None:
    summary = await news(bot, FULL)
    assert summary.errors == []
    assert summary.ai["routed"] == {"queued": 1}
    text = bot.telegram.sent()[0]["text"]
    assert "بورسیهٔ کامل کارشناسی ارشد" in text and FULL not in text
    assert "شهریهٔ کامل و ماهانه ۹۹۲ یورو کمک‌هزینه" in text
    assert "مدرک کارشناسی لازم است" in text and "«" not in text.split("پیش از اقدام")[0]
    assert "۳۱ ژانویه ۲۰۲۷" in text  # the deadline is the bot's own, not the AI's
    assert "https://fund.example/n/3" in text
    assert text.rstrip().endswith("پیش از اقدام، شرایط را در سایت رسمی بررسی کنید.")
    async with bot.repos() as repos:
        runs = await repos.ai_runs.count_since(NOW - timedelta(days=1))
    assert runs == 2  # summarize + verify


async def test_everything_that_is_published_was_written_and_checked(bot: Harness) -> None:
    await news(bot)
    assert len(bot.telegram.sent()) == PUBLISHABLE
    assert all(
        "خبر تازه از این نهاد" in p["text"] or "بورسیهٔ" in p["text"] for p in bot.telegram.sent()
    )


async def test_visa_news_waits_whatever_the_ai_says(bot: Harness) -> None:
    summary = await news(bot, VISA)
    assert summary.ai["routed"] == {"held": 1}
    assert bot.telegram.sent() == []
    card = bot.telegram.private()[0]
    assert card["chat_id"] == OWNER
    assert "همیشه تأیید شما را می‌خواهد" in card["text"]
    assert "خبر تازه از این نهاد" in card["text"]  # the exact post, in Persian


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"visa_or_immigration": True}, "ai_immigration"),
        ({"doubtful": True}, "ai_doubtful"),
        ({"insufficient_information": True}, "insufficient_information"),
        ({"funding": says("ماهانه ۵۰۰۰ یورو", "992 euros")}, "guard_failed"),
        ({"summary": [says("ایرانی‌ها واجد شرایط نیستند.", "made up")]}, "guard_failed"),
    ],
)
async def test_the_ai_can_only_add_doubts(
    bot: Harness, fields: dict[str, Any], reason: str
) -> None:
    assert bot.ai is not None
    bot.ai.drafts = bot.ai.rewrites = {FULL: FULL_FA | fields}
    await news(bot, FULL)
    held = await article(bot, FULL)
    assert (held.status, held.status_reason) == ("held", reason)
    assert bot.telegram.sent() == [] and len(bot.telegram.private()) == 1


async def test_one_rewrite_repairs_a_wrong_text(bot: Harness) -> None:
    assert bot.ai is not None
    bot.ai.drafts = {FULL: FULL_FA | {"funding": says("ماهانه ۹۹۹ یورو", "992 euros")}}
    bot.ai.rewrites = {FULL: FULL_FA}
    await news(bot, FULL)
    assert [name for name, _ in bot.ai.calls] == ["summarize", "rewrite", "verify"]
    assert "number_not_in_source" in str(bot.ai.calls[1][1][0]["problems"])
    assert "۹۹۲" in bot.telegram.sent()[0]["text"]


async def test_the_second_look_must_support_every_sentence(bot: Harness) -> None:
    assert bot.ai is not None
    bot.ai.unsupported = {"مدرک کارشناسی لازم است."}
    bot.ai.rewrites = {FULL: FULL_FA}
    await news(bot, FULL)
    assert (await article(bot, FULL)).status_reason == "guard_failed"
    assert "بررسی دوم AI این جمله را تأیید نکرد" in bot.telegram.private()[0]["text"]


async def test_a_missing_verdict_is_not_a_pass(bot: Harness) -> None:
    assert bot.ai is not None
    bot.ai.unchecked = {FULL}
    await news(bot, FULL)
    assert (await article(bot, FULL)).status == "held" and bot.telegram.sent() == []


async def test_no_answer_goes_to_the_owner_after_the_last_attempt(bot: Harness) -> None:
    assert bot.ai is not None
    bot.ai.missing = {FULL}
    await news(bot, FULL)
    assert (await article(bot, FULL)).status == "ai_pending"
    await again(bot)
    await again(bot)
    held = await article(bot, FULL)
    assert (held.status, held.status_reason) == ("held", "ai_failed")
    assert "متن فارسی ندارد" in bot.telegram.private()[0]["text"]


@pytest.mark.parametrize("error", [AIUnavailable("gemini 500"), AIBudgetExhausted("quota")])
async def test_an_unreachable_ai_costs_no_attempt(bot: Harness, error: Exception) -> None:
    assert bot.ai is not None
    bot.ai.fail("summarize", error)
    summary = await news(bot, FULL)
    assert summary.ai["stopped"] and bot.telegram.sent() == []
    assert bot.telegram.private() == []
    async with bot.repos() as repos:
        job = (await repos.articles.by_status(ArticleStatus.AI_PENDING, 5))[0]
        assert job.title_original == FULL
    await again(bot)
    assert len(bot.telegram.sent()) == 1


async def test_a_bad_answer_is_retried_later(bot: Harness) -> None:
    assert bot.ai is not None
    bot.ai.fail("summarize", AIInvalidOutput("not json"))
    summary = await news(bot, FULL)
    assert summary.ai["failed"] == 1
    await again(bot)
    assert len(bot.telegram.sent()) == 1


async def test_the_daily_cap_is_kept(bot: Harness) -> None:
    ai = AIConfig(max_calls_per_day=2, max_calls_per_run=2, pace_daily_quota=False)
    pipeline = bot.config.pipeline.model_copy(update={"ai": ai})
    bot.config = bot.config.model_copy(update={"pipeline": pipeline})
    await news(bot)
    assert bot.ai is not None and len(bot.ai.calls) == 2
    summary = await again(bot)
    assert summary.ai["stopped"] == "budget" and len(bot.ai.calls) == 2
    await again(bot, minutes=24 * 60)
    assert len(bot.ai.calls) == 4


async def test_without_a_key_the_source_words_are_posted(bot: Harness) -> None:
    bot.ai = None
    summary = await news(bot, FULL, VISA)
    assert summary.ai["skipped"] == "no_api_key"
    assert FULL in bot.telegram.sent()[0]["text"]
    assert "متن فارسی ندارد" in bot.telegram.private()[0]["text"]


async def test_a_removed_key_leaves_nothing_behind(bot: Harness) -> None:
    ai = bot.ai
    assert ai is not None
    ai.fail("summarize", AIUnavailable("down"))
    await news(bot, FULL)
    bot.ai = None
    await again(bot)
    assert len(bot.telegram.sent()) == 1


async def test_a_dry_run_sends_and_decides_nothing(bot: Harness) -> None:
    await news(bot, VISA)
    data = button(bot.telegram.private()[0], "تأیید")
    before = len(bot.telegram.calls)
    bot.telegram.tap(data, OWNER)
    bot.mode = PublishMode.DRY_RUN
    bot.clock.advance(minutes=30)
    await bot.run()
    assert len(bot.telegram.calls) == before
    assert (await article(bot, VISA)).status == "held"


# ------------------------------------------------------------------------------ cards


async def test_approval_publishes_once(bot: Harness) -> None:
    await news(bot, VISA)
    bot.telegram.tap(button(bot.telegram.private()[0], "تأیید"), OWNER)
    await again(bot)
    assert len(bot.telegram.sent()) == 1
    assert "✅" in answers(bot)[0]
    done = [p for m, p in bot.telegram.calls if m == "editMessageReplyMarkup"]
    assert "تأیید شد" in done[0]["reply_markup"]["inline_keyboard"][0][0]["text"]
    bot.telegram.tap(button(bot.telegram.private()[0], "تأیید"), OWNER)
    await again(bot)
    assert len(bot.telegram.sent()) == 1 and "منتظر تصمیم نیست" in answers(bot)[1]


async def test_an_approved_post_with_an_unknown_outcome_is_not_resent(bot: Harness) -> None:
    await news(bot, VISA)
    bot.telegram.tap(button(bot.telegram.private()[0], "تأیید"), OWNER)
    bot.telegram.fail("sendMessage", uncertain())
    await again(bot)
    await again(bot)
    assert len(bot.telegram.sent()) == 1  # one try only


async def test_rejection_and_strangers(bot: Harness) -> None:
    await news(bot, VISA)
    card = bot.telegram.private()[0]
    bot.telegram.tap(button(card, "تأیید"), STRANGER)
    bot.telegram.write("/panel", STRANGER)
    await again(bot)
    assert (await article(bot, VISA)).status == "held" and answers(bot) == []
    (reply,) = [p for p in bot.telegram.private() if p["chat_id"] == STRANGER]
    assert "دستورهای مالک" not in reply["text"]  # what every user gets
    bot.telegram.tap(button(card, "رد"), OWNER)
    await again(bot)
    assert (await article(bot, VISA)).status == "rejected"
    assert bot.telegram.sent() == []


async def test_an_open_card_is_not_sent_twice(bot: Harness) -> None:
    await news(bot, VISA)
    await again(bot)
    assert len(bot.telegram.private()) == 1


async def test_a_passed_deadline_cannot_be_approved(bot: Harness) -> None:
    await bot.run()
    title = "New scholarship from a newspaper: apply now"
    items = [
        {
            "title": title,
            "link": "https://fund.example/n/77",
            "desc": "Closing soon. Application deadline: 20 December 2026. The visa is needed.",
        }
    ]
    bot.server.add(FUND_URL, rss(items))
    await again(bot)
    card = bot.telegram.private()[0]
    bot.telegram.tap(button(card, "انتشار"), OWNER)
    bot.clock.advance(days=3)
    await bot.run()
    assert (await article(bot, title)).status == "expired"
    assert bot.telegram.sent() == [] and "دیر شده" in answers(bot)[0]


async def test_an_approval_for_an_old_version_does_not_count(bot: Harness) -> None:
    await news(bot, AMBIGUOUS)
    old = button(bot.telegram.private()[0], "تأیید")
    items = [i for i in later_items() if i["title"] == AMBIGUOUS]
    items[0]["desc"] = "Application deadline: 5 May 2027."
    bot.server.add(FUND_URL, rss(items))
    await again(bot)  # the feed changed the deadline: a new text and a new card
    cards = bot.telegram.private()
    assert len(cards) == 2 and "ددلاین عوض شده" in cards[1]["text"]
    bot.telegram.tap(old, OWNER)
    await again(bot)
    assert bot.telegram.sent() == [] and "عوض شده" in answers(bot)[0]
    bot.telegram.tap(button(cards[1], "تأیید"), OWNER)
    await again(bot)
    assert "۵ مه ۲۰۲۷" in bot.telegram.sent()[0]["text"]


async def test_the_owner_edits_then_approves(bot: Harness) -> None:
    await news(bot, VISA)
    bot.telegram.tap(button(bot.telegram.private()[0], "ویرایش"), OWNER)
    await again(bot)
    prompt = bot.telegram.private()[1]
    assert prompt["reply_markup"]["force_reply"] is True
    prompt_id = bot.telegram.next_id
    bot.telegram.write("تیتر <تازه>\nمتن مالک ۷۷ روز.", OWNER, reply_to=prompt_id)
    await again(bot)
    assert bot.telegram.sent() == []  # an edit is not an approval
    card = bot.telegram.private()[2]
    assert "عدد در منبع نیست" in card["text"] and "تیتر &lt;تازه&gt;" in card["text"]
    bot.telegram.tap(button(card, "تأیید"), OWNER)
    await again(bot)
    assert "متن مالک ۷۷ روز" in bot.telegram.sent()[0]["text"]


async def test_an_undeliverable_card_is_tried_again(bot: Harness) -> None:
    from tests.conftest import not_sent

    bot.telegram.fail("sendMessage", not_sent(403, "bot can't initiate conversation"))
    await news(bot, VISA)
    await again(bot)
    assert len(bot.telegram.private()) == 2
    async with bot.repos() as repos:
        row = await article(bot, VISA)
        assert [r.version for r in await repos.reviews.open_for(row.id)] == [version_of(row)]


# ------------------------------------------------------------------------------ panel


async def test_the_panel(bot: Harness) -> None:
    await news(bot, VISA)
    number = (await article(bot, VISA)).id
    for text in ("/panel", "/status", "/pending", "/sources", f"/show {number}", "/nonsense", "hi"):
        bot.telegram.write(text, ADMIN)
    await again(bot)
    replies = [p for p in bot.telegram.private() if p["chat_id"] == ADMIN]
    assert button(replies[0], "وضعیت") == "pn:status"
    assert "منتظر تصمیم شما: ۱" in replies[1]["text"] and "AI امروز: ۲ از" in replies[1]["text"]
    assert f"/show {number}" in replies[2]["text"]
    assert "Example Home Office" in replies[3]["text"]
    assert "بررسی خبر" in replies[4]["text"]
    assert len(replies) == 7  # the last two are answered like any user's message
    assert "دستورهای مالک" not in replies[5]["text"] + replies[6]["text"]
    bot.telegram.write(f"/approve {number}", ADMIN)
    await again(bot)
    assert len(bot.telegram.sent()) == 1


async def test_pause_and_resume(bot: Harness) -> None:
    bot.telegram.write("/pause", OWNER)
    summary = await news(bot, ROLLING, FEES)
    assert "paused" in summary.publish["skipped"] and bot.telegram.sent() == []
    bot.telegram.tap("pn:resume", OWNER)
    await again(bot)
    assert len(bot.telegram.sent()) == 2
