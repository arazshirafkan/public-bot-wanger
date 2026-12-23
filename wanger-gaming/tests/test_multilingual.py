"""The multi-language engine end to end: feed → base text → translations → channels.

The AI is the offline tests/fake_ai.py; the checks, the queues and the posts are the real ones."""

from __future__ import annotations

from typing import Any

import pytest
import sqlalchemy as sa

from wanger_gaming.ai.provider import AIBudgetExhausted, AIInvalidOutput, AIUnavailable
from wanger_gaming.db.tables import (
    AIRun,
    Article,
    BaseTextRow,
    Delivery,
    PublishedPost,
    Translation,
)
from wanger_gaming.domain.chatref import ChatRef
from wanger_gaming.domain.enums import PublishMode, RunStatus

from .conftest import MIXED_URL, OFFICIAL_URL, Harness, make_config, not_sent, rss, uncertain
from .fake_ai import FakeAI
from .samples import DRAFT, SOURCE_BODY, SOURCE_TITLE, TRANSLATIONS

ITEM = {"title": SOURCE_TITLE, "link": "https://platform.example/blog/fable", "desc": SOURCE_BODY}
CHANNELS = {
    code: ChatRef.parse(f"-10055555555{n:02}")
    for n, code in enumerate(["en", *TRANSLATIONS], start=1)
}
COOP = "A tiny studio announces its first co-op game"
COOP_RU = ("Небольшая студия анонсировала свою первую игру", "Небольшая студия анонсировала игру.")


def with_languages(h: Harness, *codes: str, **ai: Any) -> None:
    languages = h.config.languages
    packs = {
        code: pack.model_copy(update={"enabled": code in codes})
        for code, pack in languages.languages.items()
    }
    pipeline = h.config.pipeline
    h.config = h.config.model_copy(
        update={
            "languages": languages.model_copy(update={"languages": packs}),
            "pipeline": pipeline.model_copy(
                update={"ai": pipeline.ai.model_copy(update={"pace_daily_quota": False, **ai})}
            ),
        }
    )


@pytest.fixture
async def h(harness: Harness) -> Harness:
    harness.config = make_config(max_posts_per_run=20)
    harness.ai = FakeAI()
    harness.ai.drafts["Fable delayed"] = dict(DRAFT)
    harness.ai.translations[SOURCE_TITLE] = dict(TRANSLATIONS)
    harness.ai.translations[COOP] = {"ru": COOP_RU}
    with_languages(harness, "fa", "en", "ru")
    await harness.run()  # the baseline
    return harness


async def news(h: Harness, *items: dict[str, Any], url: str = OFFICIAL_URL, **opts: Any) -> Any:
    h.server.add(url, rss(list(items) or [ITEM]))
    return await again(h, **opts)


async def again(h: Harness, **ahead: float) -> Any:
    h.clock.advance(**(ahead or {"minutes": 15}))
    return await h.run()


async def rows(h: Harness, table: Any) -> list[Any]:
    async with h.repos() as repos:
        return list((await repos.session.scalars(sa.select(table).order_by(table.id))).all())


async def queue(h: Harness) -> dict[str, tuple[str, str | None]]:
    return {d.language: (d.status, d.reason) for d in await rows(h, Delivery)}


async def item(h: Harness, title: str = SOURCE_TITLE) -> Article:
    async with h.repos() as repos:
        found = await repos.session.scalar(
            sa.select(Article).where(Article.title_original == title)
        )
    assert found is not None
    return found


def texts(h: Harness) -> list[str]:
    return [p["text"] for p in h.telegram.sent()]


# ------------------------------------------------------------------ all 13 languages


