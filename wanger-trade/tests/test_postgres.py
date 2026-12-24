"""PostgreSQL-only checks: real concurrency (advisory lock, SKIP LOCKED, unique claims). Run with
WANGER_TRADE_TEST_POSTGRES_URL=postgresql://… (CI uses a postgres service); skipped otherwise."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from wanger_trade.db.base import Base
from wanger_trade.db.engine import create_engine
from wanger_trade.db.repositories import Repositories
from wanger_trade.db.tables import Article, PublishedPost
from wanger_trade.domain.enums import ArticleStatus, ChannelRole, RunStatus, Stage

from . import test_phase5_pipeline as phase5
from .conftest import (
    HACK,
    MULTI_URL,
    NOW,
    OWNER_ID,
    PUBLISHABLE,
    RETAIL,
    WIRE_URL,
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
from .test_calendar import ICS_URL, MORNING, ics, only_bls
from .test_editions import ENGLISH, RETAIL_FA, with_channels

URL = os.environ.get("WANGER_TRADE_TEST_POSTGRES_URL")
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not URL, reason="WANGER_TRADE_TEST_POSTGRES_URL not set"),
]


@pytest.fixture
async def pg() -> AsyncIterator[AsyncEngine]:
    assert URL is not None
    engine = create_engine(URL)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest.fixture
async def pg_harness(pg: AsyncEngine) -> AsyncIterator[Harness]:
    server = FeedServer()
    first_feeds(server)
    async with server.client() as http:
        yield Harness(
            engine=pg,
            config=make_config(),
            clock=FakeClock(),
            server=server,
            telegram=FakeTelegram(),
            http=http,
        )


async def test_only_one_of_many_concurrent_lock_attempts_wins(pg: AsyncEngine) -> None:
    async def attempt(i: int) -> bool:
        async with AsyncSession(pg) as session:
            ok = await Repositories(session).locks.acquire(
                "pipeline", f"run-{i}", NOW, timedelta(minutes=15)
            )
            await session.commit()
            return ok

    results = await asyncio.gather(*(attempt(i) for i in range(8)))
    assert sum(results) == 1


async def test_concurrent_runs_never_overlap(pg_harness: Harness) -> None:
    h = pg_harness
    assert (await h.run()).status is RunStatus.OK
    h.server.add(MULTI_URL, rss(later_multi_items()))
    h.clock.advance(minutes=15)
    a, b = await asyncio.gather(h.run(), h.run())
    assert {a.status, b.status} == {RunStatus.OK, RunStatus.SKIPPED_LOCKED}
    assert len(h.telegram.sent()) == PUBLISHABLE


async def test_pipeline_on_postgres_never_repeats_a_post(pg_harness: Harness) -> None:
    h = pg_harness
    await h.run()
    h.server.add(MULTI_URL, rss(later_multi_items()))
    for _ in range(3):
        h.clock.advance(minutes=15)
        assert (await h.run()).status is RunStatus.OK
    async with h.repos() as repos:
        posts = (await repos.session.scalars(sa.select(PublishedPost))).all()
        dups = await repos.session.scalar(
            sa.select(sa.func.count()).where(Article.status == "duplicate")
        )
    assert len(posts) == len(h.telegram.sent()) == PUBLISHABLE
    assert {p.status for p in posts} == {"sent"}
    assert dups == 2


async def _articles(h: Harness, n: int) -> list[int]:
    await h.run()  # baseline articles to hang jobs and posts on
    async with h.repos() as repos:
        ids = (await repos.session.scalars(sa.select(Article.id).limit(n))).all()
    assert len(ids) == n
    return list(ids)


async def test_concurrent_job_claims_never_share_a_job(pg_harness: Harness) -> None:
    ids = await _articles(pg_harness, 6)
    async with pg_harness.repos() as repos:
        for article_id in ids:
            await repos.jobs.enqueue(article_id, Stage.PUBLISH, NOW, priority=5)
        await repos.session.commit()

    async def worker(i: int) -> list[int]:
        async with AsyncSession(pg_harness.engine) as session:
            jobs = await Repositories(session).jobs.claim(
                Stage.PUBLISH, f"w{i}", NOW + timedelta(hours=1), timedelta(minutes=5), 2
            )
            taken = [j.id for j in jobs]
            await session.commit()
            return taken

    results = await asyncio.gather(*(worker(i) for i in range(5)))
    taken = [job for result in results for job in result]
    assert len(taken) == len(set(taken)) == 6


async def test_only_one_of_many_concurrent_post_claims_wins(pg_harness: Harness) -> None:
    (article_id,) = await _articles(pg_harness, 1)
    async with pg_harness.repos() as repos:
        channel = await repos.channels.ensure("-1001234567890", ChannelRole.TEST, "test", NOW)
        await repos.session.commit()
        channel_id = channel.id

    async def claim(i: int) -> bool:
        async with AsyncSession(pg_harness.engine) as session:
            post = await Repositories(session).posts.claim(
                article_id=article_id,
                channel_id=channel_id,
                run_id=f"run-{i}",
                now=NOW,
                max_attempts=3,
            )
            await session.commit()
            return post is not None

    results = await asyncio.gather(*(claim(i) for i in range(8)))
    assert sum(results) == 1


async def test_the_ai_and_review_flow_on_postgres(pg_harness: Harness) -> None:
    h = pg_harness
    h.ai, h.owner_id, h.admin_ids = FakeAI(), OWNER_ID, frozenset({OWNER_ID})
    await h.run()
    h.server.add(MULTI_URL, rss(later_multi_items()))
    h.clock.advance(minutes=15)
    assert (await h.run()).status is RunStatus.OK
    async with h.repos() as repos:
        waiting = await repos.articles.by_status(ArticleStatus.PENDING_REVIEW, 50)
        hack = next(a for a in waiting if a.title_original == HACK)
    before = [p for p in h.telegram.sent() if p["chat_id"] != OWNER_ID]
    h.telegram.updates = [
        {
            "update_id": 1,
            "callback_query": {"id": "1", "from": {"id": OWNER_ID}, "data": f"rv:p:{hack.id}"},
        }
    ]
    h.clock.advance(minutes=15)
    assert (await h.run()).status is RunStatus.OK
    async with h.repos() as repos:
        row = await repos.articles.get(hack.id)
    assert row is not None and row.status == "published" and row.approved_by == OWNER_ID
    after = [p for p in h.telegram.sent() if p["chat_id"] != OWNER_ID]
    assert before and len(after) == len(before) + 1


async def test_stories_on_postgres(pg_harness: Harness) -> None:
    """JSONB stories, claims and ON CONFLICT evidence: two outlets, one post."""
    h = pg_harness
    h.ai = FakeAI()
    await h.run()
    for url, title in (
        (WIRE_URL, RETAIL),
        (MULTI_URL, "Retail sales in the US climb 0.6% for November"),
    ):
        link = f"{url.rsplit('/', 1)[0]}/story/{len(title)}"
        h.server.add(url, rss([{"title": title, "link": link}]))
    h.clock.advance(minutes=15)
    await h.run()
    async with h.repos() as repos:
        story = await repos.stories.get(1)
        assert story is not None and story.independent_sources == 2
        claims = await repos.claims.for_story(1)
        assert claims[0].status == "confirmed"
        assert len(await repos.claims.evidence(claims[0].id)) == 2
        assert len(await repos.posts.all()) == 1


async def test_calendar_and_editions_on_postgres(pg_harness: Harness) -> None:
    """Dates, article-less posts and stored translations."""
    h = pg_harness
    h.clock = FakeClock(MORNING)
    h.server.add(ICS_URL, ics("20270113"))
    h.config = with_channels(h.config.model_copy(update={"calendar": only_bls()}), "en", "fa-macro")
    h.ai = FakeAI(drafts={RETAIL: RETAIL_FA}, translations={"English": ENGLISH})
    assert (await h.run()).calendar["post"] == "sent"
    item = {"title": RETAIL, "link": "https://wire.example/s/1", "when": MORNING}
    h.server.add(WIRE_URL, rss([item]))
    h.clock.advance(minutes=15)
    summary = await h.run()
    assert summary.calendar["post"] == "already"
    assert summary.editions["sent"] == {"en": 1, "fa-macro": 1}
    count = len(h.telegram.sent())
    h.clock.advance(minutes=15)
    assert (await h.run()).status is RunStatus.OK
    assert len(h.telegram.sent()) == count == 4
    h.server.add(ICS_URL, ics("20270114"))  # the same rows are replaced
    h.clock.advance(hours=13)
    assert (await h.run()).calendar["read"]["bls"]["ok"]


async def test_phase_5_on_postgres(pg_harness: Harness) -> None:
    h = pg_harness
    h.ai, h.owner_id, h.admin_ids = FakeAI(), OWNER_ID, frozenset({OWNER_ID})
    await h.run()
    for title, draft in phase5.HEADLINES.items():
        phase5.ai(h).drafts[title] = {**draft, "importance": phase5.BIG}
    phase5.news(h, *phase5.HEADLINES, age=1)
    phase5.update(h, "/settings breaking_per_hour 1")
    await phase5.step(h)
    sent = phase5.posts(h)
    assert len(sent) == 3 and sum(p.startswith("🚨") for p in sent) == 1
    for command in ("/stats", "/ai", "/sources", "/trending", "/settings", "/status"):
        assert len(await phase5.ask(h, command)) > 30
    h.clock.current = datetime(2026, 12, 18, 18, 31, tzinfo=UTC)
    states = await asyncio.gather(h.run(), h.run())
    assert "sent" in {s.digests.get("daily") for s in states}
    assert len(phase5.digests(h)) == 1
    async with h.repos() as repos:
        await repos.session.execute(sa.update(Article).values(content_original="the feed's body"))
        await repos.commit()
    h.clock.advance(hours=24 * 31)
    cleaned = (await h.run()).cleaned
    assert len(cleaned) == 4 and all(n > 0 for n in cleaned.values()), cleaned
