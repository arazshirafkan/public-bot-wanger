"""PostgreSQL-only checks: real concurrency (advisory lock, SKIP LOCKED, unique claims). Run with
WANGER_STUDY_TEST_POSTGRES_URL=postgresql://… (CI uses a postgres service); skipped otherwise."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from tests.fake_ai import FakeAI
from wanger_study.core.db_base import Base
from wanger_study.core.db_engine import create_engine
from wanger_study.db.repositories import Repositories
from wanger_study.db.tables import Article, PublishedPost, TelegramUpdate
from wanger_study.domain.enums import ChannelRole, RunStatus, Stage

from .conftest import (
    FULL,
    FUND_URL,
    NOW,
    PUBLISHABLE,
    VISA,
    FakeClock,
    FakeTelegram,
    FeedServer,
    Harness,
    first_feeds,
    later_items,
    make_config,
    rss,
)

URL = os.environ.get("WANGER_STUDY_TEST_POSTGRES_URL")
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not URL, reason="WANGER_STUDY_TEST_POSTGRES_URL not set"),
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
    h.server.add(FUND_URL, rss(later_items()))
    h.clock.advance(minutes=15)
    a, b = await asyncio.gather(h.run(), h.run())
    assert {a.status, b.status} == {RunStatus.OK, RunStatus.SKIPPED_LOCKED}
    assert len(h.telegram.sent()) == PUBLISHABLE


async def test_pipeline_on_postgres_never_repeats_a_post(pg_harness: Harness) -> None:
    h = pg_harness
    await h.run()
    h.server.add(FUND_URL, rss(later_items()))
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


async def test_texts_cards_and_approval_on_postgres(pg_harness: Harness) -> None:
    h = pg_harness
    h.ai, h.owner_id, h.admin_ids = FakeAI(), 111, frozenset({111})
    await h.run()
    h.server.add(FUND_URL, rss([i for i in later_items() if i["title"] == VISA]))
    h.telegram.write("hello", 999)
    h.clock.advance(minutes=30)
    assert (await h.run()).errors == []
    assert h.telegram.sent() == []
    (card,) = [p for p in h.telegram.private() if p["chat_id"] == 111]
    approve = card["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    h.telegram.tap(approve, 111)
    h.telegram.tap(approve, 111)
    h.clock.advance(minutes=30)
    assert (await h.run()).errors == []
    assert len(h.telegram.sent()) == 1
    async with h.repos() as repos:
        payloads = (await repos.session.scalars(sa.select(TelegramUpdate.payload))).all()
    assert payloads.count(None) == 1  # the stranger's message is not kept


async def test_a_correction_on_postgres_is_sent_once(pg_harness: Harness) -> None:
    h = pg_harness
    await h.run()
    for day in ("31 January 2027", "15 February 2027", "15 February 2027"):
        item = {"title": FULL, "link": "https://fund.example/x", "desc": f"Deadline: {day}."}
        h.server.add(FUND_URL, rss([item]))
        h.clock.advance(minutes=30)
        assert (await h.run()).errors == []
    assert len(h.telegram.sent()) == 2
    assert h.telegram.sent()[1]["reply_parameters"]["message_id"] == 1001
    async with h.repos() as repos:
        posts = await repos.posts.all()
    assert [(p.revision, p.status) for p in posts] == [(0, "sent"), (1, "sent")]


async def test_users_and_a_broadcast_on_postgres(pg_harness: Harness) -> None:
    h = pg_harness
    h.owner_id, h.admin_ids = 111, frozenset({111})
    await h.run()
    item = {"title": FULL, "link": "https://fund.example/x", "desc": "Deadline: 31 January 2027."}
    h.server.add(FUND_URL, rss([item]))

    async def step(user: int, *, write: str = "", tap: str = "", reply: int | None = None) -> str:
        if write:
            h.telegram.write(write, user, reply)
        else:
            h.telegram.tap(tap, user)
        h.clock.advance(minutes=30)
        assert (await h.run()).errors == []
        payloads = [p for _, p in h.telegram.calls if p.get("chat_id") == user and "text" in p]
        return str(payloads[-1])

    await step(501, write="/start")
    assert "scholarships" in await step(501, write="آلمان")
    async with h.repos() as repos:
        number = (await repos.posts.all())[0].article_id
    await step(501, tap=f"u:add:{number}")
    assert "scholarships" in await step(501, write="/saved")
    await step(111, write="/broadcast", reply=5)
    await step(111, tap="bc:go:1")
    assert [m for m, _ in h.telegram.calls].count("copyMessage") == 1
    assert "حذف شد" in await step(501, tap="u:delyes")
    async with h.repos() as repos:
        assert await repos.users.count() == 0 and await repos.users.all_saved() == []
