"""Shared fixtures. Every test runs on SQLite (in memory); tests that take the ``db`` fixture run
again on PostgreSQL when WANGER_RAPNEWS_TEST_POSTGRES_URL is set (CI sets it). No network, no
real Telegram, no real AI."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

from tests.fakes import FakeClock, FakeTelegram, FakeWeb, NoThrottle, Updates, no_sleep
from wanger_rapnews.ai.provider import AIProvider
from wanger_rapnews.config.loader import load_config
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.db_base import Base
from wanger_rapnews.core.db_engine import create_all
from wanger_rapnews.runtime import Runtime, build
from wanger_rapnews.settings import Settings
from wanger_rapnews.storage import models  # noqa: F401 — registers the tables
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Article, TelegramPost
from wanger_rapnews.workers.worker import WORKER_EXCLUDES

ROOT = Path(__file__).resolve().parents[1]
OWNER = 5557901897  # the owner's id from the spec (only an id: nothing is ever sent to it)
ADMIN2 = 222333444
STRANGER = 999888777
SOURCE_ID = -1001111111111
SOURCE2_ID = -1002222222222
DEST_ID = -1003333333333
PRIVATE_ID = -1004444444444  # a private source channel (no username)

POSTGRES_URL = os.environ.get("WANGER_RAPNEWS_TEST_POSTGRES_URL")
REDIS_URL = os.environ.get("WANGER_RAPNEWS_TEST_REDIS_URL")


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's or CI's real WANGER_RAPNEWS_* values never leak into a test."""
    for key in list(os.environ):
        if key.startswith("WANGER_RAPNEWS_") and not key.startswith("WANGER_RAPNEWS_TEST_"):
            monkeypatch.delenv(key)
    monkeypatch.chdir(ROOT)


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "admin_ids": f"{OWNER},{ADMIN2}",
        "config_dir": ROOT / "config",
        "templates_dir": ROOT / "templates",
        "prompts_dir": ROOT / "prompts",
        "log_format": "text",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


@pytest.fixture(scope="session")
def cfg() -> AppConfig:
    return load_config(ROOT / "config")


async def _sqlite() -> Database:
    database = Database.from_url("sqlite+aiosqlite://")
    await create_all(database.engine)
    return database


async def _postgres() -> Database:
    assert POSTGRES_URL is not None
    database = Database.from_url(POSTGRES_URL)
    async with database.engine.begin() as conn:
        await conn.execute(sa.text("DROP TABLE IF EXISTS alembic_version"))
        await conn.run_sync(Base.metadata.drop_all)
        # the embeddings' ``vector`` type (Phase 3); migration 0004 requires it the same way, so
        # a fresh CI database must not depend on a migration test having run first
        await conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS vector"))
        await conn.run_sync(Base.metadata.create_all)
    return database


