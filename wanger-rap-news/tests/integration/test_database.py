"""Migrations on an empty database (acceptance 2) and real concurrency on PostgreSQL: two
processes racing for the same send, job or lock — exactly one wins (claim with RETURNING)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext

from tests.conftest import (
    DEST_ID,
    OWNER,
    POSTGRES_URL,
    ROOT,
    SOURCE_ID,
    make_harness,
    make_settings,
)
from tests.fakes import NoThrottle, no_sleep
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.db_base import Base
from wanger_rapnews.core.db_engine import async_url
from wanger_rapnews.runtime import build
from wanger_rapnews.storage.db import Database
from wanger_rapnews.workers.errors import Deferred

TABLES = {
    "admins", "channels", "source_channel_settings", "destination_settings", "telegram_posts",
    "published_posts", "processing_jobs", "ai_runs", "settings", "system_logs",
    "telegram_updates", "bot_messages", "locks",
}  # fmt: skip


def _alembic(url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["database_url"] = url
    cfg.attributes["skip_logging"] = True
    return cfg


async def _tables(url: str) -> set[str]:
    db = Database.from_url(url)
    try:
        async with db.engine.connect() as conn:
            return set(await conn.run_sync(lambda c: sa.inspect(c).get_table_names()))
    finally:
        await db.dispose()


async def _drift(url: str) -> list[Any]:
    db = Database.from_url(url)
    try:
        async with db.engine.connect() as conn:
            return await conn.run_sync(
                lambda c: compare_metadata(MigrationContext.configure(c), Base.metadata)
            )
    finally:
        await db.dispose()


def _upgrade_downgrade(url: str) -> None:
    cfg = _alembic(url)
    command.upgrade(cfg, "head")


async def _check_migrations(url: str) -> None:
    await asyncio.to_thread(command.upgrade, _alembic(url), "head")
    assert await _tables(url) >= TABLES
    assert await _drift(url) == []  # the migration creates exactly what the models describe
    await asyncio.to_thread(command.downgrade, _alembic(url), "base")
    assert (await _tables(url)) - {"alembic_version"} == set()
    await asyncio.to_thread(command.upgrade, _alembic(url), "head")
    assert await _tables(url) >= TABLES


async def test_migrations_on_an_empty_sqlite_database(tmp_path: Path) -> None:
    await _check_migrations(f"sqlite:///{tmp_path / 'empty.db'}")


@pytest.mark.postgres
async def test_migrations_on_an_empty_postgres_database() -> None:
    if not POSTGRES_URL:
        pytest.skip("WANGER_RAPNEWS_TEST_POSTGRES_URL is not set")
    db = Database.from_url(POSTGRES_URL)
    async with db.engine.begin() as conn:  # empty it: tables of the other tests go
        await conn.run_sync(Base.metadata.drop_all)
        await conn.execute(sa.text("DROP TABLE IF EXISTS alembic_version"))
    await db.dispose()
    await _check_migrations(POSTGRES_URL)
    db = Database.from_url(POSTGRES_URL)
    async with db.engine.connect() as conn:
        extensions = set(
            (await conn.execute(sa.text("SELECT extname FROM pg_extension"))).scalars()
        )
    await db.dispose()
    assert "vector" in extensions  # pgvector from the start (spec §3)


def test_async_url_accepts_what_providers_print() -> None:
    assert async_url("postgres://u:p@h/db").startswith("postgresql+psycopg://")
    assert async_url("postgresql://u:p@h/db?sslmode=require").endswith("sslmode=require")
    assert async_url("sqlite:///x.db") == "sqlite+aiosqlite:///x.db"


# ---------------------------------------------------------------- PostgreSQL concurrency


@pytest.fixture
async def pg() -> Any:
    if not POSTGRES_URL:
        pytest.skip("WANGER_RAPNEWS_TEST_POSTGRES_URL is not set")
    db = Database.from_url(POSTGRES_URL)
    async with db.engine.begin() as conn:
        await conn.execute(sa.text("DROP TABLE IF EXISTS alembic_version"))
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield db
    await db.dispose()


@pytest.mark.postgres
async def test_two_processes_race_for_one_send(pg: Database, cfg: AppConfig) -> None:
    h = make_harness(pg, cfg)
    await h.rt.start()
    await h.setup_channels()
    await h.command(OWNER, "/pause")
    await h.deliver(h.u.post(h.source(), 10, text="یک بار، نه دو بار"))
    await h.run()
    async with h.rt.db.tx() as repos:
        await repos.settings.set("publish.paused", False, h.clock.now())
    post = await h.post(SOURCE_ID, 10)
    # a second process: its own engine (connections), the same database and the same Telegram
    other_db = Database.from_url(POSTGRES_URL or "")
    other = build(make_settings(), cfg, db=other_db, api=h.tg, clock=h.clock,
                  worker_id="other", throttle=NoThrottle(), sleep=no_sleep)  # fmt: skip
    try:
        results = await asyncio.gather(
            *(rt.publisher.publish(post.id, post.content_version) for rt in (h.rt, other) * 3),
            return_exceptions=True,
        )
    finally:
        await other_db.dispose()
    # one call sends; the others find the send recorded ("published" too) or find the claim
    # held and will look again later (the job runner turns Deferred into a later attempt)
    assert "published" in results
    for result in results:
        if isinstance(result, BaseException):
            assert isinstance(result, Deferred) and result.reason == "claim_held"
        else:
            assert result == "published"
    assert len(h.tg.sent(DEST_ID)) == 1
    await h.rt.close()


@pytest.mark.postgres
async def test_one_job_is_claimed_by_one_runner(pg: Database, cfg: AppConfig) -> None:
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    async with pg.tx() as repos:
        for i in range(20):
            await repos.jobs.enqueue(key=f"k{i}", kind="process", post_id=None, now=now,
                                     max_attempts=3)  # fmt: skip
    dbs = [Database.from_url(POSTGRES_URL or "") for _ in range(4)]

    async def claim(db: Database, name: str) -> list[str]:
        async with db.tx() as repos:
            return [j.job_key for j in await repos.jobs.claim_due(now, name, 20)]

    try:
        claimed = await asyncio.gather(*(claim(db, f"w{i}") for i, db in enumerate(dbs)))
    finally:
        for db in dbs:
            await db.dispose()
    keys = [key for batch in claimed for key in batch]
    assert sorted(keys) == sorted(f"k{i}" for i in range(20))  # each exactly once


@pytest.mark.postgres
async def test_a_lease_lock_has_one_holder(pg: Database) -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    dbs = [Database.from_url(POSTGRES_URL or "") for _ in range(5)]

    async def take(db: Database, name: str) -> bool:
        async with db.tx() as repos:
            return await repos.locks.acquire("inbox", name, now, timedelta(seconds=60))

    try:
        won = await asyncio.gather(*(take(db, f"p{i}") for i, db in enumerate(dbs)))
    finally:
        for db in dbs:
            await db.dispose()
    assert won.count(True) == 1
