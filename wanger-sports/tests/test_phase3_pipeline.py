"""Phase 3 end to end with a fake AI: stories, merging without AI calls, independent sources,
contradictions to a human, and updates of a published story sent as replies."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
import sqlalchemy as sa

from wanger_sports.db.tables import Article, Claim, Evidence, StoryCluster, TransferRecord
from wanger_sports.domain.enums import RunStatus

from .conftest import (
    OWNER_ID,
    FakeClock,
    FakeTelegram,
    FeedServer,
    Harness,
    make_config,
    rss,
    source,
)
from .fake_ai import FakeAI

A_URL, B_URL, C_URL, OFF_URL = (
    "https://a.example/rss",
    "https://b.example/rss",
    "https://c.example/rss",
    "https://club.example/rss",
)
DERBY = {
    "event_type": "match_result",
    "entities": [
        {"fa": "اینتر", "original": "Inter", "type": "team"},
        {"fa": "میلان", "original": "Milan", "type": "team"},
    ],
}
TALKS = {
    "event_type": "transfer_rumor",
    "entities": [
        {"fa": "امباپه", "original": "Mbappe", "type": "player"},
        {"fa": "چلسی", "original": "Chelsea", "type": "team"},
        {"fa": "رئال مادرید", "original": "Real Madrid", "type": "team"},
    ],
    "transfer": {
        "level": "strong_report",
        "transfer_type": "advanced_negotiation",
        "player": "Mbappe",
        "current_club": "Real Madrid",
        "potential_club": "Chelsea",
        "evidence": "$E",
    },
}
OFFICIAL = {
    **TALKS,
    "event_type": "transfer",
    "transfer": {**TALKS["transfer"], "level": "official", "transfer_type": "official_transfer"},
}


def sources() -> list[Any]:
    return [
        source("src-a", A_URL, sport="football", name="Agency A", owner_group="group-a"),
        source("src-b", B_URL, sport="football", name="Paper B"),
        source("src-c", C_URL, sport="football", name="Site C", owner_group="group-a"),
        source(
            "club",
            OFF_URL,
            sport="football",
            name="Chelsea FC",
            source_type="official_club",
            reliability_score=95,
        ),
    ]


def item(n: int, title: str, desc: str = "") -> dict[str, Any]:
    return {"title": title, "link": f"https://n.example/{n}", "desc": desc or title}


@pytest.fixture
async def h(engine: Any) -> AsyncIterator[Harness]:
    server = FeedServer()
    for i, url in enumerate((A_URL, B_URL, C_URL, OFF_URL)):
        server.add(url, rss([item(900 + i, f"Baseline item number {i} of this feed")]))
    async with server.client() as http:
        ai = FakeAI(drafts={"advanced talks": TALKS, "officially": OFFICIAL, "Inter": DERBY})
        harness = Harness(
            engine=engine,
            config=make_config(sources()),
            clock=FakeClock(),
            server=server,
            telegram=FakeTelegram(),
            http=http,
            ai=ai,
        )
        first = await harness.run()  # everything already in the feeds is baseline
        assert first.status is RunStatus.OK, first.as_dict()
        yield harness


async def publish(h: Harness, url: str, *items: dict[str, Any]) -> None:
    h.server.add(url, rss(list(items)))
    h.clock.advance(minutes=15)
    result = await h.run()
    assert result.status is RunStatus.OK, result.as_dict()


def ai(h: Harness) -> FakeAI:
    assert isinstance(h.ai, FakeAI)
    return h.ai


async def articles(h: Harness) -> dict[str, Article]:
    async with h.repos() as repos:
        rows = (await repos.session.scalars(sa.select(Article))).all()
    return {a.title_original: a for a in rows}


async def stories(h: Harness) -> list[StoryCluster]:
    async with h.repos() as repos:
        return list((await repos.session.scalars(sa.select(StoryCluster))).all())


def channel_posts(h: Harness) -> list[dict[str, Any]]:
    chat = h.chat.api_value if h.chat else ""
    return [p for p in h.telegram.sent() if p["chat_id"] == chat]


DERBY_A = "Inter beat Milan 3-1 in the Milan derby"
DERBY_B = "Milan lose 3-1 to Inter after a derby to forget"
DERBY_C = "Derby night: Inter see off Milan 3-1 at San Siro"
DERBY_WRONG = "Inter edge Milan 2-1 in a tense derby"


async def test_a_repeat_from_another_source_merges_without_ai(h: Harness) -> None:
    await publish(h, A_URL, item(1, DERBY_A))
    assert ai(h).count("summarize") == 1
    lead = (await articles(h))[DERBY_A]
    assert lead.status == "published" and lead.story_role == "lead"
    assert lead.confidence_score == 69

    # the same news from a site of the same group: merged, still ONE independent source
    await publish(h, C_URL, item(2, DERBY_C))
    # an independent paper: merged too, and the story now has two independent sources
    await publish(h, B_URL, item(3, DERBY_B))
    assert ai(h).count("summarize") == 1  # neither repeat cost an AI call
    found = await articles(h)
    for title in (DERBY_B, DERBY_C):
        assert found[title].status == "merged", found[title].status_reason
        assert found[title].story_id == lead.story_id and found[title].story_role == "support"
    [story] = await stories(h)
    assert story.independent_sources == 2 and story.status == "published"
    assert story.lead_article_id == lead.id and len(story.reports) == 3
    assert [e["kind"] for e in story.timeline][:2] == ["first_report", "published"]
    assert len(channel_posts(h)) == 1  # one post for the story, never three

    # the lead's claim gained evidence from the independent paper
    async with h.repos() as repos:
        claims = (await repos.session.scalars(sa.select(Claim))).all()
        evidence = (await repos.session.scalars(sa.select(Evidence))).all()
    assert len(claims) == 1 and claims[0].story_id == story.id
    assert {e.article_id for e in evidence} >= {lead.id}


async def test_a_different_score_goes_to_a_human_with_both_sides(h: Harness) -> None:
    await publish(h, A_URL, item(1, DERBY_A))
    await publish(h, B_URL, item(2, DERBY_WRONG))
    assert ai(h).count("summarize") == 2  # a different score is never merged blindly
    wrong = (await articles(h))[DERBY_WRONG]
    assert wrong.status == "pending_review" and wrong.review_reason == "contradiction"
    assert wrong.story_role == "contradiction"
    assert (wrong.scores or {})["confidence"]["contradicted"] is True
    [story] = await stories(h)
    assert story.contradictions[0]["field"] == "score"
    assert {story.contradictions[0]["a_value"], story.contradictions[0]["b_value"]} == {
        "3-1",
        "2-1",
    }
    cards = [p for p in h.telegram.sent() if p["chat_id"] == OWNER_ID and "reply_markup" in p]
    assert len(cards) == 1
    text = cards[0]["text"]
    assert "گزارش‌های متفاوت" in text and "Agency A" in text and "Paper B" in text
    assert "هیچ طرفی انتخاب نشده" in text
    assert len(channel_posts(h)) == 1  # only the first report's post


async def test_contradiction_before_the_post_holds_the_lead(h: Harness) -> None:
    h.server.add(A_URL, rss([item(1, DERBY_A)]))
    h.server.add(B_URL, rss([item(2, DERBY_WRONG)]))
    h.clock.advance(minutes=15)
    result = await h.run()
    assert result.status is RunStatus.OK
    found = await articles(h)
    # both reports came in the same batch: neither side is published automatically
    assert found[DERBY_A].status == "pending_review"
    assert found[DERBY_WRONG].status == "pending_review"
    assert channel_posts(h) == []


async def test_official_confirmation_is_an_update_reply(h: Harness) -> None:
    talks = "Chelsea in advanced talks to sign Mbappe from Real Madrid"
    await publish(h, A_URL, item(1, talks))
    rumour = (await articles(h))[talks]
    assert rumour.status == "pending_review"  # a transfer rumour: a human first (spec C9)

    # the owner approves: it is published in the next run
    h.telegram.updates = [
        {
            "update_id": 1,
            "callback_query": {
                "id": "cb1",
                "from": {"id": OWNER_ID, "first_name": "Owner"},
                "data": f"rv:a:{rumour.id}",
            },
        }
    ]
    h.clock.advance(minutes=15)
    await h.run()
    assert (await articles(h))[talks].status == "published"
    [lead_post] = channel_posts(h)
    lead_message = (
        1000 + [p for m, p in h.telegram.calls if m == "sendMessage"].index(lead_post) + 1
    )

    official = "Chelsea officially announce the signing of Mbappe"
    await publish(h, OFF_URL, item(2, official))
    found = (await articles(h))[official]
    assert found.story_role == "update" and found.story_id == rumour.story_id
    assert found.status == "published", found.status_reason
    assert found.confidence_score is not None and found.confidence_score >= 95
    update = channel_posts(h)[-1]
    assert update["text"].startswith("🔁 <b>به‌روزرسانی")
    assert update["reply_parameters"] == {
        "message_id": lead_message,
        "allow_sending_without_reply": True,
    }
    [story] = await stories(h)
    assert story.transfer_level == "official" and story.official_confirmation is True
    assert story.independent_sources == 2 and story.player_key == "mbappe"
    async with h.repos() as repos:
        transfers = (
            await repos.session.scalars(sa.select(TransferRecord).order_by(TransferRecord.id))
        ).all()
    assert [(t.level, t.transfer_type) for t in transfers] == [
        ("strong_report", "advanced_negotiation"),
        ("official", "official_transfer"),
    ]
    assert transfers[1].official_confirmation is True and transfers[0].player_key == "mbappe"


async def test_an_ai_lowered_official_type_is_lowered_too(h: Harness) -> None:
    ai(h).drafts = {
        "reportedly": {
            **OFFICIAL,
            "transfer": {**OFFICIAL["transfer"], "evidence": "$E"},
        }
    }
    title = "Chelsea reportedly signed Mbappe, sources claim"
    await publish(h, A_URL, item(1, title))
    async with h.repos() as repos:
        [record] = (await repos.session.scalars(sa.select(TransferRecord))).all()
    assert record.level != "official" and record.transfer_type != "official_transfer"
    assert (await articles(h))[title].event_type == "transfer_rumor"