async def test_one_item_in_all_13_languages_with_their_labels(h: Harness) -> None:
    with_languages(h, *h.config.languages.languages)
    summary = await news(h)
    assert summary.status is RunStatus.OK, summary.as_dict()
    sent = texts(h)
    assert len(sent) == 13
    for code, pack in h.config.languages.languages.items():
        (post,) = [t for t in sent if t.startswith(f"🌐 {pack.native} ({code})\n")]
        title = SOURCE_TITLE if code == "en" else TRANSLATIONS[code][0]
        assert f"⏳ <b>{title.replace(chr(39), '&#x27;')}</b>" in post or title in post
        labels = pack.labels
        assert f"🕹 {labels['platform']}: PS5, Xbox Series X|S, PC\n" in post
        assert f"📅 {labels['release']}: " in post
        assert f"📌 {labels['status']}: {labels['official']}\n" in post
        assert f'🔗 {labels["source"]}: <a href="{ITEM["link"]}">Example Platform</a>\n#' in post
    assert h.ai is not None  # one request for the base text, one for all 12 languages, 2 checks
    assert [op for op, _ in h.ai.calls] == ["draft", "verify", "translate", "check"]
    assert (await item(h)).status == "published"
    assert {s for s, _ in (await queue(h)).values()} == {"sent"}


async def test_the_exact_english_and_persian_posts(h: Harness) -> None:
    await news(h)
    fa = next(t for t in texts(h) if "(fa)" in t)
    title, summary = TRANSLATIONS["fa"]
    assert fa == (
        f"🌐 فارسی (fa)\n⏳ <b>{title}</b>\n\n{summary}\n\n"
        "🕹 پلتفرم: PS5, Xbox Series X|S, PC\n"
        "📅 انتشار: ۱۸ فوریهٔ ۲۰۲۷\n"
        "📌 وضعیت: رسمی\n"
        '🔗 منبع: <a href="https://platform.example/blog/fable">Example Platform</a>\n'
        "#Fable #PC #PlayStation"
    )


# ------------------------------------------------------------------ no language is the main one


@pytest.mark.parametrize("broken", ["fa", "ru"])
async def test_a_rejected_translation_stops_only_its_language(h: Harness, broken: str) -> None:
    assert h.ai is not None
    title, summary = TRANSLATIONS[broken]
    h.ai.translations[SOURCE_TITLE][broken] = (
        title,
        summary.replace("25", "95").replace("۲۵", "۹۵"),
    )
    await news(h)
    found = await queue(h)
    assert found[broken][0] == "rejected" and str(found[broken][1]).startswith("new_number")
    assert {s for lang, (s, _) in found.items() if lang != broken} == {"sent"}
    assert len(texts(h)) == 2 and not any(f"({broken})" in t for t in texts(h))
    before = len(h.ai.calls)
    await again(h)
    assert len(h.ai.calls) == before  # not translated again, not sent again
    assert len(texts(h)) == 2


async def test_the_ai_check_rejects_one_language(h: Harness) -> None:
    assert h.ai is not None
    h.ai.unfaithful = {"ru"}
    await news(h)
    assert (await queue(h))["ru"] == ("rejected", "ai_check: adds a cause")
    assert len(texts(h)) == 2


async def test_without_persian_the_others_go_on(h: Harness) -> None:
    with_languages(h, "ru", "de")
    await news(h)
    assert sorted(t.split("(")[1][:2] for t in texts(h)) == ["de", "ru"]


async def test_a_missing_answer_is_asked_again_then_given_up(h: Harness) -> None:
    assert h.ai is not None
    h.ai.silent = {"ru"}
    await news(h)
    assert (await queue(h))["ru"] == ("translate", "no_answer") and len(texts(h)) == 2
    await again(h)
    await again(h)
    assert (await queue(h))["ru"] == ("rejected", "no_answer")
    asked = [i["languages"] for op, items in h.ai.calls if op == "translate" for i in items]
    assert asked == [["fa", "ru"], ["ru"], ["ru"]]  # the finished language is not asked again
    assert (await item(h)).status == "published"


