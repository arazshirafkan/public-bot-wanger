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
from wanger_gaming.db.tables import Article, CalendarRow, PublishedPost
from wanger_gaming.domain.enums import ChannelRole, RunStatus, Stage
from wanger_gaming.domain.offers import Offer
from wanger_gaming.serve import Server
from wanger_gaming.services.context import RunContext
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
from .fake_ai import FakeAI
from .samples import DRAFT, SOURCE_TITLE, TRANSLATIONS
from .test_multilingual import item, news, queue, with_languages
from .test_review import OWNER, ask, channel
from .test_stories import BODY, DATE, REPEAT, REPEAT_BODY, A, B, C, on, prepare, publish, story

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


async def _with_languages(h: Harness) -> None:
    """Persian, English and Russian on, a scripted AI, one story after the baseline."""
    h.config = make_config(max_posts_per_run=20)
    h.owner_id = OWNER
    h.ai = FakeAI()
    h.ai.drafts["Fable delayed"] = dict(DRAFT)
    h.ai.translations[SOURCE_TITLE] = dict(TRANSLATIONS)
    with_languages(h, "fa", "en", "ru")
    await h.run()


async def test_languages_reviews_and_commands_on_postgres(pg_harness: Harness) -> None:
    h = pg_harness
    await _with_languages(h)
    await news(h)
    assert {s for s, _ in (await queue(h)).values()} == {"sent"} and len(channel(h)) == 3
    assert "تأخیر: ۱۸ فوریهٔ ۲۰۲۷" in await ask(h, "/game fable")
    assert "<b>Fable</b>" in await ask(h, "/releases")
    for command in (
        "/languages",
        "/status",
        "/pending",
        "/stats",
        "/ai",
        "/sources",
        "/names",
        "/stories",
        "/story 1",
    ):
        assert len(await ask(h, command)) > 20
    layoffs = {"title": "Fable studio lays off 50 people", "link": "https://mixed.example/n/10"}
    await news(h, layoffs, url=MIXED_URL)
    waiting = await item(h, layoffs["title"])
    assert waiting.status == "pending_review"
    assert "رد شد" in await ask(h, f"/reject {waiting.id}")
    h.clock.advance(days=40)
    assert (await h.run()).status is RunStatus.OK  # the retention queries


async def test_two_senders_at_once_send_each_language_once(pg_harness: Harness) -> None:
    """Even without the run lock: the unique claim in published_posts decides."""
    h = pg_harness
    await _with_languages(h)
    h.config = h.config.with_publish(max_posts_per_run=0)
    await news(h)
    assert {s for s, _ in (await queue(h)).values()} == {"ready"}
    h.config = h.config.with_publish(max_posts_per_run=20)

    async def sender(n: int) -> None:
        pipeline = h.pipeline()
        ctx = RunContext(f"run-{n}", h.config, h.clock, dry_run=False)
        async with h.repos() as repos:
            await pipeline.delivery.run(repos, ctx, pipeline.deps.target, ["fa", "en", "ru"])

    await asyncio.gather(*(sender(n) for n in range(4)))
    assert len(channel(h)) == 3
    assert {s for s, _ in (await queue(h)).values()} == {"sent"}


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


async def test_stories_on_postgres(pg_harness: Harness) -> None:
    h = pg_harness
    await prepare(h)
    lead = await publish(h, A, DATE, BODY, **story(DATE, BODY, release=on(2, 18, BODY)))
    repeat = await publish(h, B, REPEAT, REPEAT_BODY)
    assert (lead.status, repeat.status) == ("published", "merged")
    title = "Fable delayed to May 6, 2027"
    body = "Playground Games has delayed the PC and PS5 game Fable to May 6, 2027."
    later = story(title, body, event_type="delay", release=on(5, 6, body))
    assert (await publish(h, C, title, body, **later)).story_role == "update"
    assert "قبلاً ۱۸ فوریهٔ ۲۰۲۷" in await ask(h, "/game fable")
    for command in ("/stories", f"/story {lead.story_id}", "/releases"):
        assert "Fable" in await ask(h, command)
    assert "جدا شد" in await ask(h, f"/split {repeat.id}")
    h.clock.advance(days=40)
    assert (await h.run()).status is RunStatus.OK


async def test_offers_and_calendar_on_postgres(pg_harness: Harness) -> None:
    h = pg_harness
    now = h.clock.now()
    offer = Offer("x:1", "Fable", "Steam", (), "$5", now, now + timedelta(days=1), "https://a.b/c")
    async with h.repos() as repos:
        for _ in range(2):  # the second time it is only updated
            await repos.offers.store([offer], now)
            await repos.calendar.replace(
                [
                    CalendarRow(
                        game="Fable",
                        game_key="fable",
                        platforms=["PC"],
                        release={"year": 2027, "month": 2, "day": 18},
                        day="2027-02-18",
                        hypes=9,
                        url="https://www.igdb.com/",
                        updated_at=now,
                    )
                ]
            )
            await repos.commit()
        assert [o.game for o in await repos.offers.current(now, now)] == ["Fable"]
        assert len(await repos.calendar.between("2027-02-01", "2027-02-28")) == 1
        assert len(await repos.calendar.like("fab")) == 1
        await repos.offers.delete_before(now + timedelta(days=2))
        assert await repos.offers.current(now, now) == []