@pytest.fixture(
    params=["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)],
)
async def db(request: pytest.FixtureRequest) -> AsyncIterator[Database]:
    if request.param == "postgres" and not POSTGRES_URL:
        pytest.skip("WANGER_RAPNEWS_TEST_POSTGRES_URL is not set")
    database = await (_sqlite() if request.param == "sqlite" else _postgres())
    yield database
    await database.dispose()


@pytest.fixture
async def sqlite_db() -> AsyncIterator[Database]:
    database = await _sqlite()
    yield database
    await database.dispose()


class Harness:
    """The whole bot in memory: FakeTelegram, a fake clock, the real services."""

    def __init__(
        self, rt: Runtime, tg: FakeTelegram, clock: FakeClock, web: FakeWeb | None = None
    ) -> None:
        self.rt = rt
        self.tg = tg
        self.clock = clock
        self.u = Updates()
        #: Phase 2: the public web the collector sees (no network)
        self.web = web or FakeWeb()

    # ---------------------------------------------------------------- driving
    async def deliver(self, *payloads: dict[str, Any]) -> None:
        """As the webhook does: store, then the worker handles it."""
        for payload in payloads:
            await self.rt.webhook.receive(payload)

    async def run(self, *, horizon: float = 5.0, max_cycles: int = 60) -> None:
        """Worker cycles until idle. The clock jumps over waits up to ``horizon`` seconds (the
        album window; a retry when the horizon is larger) — not over longer ones (a pause)."""
        for _ in range(max_cycles):
            await self.rt.worker.cycle()
            async with self.rt.db.tx() as repos:
                pending = await repos.updates.count_pending()
                moments = [
                    m
                    for m in (
                        await repos.posts.next_buffer_due(),
                        await repos.jobs.next_due(exclude=WORKER_EXCLUDES),  # collector's jobs
                    )
                    if m is not None
                ]
            if pending:
                continue
            if not moments:
                return
            soonest = min(moments)
            now = self.clock.now()
            if soonest > now:
                if soonest - now > timedelta(seconds=horizon):
                    return
                self.clock.current = soonest + timedelta(milliseconds=1)
        raise AssertionError("the worker did not become idle")

    async def command(self, user_id: int, text: str, **extra: Any) -> list[str]:
        """Send a private message; returns the texts the bot sent to that user since."""
        before = len(self.tg.sent(user_id))
        await self.deliver(self.u.private(user_id, text, **extra))
        await self.run()
        return [m.get("text", "") for m in self.tg.sent(user_id)[before:]]

    async def click(self, user_id: int, data: str, message: dict[str, Any]) -> list[str]:
        before = len(self.tg.sent(user_id))
        await self.deliver(self.u.callback(user_id, data, message))
        await self.run()
        return [m.get("text", "") for m in self.tg.sent(user_id)[before:]]

    async def setup_channels(self) -> None:
        """@rap_source (public) and @rap_dest registered by the owner."""
        self.tg.add_channel(SOURCE_ID, "rap_source", "Rap Source")
        self.tg.add_channel(DEST_ID, "rap_dest", "Rap Dest")
        replies = await self.command(OWNER, "/addsourcechannel @rap_source")
        assert any("✅" in r for r in replies), replies
        replies = await self.command(OWNER, "/setdestination @rap_dest")
        assert any("✅" in r for r in replies), replies

    def source(self) -> dict[str, Any]:
        return self.tg.chats[SOURCE_ID]

    # ---------------------------------------------------------------- reading state
    async def posts(self) -> list[TelegramPost]:
        async with self.rt.db.tx() as repos:
            rows = await repos.session.scalars(
                sa.select(TelegramPost).order_by(TelegramPost.created_at, TelegramPost.chat_id)
            )
            return list(rows)

    async def post(self, chat_id: int, message_id: int) -> TelegramPost:
        async with self.rt.db.tx() as repos:
            post = await repos.posts.by_message(chat_id, message_id)
        assert post is not None, f"no post for {chat_id}/{message_id}"
        return post

    async def events(self, post: TelegramPost) -> list[str]:
        async with self.rt.db.tx() as repos:
            logs = await repos.logs.for_post(post.id, limit=200)
        return [entry.event for entry in sorted(logs, key=lambda e: e.id)]

    def destination(self) -> list[dict[str, Any]]:
        return self.tg.sent(DEST_ID)

    # ---------------------------------------------------------------- Phase 2: public sources
    async def collect(self) -> dict[str, Any]:
        """One collector cycle (fetch due sources, process their articles), then the worker
        publishes what was approved."""
        result = await self.rt.collector.tick()
        await self.run()
        return result

    async def articles(self) -> list[Article]:
        async with self.rt.db.tx() as repos:
            rows = await repos.session.scalars(
                sa.select(Article).order_by(Article.created_at, Article.title)
            )
            return list(rows)

    async def article_events(self, article: Article) -> list[str]:
        async with self.rt.db.tx() as repos:
            logs = await repos.logs.for_article(article.id)
        return [entry.event for entry in sorted(logs, key=lambda e: e.id)]


def make_harness(
    db: Database,
    cfg: AppConfig,
    *,
    settings: Settings | None = None,
    ai: AIProvider | None = None,
    redis_client: Any = None,
    with_api: bool = True,
    mother_http: Any = None,
) -> Harness:
    """``mother_http`` (Phase 6): the mother bot's HTTP client (a mock transport)."""
    tg = FakeTelegram()
    clock = FakeClock()
    web = FakeWeb()
    rt = build(
        settings or make_settings(),
        cfg,
        db=db,
        api=tg if with_api else None,
        use_telegram=with_api,
        clock=clock,
        ai_provider=ai,
        redis_client=redis_client,
        worker_id="test-worker",
        throttle=NoThrottle(),
        sleep=no_sleep,
        source_http=web.client(),
        resolver=web.resolver(),
        mother_http=mother_http,
    )
    return Harness(rt, tg, clock, web)


@pytest.fixture
async def h(db: Database, cfg: AppConfig) -> AsyncIterator[Harness]:
    harness = make_harness(db, cfg)
    await harness.rt.start()
    yield harness
    await harness.rt.close()


@pytest.fixture
async def ready(h: Harness) -> Harness:
    """A harness with a source and a destination registered."""
    await h.setup_channels()
    return h