async def test_a_translation_is_made_once_per_prompt_version(h: Harness) -> None:
    assert h.ai is not None
    h.ai.failures["check"] = [AIUnavailable("gemini 503")]
    summary = await news(h)
    assert "503" in str(summary.errors) and len(texts(h)) == 1  # English only
    assert {t.status for t in await rows(h, Translation)} == {"unchecked"}
    await again(h)  # only the check is repeated
    assert h.ai.count("translate") == 1 and h.ai.count("check") == 2
    assert len(texts(h)) == 3 and len(await rows(h, Translation)) == 2


async def test_a_language_switched_on_later_gets_only_waiting_news(h: Harness) -> None:
    h.config = make_config(max_posts_per_run=0)
    with_languages(h, "en")
    await news(h)
    assert set(await queue(h)) == {"en"}
    h.config = make_config(max_posts_per_run=20)
    with_languages(h, "en", "fa")
    await again(h)
    assert {s for s, _ in (await queue(h)).values()} == {"sent"} and len(texts(h)) == 2
    with_languages(h, "en", "fa", "ru")
    await again(h)  # finished items are not opened again
    assert set(await queue(h)) == {"en", "fa"}


# ------------------------------------------------------------------ main mode


async def test_every_language_posts_to_its_own_channel_without_a_tag(h: Harness) -> None:
    h.mode = PublishMode.MAIN
    h.channels = {k: CHANNELS[k] for k in ("fa", "en")}  # ru is on but has no channel
    await news(h)
    sent = {p["chat_id"]: p["text"] for p in h.telegram.sent()}
    assert set(sent) == {CHANNELS["fa"].api_value, CHANNELS["en"].api_value}
    assert not any("🌐" in t for t in sent.values())
    assert set(await queue(h)) == {"fa", "en"}


async def test_one_broken_channel_does_not_stop_the_others(h: Harness) -> None:
    h.mode = PublishMode.MAIN
    h.channels = {k: CHANNELS[k] for k in ("fa", "en", "ru")}
    h.telegram.fail("sendMessage", not_sent(403, "Forbidden: bot was kicked"))  # fa is first
    summary = await news(h)
    assert summary.status is RunStatus.PARTIAL
    found = await queue(h)
    assert found["fa"][0] == "ready" and found["en"][0] == found["ru"][0] == "sent"
    await again(h)
    assert (await queue(h))["fa"][0] == "sent" and len(texts(h)) == 4  # one refused + three


async def test_an_unknown_outcome_is_never_sent_again(h: Harness) -> None:
    h.telegram.fail("sendMessage", uncertain())
    await news(h)
    assert sorted(s for s, _ in (await queue(h)).values()) == ["sent", "sent", "uncertain"]
    await again(h)
    assert len(texts(h)) == 3
    assert (await item(h)).status == "published"


async def test_a_crashed_claim_of_one_language(h: Harness) -> None:
    await news(h)
    async with h.repos() as repos:
        post = await repos.session.scalar(
            sa.select(PublishedPost).where(PublishedPost.language == "ru")
        )
        row = await repos.session.scalar(sa.select(Delivery).where(Delivery.language == "ru"))
        assert post is not None and row is not None
        post.status, row.status = "claimed", "ready"
        await repos.commit()
    await again(h, minutes=30)
    assert (await queue(h))["ru"][0] == "uncertain" and len(texts(h)) == 3


# ------------------------------------------------------------------ quota and order


async def test_important_news_goes_first_and_old_news_expires(h: Harness) -> None:
    assert h.ai is not None
    with_languages(h, "en", "ru", articles_per_call=1, max_calls_per_run=4)
    patch = {"title": COOP, "link": "https://platform.example/blog/coop"}
    trailer = {"title": "Fable gets a new trailer", "link": "https://platform.example/blog/t"}
    await news(h, trailer, patch, ITEM)
    drafted = [i["text"] for op, items in h.ai.calls if op == "draft" for i in items]
    assert len(drafted) == 1 and not drafted[0].startswith("Fable gets")
    h.clock.advance(hours=7)
    await h.run()
    left = await item(h, "Fable gets a new trailer")
    assert left.status == "expired" and left.base_text_id is None
    assert not any("trailer" in t for t in texts(h))


