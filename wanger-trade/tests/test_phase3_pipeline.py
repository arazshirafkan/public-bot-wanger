"""Phase 3 end to end with a fake AI: one event = one post, independent confirmation,
contradictions, updates, claims, and the owner's answers."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from wanger_trade.db.tables import StoryCluster

from .conftest import (
    BANK_URL,
    MULTI_URL,
    OWNER_ID,
    RETAIL,
    WIRE_URL,
    FakeClock,
    FakeTelegram,
    FeedServer,
    Harness,
    default_sources,
    first_feeds,
    make_config,
    rss,
    source,
)
from .fake_ai import FakeAI
from .test_phase2_pipeline import ai, by_title, callback, card, message, posts, step, to_owner

THIRD_URL = "https://third.example/rss"
RETAIL_B = "Retail sales in the US climb 0.6% for November"
RETAIL_FA = "خرده‌فروشی آمریکا در نوامبر ۰٫۶ درصد رشد کرد"
RETAIL_X = "US retail sales rise 0.9% in November"


@pytest.fixture
async def h(engine: Any) -> AsyncIterator[Harness]:
    server = FeedServer()
    first_feeds(server)
    server.add(THIRD_URL, rss([]))
    third = source("test-third", THIRD_URL, name="Persian Markets", language="fa")
    async with server.client() as http:
        yield Harness(
            engine=engine,
            config=make_config([*default_sources(), third]),
            clock=FakeClock(),
            server=server,
            telegram=FakeTelegram(),
            http=http,
            ai=FakeAI(),
            owner_id=OWNER_ID,
            admin_ids=frozenset({OWNER_ID}),
        )


async def publish_in(h: Harness, **feeds: str | tuple[str, str]) -> None:
    """New items (title or (title, description)) in the feeds wire / multi / bank / third."""
    urls = {"wire": WIRE_URL, "multi": MULTI_URL, "bank": BANK_URL, "third": THIRD_URL}
    for name, value in feeds.items():
        title, desc = value if isinstance(value, tuple) else (value, "")
        link = f"https://{name}.example/s/{abs(hash(title)) % 10**8}"
        h.server.add(urls[name], rss([{"title": title, "link": link, "desc": desc}]))
    await step(h)


async def story_of(h: Harness, title: str) -> StoryCluster:
    article = (await by_title(h))[title]
    async with h.repos() as repos:
        story = await repos.stories.get(article.story_id)
    assert story is not None
    return story


async def test_two_outlets_make_one_confirmed_post(h: Harness) -> None:
    await h.run()
    await publish_in(h, wire=RETAIL, multi=RETAIL_B)
    found = await by_title(h)
    assert sorted((found[RETAIL].status, found[RETAIL_B].status)) == ["merged", "published"]
    assert len(posts(h)) == 1
    assert "📌 وضعیت: تأییدشده (۲ منبع مستقل)" in posts(h)[0]
    story = await story_of(h, RETAIL)
    lead = found[RETAIL] if found[RETAIL].status == "published" else found[RETAIL_B]
    assert story.independent_sources == 2 and 70 <= (lead.confidence_score or 0) <= 89
    async with h.repos() as repos:
        claims = await repos.claims.for_story(story.id)
        assert claims and claims[0].status == "confirmed" and claims[0].origins == 2
        assert len(await repos.claims.evidence(claims[0].id)) == 2


async def test_a_later_repeat_in_persian_costs_no_ai_call(h: Harness) -> None:
    await h.run()
    await publish_in(h, wire=RETAIL)
    assert len(posts(h)) == 1 and "گزارش اولیه" in posts(h)[0]
    calls = len(ai(h).calls)
    await publish_in(h, third=RETAIL_FA)
    assert (await by_title(h))[RETAIL_FA].status == "merged"
    assert len(ai(h).calls) == calls and len(posts(h)) == 1
    assert (await story_of(h, RETAIL)).independent_sources == 2


async def test_sources_that_disagree_wait_for_the_owner(h: Harness) -> None:
    await h.run()
    await publish_in(h, wire=RETAIL, multi=RETAIL_X)
    found = await by_title(h)
    a, b = found[RETAIL], found[RETAIL_X]
    for row in (a, b):
        assert (row.status, row.review_reason) == ("pending_review", "contradiction")
        assert (row.confidence_score or 0) <= 59
        text = card(h, row.id)["text"]
        assert "⚠️ گزارش‌های متفاوت" in text and "۰٫۶ درصد" in text and "۰٫۹ درصد" in text
        assert "Example Wire" in text and "Example Markets" in text
    assert posts(h) == []
    # the owner knows which one is wrong: the other goes out without the warning
    h.telegram.updates = [callback(1, f"rv:r:{b.id}")]
    await step(h)
    assert "⚠️" not in card(h, a.id)["text"]  # a new card
    h.telegram.updates.append(callback(2, f"rv:a:{a.id}"))
    await step(h)
    assert len(posts(h)) == 1 and "⚠️" not in posts(h)[0]


async def test_the_refused_lead_leaves_the_story_to_the_other_version(h: Harness) -> None:
    await h.run()
    await publish_in(h, wire=RETAIL, multi=RETAIL_X)
    story = await story_of(h, RETAIL)
    other = next(e["article_id"] for e in story.reports if e["article_id"] != story.lead_article_id)
    h.telegram.updates = [callback(1, f"rv:r:{story.lead_article_id}")]
    await step(h)
    story = await story_of(h, RETAIL)
    assert story.lead_article_id == other and story.contradictions == []


async def test_an_approved_contradiction_shows_both_values(h: Harness) -> None:
    await h.run()
    await publish_in(h, wire=RETAIL, multi=RETAIL_X)
    row = (await by_title(h))[RETAIL]
    h.telegram.updates = [callback(1, f"rv:a:{row.id}")]
    await step(h)
    assert len(posts(h)) == 1
    assert "⚠️ گزارش‌های متفاوت" in posts(h)[0] and "تأییدشده" not in posts(h)[0]


async def test_a_contradiction_after_the_post_is_a_reply_only_with_approval(h: Harness) -> None:
    await h.run()
    await publish_in(h, wire=RETAIL)
    await publish_in(h, multi=RETAIL_X)
    late = (await by_title(h))[RETAIL_X]
    assert late.status == "pending_review" and len(posts(h)) == 1
    h.telegram.updates = [callback(1, f"rv:a:{late.id}")]
    await step(h)
    channel = [p for p in h.telegram.sent() if p["chat_id"] == h.chat.api_value]
    async with h.repos() as repos:
        first = await repos.posts.all()
    assert channel[1]["reply_parameters"]["message_id"] == first[0].message_ids[0]


async def test_a_queued_post_is_stopped_by_a_contradiction(h: Harness) -> None:
    await h.run()
    h.telegram.updates = [message(1, "/pause")]
    await publish_in(h, wire=RETAIL)
    assert (await by_title(h))[RETAIL].status == "queued"
    h.telegram.updates.append(message(2, "/resume"))
    await publish_in(h, multi=RETAIL_X)
    assert (await by_title(h))[RETAIL].status == "pending_review" and posts(h) == []


async def test_the_institution_confirms_its_own_decision(h: Harness) -> None:
    wire, bank = (
        "Fed cuts rates by 25 basis points",
        "Federal Reserve cuts rates by 25 basis points",
    )
    await h.run()
    await publish_in(h, wire=wire)
    await publish_in(h, bank=bank)
    channel = [p for p in h.telegram.sent() if p["chat_id"] == h.chat.api_value]
    assert len(channel) == 2
    assert channel[1]["text"].startswith("🔁 تأیید رسمی خبر قبلی")
    assert "📌 وضعیت: رسمی" in channel[1]["text"] and channel[1]["reply_parameters"]
    assert (await story_of(h, wire)).official_confirmation
    await step(h)
    assert len(posts(h)) == 2


async def test_what_the_owner_refused_does_not_come_back(h: Harness) -> None:
    h.telegram.updates = [message(1, "/pause")]
    await h.run()
    await publish_in(h, wire=RETAIL)
    row = (await by_title(h))[RETAIL]
    h.telegram.updates += [message(2, f"/reject {row.id}"), message(3, "/resume")]
    await publish_in(h, multi=RETAIL_B)
    assert (await by_title(h))[RETAIL_B].status == "merged" and posts(h) == []


async def test_a_better_report_replaces_a_draft_that_failed(h: Harness) -> None:
    ai(h).drafts[RETAIL] = ai(h).rewrites[RETAIL] = {"summary": "خرده‌فروشی ۶ درصد رشد کرد."}
    await h.run()
    await publish_in(h, wire=RETAIL)
    old = (await by_title(h))[RETAIL]
    assert old.review_reason == "guard_failed" and card(h, old.id)
    await publish_in(h, multi=RETAIL_B)
    found = await by_title(h)
    assert (found[RETAIL].status, found[RETAIL_B].status) == ("merged", "published")
    closed = [p for m, p in h.telegram.calls if m == "editMessageReplyMarkup"]
    assert "ادغام شد" in str(closed[-1]["reply_markup"])


async def test_a_rumour_told_twice_is_still_a_rumour(h: Harness) -> None:
    a = "Rumor: Binance to list Dogecoin futures ETF"
    b = "Binance rumored to list Dogecoin ETF futures"
    await h.run()
    await publish_in(h, wire=a, multi=b)
    found = await by_title(h)
    story = await story_of(h, a)
    assert story.independent_sources == 2 and posts(h) == []
    lead = next(r for r in found.values() if r.id == story.lead_article_id)
    assert lead.status == "pending_review" and (lead.confidence_score or 0) <= 69
    h.telegram.updates = [callback(1, f"rv:a:{lead.id}")]
    await step(h)
    assert len(posts(h)) == 1 and "تأییدشده" not in posts(h)[0]


async def test_the_story_command(h: Harness) -> None:
    await h.run()
    await publish_in(h, wire=RETAIL, multi=RETAIL_X)
    row = (await by_title(h))[RETAIL]
    h.telegram.updates = [message(1, f"/story {row.id}"), message(2, "/story 99999")]
    await step(h)
    answers = [p["text"] for p in to_owner(h)]
    shown = next(t for t in answers if t.startswith("🧩"))
    assert "Example Wire" in shown and "⚠️ گزارش‌های متفاوت" in shown and "ادعاها" in shown
    assert any("ماجرایی ندارد" in t for t in answers)
