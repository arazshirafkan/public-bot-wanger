"""PostgreSQL-only checks: real concurrency (advisory lock, SKIP LOCKED, unique claims). Run with
WANGER_GAMING_TEST_POSTGRES_URL=postgresql://… (CI uses a postgres service); skipped otherwise."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from wanger_gaming.db.base import Base
from wanger_gaming.db.engine import create_engine
from wanger_gaming.db.repositories import ORIGINAL_LANGUAGE, Repositories
from wanger_gaming.db.tables import Article, PublishedPost
from wanger_gaming.domain.enums import ChannelRole, RunStatus, Stage
from wanger_gaming.serve import Server
from wanger_gaming.services.pipeline import Deps
from wanger_gaming.services.server import read_heartbeat

from .conftest import (
    MIXED_URL,
    NOW,
    FakeClock,
    FakeTelegram,
    FeedServer,
    Harness,
    first_feeds,
    later_items,
    make_config,
    rss,
)

URL = os.environ.get("WANGER_GAMING_TEST_POSTGRES_URL")
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not URL, reason="WANGER_GAMING_TEST_POSTGRES_URL not set"),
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
    h.server.add(MIXED_URL, rss(later_items()))
    h.clock.advance(minutes=15)
    a, b = await asyncio.gather(h.run(), h.run())
    assert {a.status, b.status} == {RunStatus.OK, RunStatus.SKIPPED_LOCKED}
    assert len(h.telegram.sent()) == 4


async def test_pipeline_on_postgres_never_repeats_a_post(pg_harness: Harness) -> None:
    h = pg_harness
    await h.run()
    h.server.add(MIXED_URL, rss(later_items()))
    for _ in range(3):
        h.clock.advance(minutes=15)
        assert (await h.run()).status is RunStatus.OK
    async with h.repos() as repos:
        posts = (await repos.session.scalars(sa.select(PublishedPost))).all()
        dups = await repos.session.scalar(
            sa.select(sa.func.count()).where(Article.status == "duplicate")
        )
    assert len(posts) == len(h.telegram.sent()) == 4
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
                language=ORIGINAL_LANGUAGE,
                run_id=f"run-{i}",
                now=NOW,
                max_attempts=3,
            )
            await session.commit()
            return post is not None

    results = await asyncio.gather(*(claim(i) for i in range(8)))
    assert sum(results) == 1


async def test_the_server_stops_cleanly_in_the_middle_of_its_work(pg_harness: Harness) -> None:
    @asynccontextmanager
    async def factory() -> AsyncIterator[Deps]:
        yield pg_harness.deps()

    for delay in (0.0, 0.005, 0.02, 0.05, 0.1, 0.2):
        server = Server(
            pg_harness.config,
            factory,
            pg_harness.engine,
            clock=pg_harness.clock,
            out=pg_harness.output.append,
            interval_seconds=0.01,
            heartbeat_seconds=0.01,
        )
        task = asyncio.create_task(server.run())
        await asyncio.sleep(delay)
        task.cancel()
        async with asyncio.timeout(15):
            with pytest.raises(asyncio.CancelledError):
                await task
        async with pg_harness.repos() as repos:
            assert await read_heartbeat(repos) is None  # GitHub Actions takes over at once