async def test_a_translation_that_waits_too_long_expires(h: Harness) -> None:
    assert h.ai is not None
    h.ai.failures["translate"] = [AIBudgetExhausted("429")]
    await news(h)
    assert len(texts(h)) == 1  # English needs no translation
    await again(h, hours=7)
    found = await queue(h)
    assert found["fa"][0] == found["ru"][0] == "expired" and len(texts(h)) == 1


async def test_quota_and_outage_cost_no_attempt(h: Harness) -> None:
    assert h.ai is not None
    limit = AIBudgetExhausted("429 per day")
    limit.daily_limit = 20
    h.ai.failures["draft"] = [limit, AIUnavailable("gemini 503"), AIUnavailable("gemini 503")]
    for _ in range(3):
        await (news(h) if h.ai.count("draft") == 0 else again(h))
        assert (await item(h)).status == "ai_pending"
    await again(h)
    assert len(texts(h)) == 3
    async with h.repos() as repos:
        assert await repos.settings.get("ai.daily_quota") == 20  # learned from Google's answer
    runs = await rows(h, AIRun)
    assert [r.status for r in runs[:3]] == ["quota", "error", "error"]


async def test_the_daily_quota_is_never_exceeded(h: Harness) -> None:
    assert h.ai is not None
    with_languages(h, "en", "ru", max_calls_per_day=2)
    summary = await news(h)
    assert len(h.ai.calls) == 2 and summary.ai["stopped"] == "budget"
    await again(h)
    assert len(h.ai.calls) == 2


async def test_several_items_share_one_translation_request(h: Harness) -> None:
    assert h.ai is not None
    with_languages(h, "en", "ru")
    await news(h, ITEM, {"title": COOP, "link": "https://platform.example/blog/coop"})
    (asked,) = [items for op, items in h.ai.calls if op == "translate"]
    assert len(asked) == 2 and len(texts(h)) == 4


# ------------------------------------------------------------------ the base text


async def test_an_invented_number_is_rewritten_once(h: Harness) -> None:
    assert h.ai is not None
    bad = {**DRAFT, "summary": f"{DRAFT['summary']} It cost 90 million dollars."}
    h.ai.drafts["Fable delayed"] = bad
    h.ai.rewrites["Fable delayed"] = dict(DRAFT)
    await news(h)
    (base,) = await rows(h, BaseTextRow)
    assert base.origin == "rewrite" and "90 million" not in base.summary
    assert len(texts(h)) == 3


async def test_a_text_that_stays_wrong_goes_to_a_human(h: Harness) -> None:
    assert h.ai is not None
    bad = {**DRAFT, "summary": f"{DRAFT['summary']} It cost 90 million dollars."}
    h.ai.drafts["Fable delayed"] = h.ai.rewrites["Fable delayed"] = bad
    await news(h)
    found = await item(h)
    assert (found.status, found.review_reason) == ("pending_review", "guard_failed")
    assert texts(h) == [] and h.ai.count("translate") == 0


async def test_what_the_verifier_does_not_find_is_not_published(h: Harness) -> None:
    assert h.ai is not None
    h.ai.unsupported["Fable delayed"] = ["The studio says it needs more time to polish the game."]
    h.ai.rewrites["Fable delayed"] = dict(DRAFT)
    await news(h)
    assert (await item(h)).status == "pending_review" and texts(h) == []


async def test_a_failed_verification_is_never_a_pass(h: Harness) -> None:
    assert h.ai is not None
    h.ai.failures["verify"] = [AIInvalidOutput("bad json"), AIInvalidOutput("bad json")]
    h.ai.rewrites["Fable delayed"] = dict(DRAFT)
    await news(h)
    assert (await item(h)).status == "pending_review" and texts(h) == []


async def test_an_item_that_keeps_failing_goes_to_a_human(h: Harness) -> None:
    assert h.ai is not None
    h.ai.failures["draft"] = [AIInvalidOutput("bad json") for _ in range(3)]
    await news(h)
    await again(h)
    await again(h)
    found = await item(h)
    assert found.status == "pending_review" and str(found.review_reason).startswith("ai_failed")


@pytest.mark.parametrize("by", ["rules", "ai"])
async def test_sensitive_news_waits_for_the_owner(h: Harness, by: str) -> None:
    assert h.ai is not None
    if by == "rules":
        story = {"title": "Fable studio lays off 50 people", "link": "https://mixed.example/n/10"}
        await news(h, story, url=MIXED_URL)
        found = await item(h, story["title"])
    else:
        h.ai.drafts["Fable delayed"] = {**DRAFT, "event_type": "legal"}
        await news(h)
        found = await item(h)
    assert found.status == "pending_review" and found.base_text_id is not None
    assert str(found.review_reason).startswith("sensitive:")
    assert texts(h) == [] and h.ai.count("translate") == 0


@pytest.mark.parametrize(
    ("first", "reason"),
    [
        ({"event_type": "legal"}, "sensitive:legal"),
        ({"accusation": True}, "sensitive:accusation"),
        ({"rumor": True}, "guard_failed"),  # the rewrite has no word of doubt either
    ],
)
async def test_a_rewrite_never_removes_a_safety_label(
    h: Harness, first: dict[str, Any], reason: str
) -> None:
    assert h.ai is not None
    bad = f"{DRAFT['summary']} It cost 90 million dollars."
    h.ai.drafts["Fable delayed"] = {**DRAFT, "summary": bad, **first}
    h.ai.rewrites["Fable delayed"] = dict(DRAFT)
    await news(h)
    found = await item(h)
    assert (found.status, found.review_reason) == ("pending_review", reason)
    assert texts(h) == []


# ------------------------------------------------------------------ with and without a key


async def test_without_a_key_the_phase_one_posts_stay(h: Harness) -> None:
    h.ai = None
    await news(h)
    (post,) = texts(h)
    assert "📰 منبع: Example Platform" in post


async def test_waiting_items_move_when_the_key_comes_or_goes(h: Harness) -> None:
    ai, h.ai = h.ai, None
    h.config = make_config(max_posts_per_run=0)
    with_languages(h, "fa", "en")
    await news(h)
    assert (await item(h)).status == "queued"
    h.ai = ai
    h.config = make_config(max_posts_per_run=20)
    with_languages(h, "fa", "en")
    await again(h)
    assert len(texts(h)) == 2 and all("🌐" in t for t in texts(h))
    assert ai is not None
    ai.failures["draft"] = [AIUnavailable("down")]
    await news(h, {"title": COOP, "link": "https://platform.example/blog/coop"})
    assert (await item(h, COOP)).status == "ai_pending"
    h.ai = None
    await again(h)
    assert (await item(h, COOP)).status == "published" and len(texts(h)) == 3


async def test_a_dry_run_previews_every_language(h: Harness) -> None:
    h.mode = PublishMode.DRY_RUN
    await news(h)
    assert texts(h) == []
    shown = [o for o in h.output if o.startswith("=== [dry-run]")]
    assert sorted(o.split("language=")[1][:2] for o in shown) == ["en", "fa", "ru"]
    h.mode = PublishMode.TEST
    await again(h)
    assert texts(h) == []  # a previewed item is never sent later


async def test_old_translations_go_and_the_history_stays(h: Harness) -> None:
    await news(h)
    h.clock.advance(days=40)
    await h.run()
    assert await rows(h, Translation) == [] and await rows(h, AIRun) == []
    (base,) = await rows(h, BaseTextRow)
    assert base.title == SOURCE_TITLE and base.draft is None
    assert {p.text for p in await rows(h, PublishedPost)} == {None}
