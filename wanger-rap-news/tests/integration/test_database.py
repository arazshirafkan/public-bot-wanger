"""Migrations on an empty database (acceptance 2), on a database Phase 1 filled, and real
concurrency on PostgreSQL: two processes racing for the same send, job or lock — exactly one
wins (claim with RETURNING)."""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import UTC, datetime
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
from wanger_rapnews.storage.models import SourceChannelSettings, TelegramPost
from wanger_rapnews.workers.errors import Deferred

TABLES = {
    "admins", "channels", "source_channel_settings", "destination_settings", "telegram_posts",
    "published_posts", "processing_jobs", "ai_runs", "settings", "system_logs",
    "telegram_updates", "bot_messages", "locks",
    "corrections",  # Phase 5 (D-43)
    "routes",  # Phase 6 (D-47)
    "route_copies",  # Phase 6 (D-47, D-48)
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


def _values(sql: str) -> set[str]:
    return set(re.findall(r"'([^']*)'", sql))


async def _checks(url: str) -> dict[tuple[str, str], set[str]]:
    """Every CHECK constraint of the database: (table, name) → its quoted values."""
    db = Database.from_url(url)

    def read(conn: sa.Connection) -> dict[tuple[str, str], set[str]]:
        inspector = sa.inspect(conn)
        return {
            (table, str(check["name"])): _values(check["sqltext"])
            for table in inspector.get_table_names()
            for check in inspector.get_check_constraints(table)
        }

    try:
        async with db.engine.connect() as conn:
            return await conn.run_sync(read)
    finally:
        await db.dispose()


def _model_checks() -> dict[tuple[str, str], set[str]]:
    out: dict[tuple[str, str], set[str]] = {}
    for table in Base.metadata.sorted_tables:
        for constraint in table.constraints:
            if isinstance(constraint, sa.CheckConstraint):
                # the metadata's naming convention already made the full name
                out[(table.name, str(constraint.name))] = _values(str(constraint.sqltext))
    return out


async def _check_constraints_match(url: str) -> None:
    # alembic's drift check ignores CHECK constraints, and the other tests build their tables
    # from the models: a status the code writes but a migration forbids would fail only here.
    assert await _checks(url) == _model_checks()


def _fill_phase_1(conn: sa.Connection, post_id: uuid.UUID, now: datetime) -> None:
    """Rows as Phase 1 wrote them (revision 0001): a source, a destination, a post, its send
    and its job."""
    meta = sa.MetaData()
    names = ["channels", "source_channel_settings", "destination_settings", "telegram_posts"]
    meta.reflect(conn, only=[*names, "published_posts", "processing_jobs"])
    t = meta.tables
    pid: Any = post_id if conn.dialect.name == "postgresql" else post_id.hex
    source = conn.execute(
        t["channels"].insert().values(chat_id=-1001, role="source", active=True)
    ).inserted_primary_key[0]
    destination = conn.execute(
        t["channels"].insert().values(chat_id=-1002, role="destination", active=True)
    ).inserted_primary_key[0]
    conn.execute(
        t["source_channel_settings"].insert().values(
            channel_id=source, mode="copy", preserve_media=True, add_source_link=True,
            add_destination_link=True, require_review=False,
            edit_behavior="update_destination", priority=50,
        )
    )  # fmt: skip
    conn.execute(
        t["destination_settings"].insert().values(
            channel_id=destination, default_mode="copy", default_language="fa",
            auto_publish=True, minimum_confidence=0, minimum_importance=0, cta_text="CTA",
            caption_overflow="separate_text", edit_fallback="log", mirror_deletes=False,
        )
    )  # fmt: skip
    conn.execute(
        t["telegram_posts"].insert().values(
            id=pid, chat_id=-1001, source_message_id=7, text="خبر فاز ۱", entities=[],
            media=[], date=now, processing_status="published", created_at=now, updated_at=now,
        )
    )  # fmt: skip
    conn.execute(
        t["published_posts"].insert().values(
            idempotency_key="post:phase-1", kind="post", telegram_post_id=pid,
            destination_chat_id=-1002, destination_message_ids=[11], status="sent",
            attempts=1, claimed_at=now, created_at=now, updated_at=now,
        )
    )  # fmt: skip
    conn.execute(
        t["processing_jobs"].insert().values(
            job_key="publish:phase-1", kind="publish", telegram_post_id=pid, status="done",
            max_attempts=8, run_after=now, created_at=now, updated_at=now,
        )
    )  # fmt: skip


async def _count(url: str, table: str) -> int:
    db = Database.from_url(url)
    try:
        async with db.engine.connect() as conn:
            return int((await conn.execute(sa.text(f"SELECT COUNT(*) FROM {table}"))).scalar_one())
    finally:
        await db.dispose()


async def _check_phase_1_rows_survive(url: str) -> None:
    """A database Phase 1 filled keeps every row through the Phase 2 migrations: the new
    columns get their defaults (Persian scene, medium reliability); the downgrade back to
    Phase 1 keeps the Phase 1 rows."""
    await asyncio.to_thread(command.upgrade, _alembic(url), "0001")
    post_id, now = uuid.uuid4(), datetime(2026, 12, 1, 12, tzinfo=UTC)
    db = Database.from_url(url)
    async with db.engine.begin() as conn:
        await conn.run_sync(_fill_phase_1, post_id, now)
    await db.dispose()

    await asyncio.to_thread(command.upgrade, _alembic(url), "head")
    assert await _drift(url) == []
    await _check_constraints_match(url)
    db = Database.from_url(url)
    async with db.tx() as repos:  # the Phase 2 code reads what Phase 1 wrote
        post = await repos.session.get(TelegramPost, post_id)
        assert post is not None and post.scene == "fa" and post.text == "خبر فاز ۱"
        (settings,) = (await repos.session.execute(sa.select(SourceChannelSettings))).scalars()
        assert (settings.scene, settings.reliability, settings.priority) == ("fa", "medium", 50)
        ((destination, chosen),) = await repos.channels.active_destinations()
        assert destination.chat_id == -1002
        assert chosen is not None and chosen.default_language == "fa"
    await db.dispose()
    for table in ("published_posts", "processing_jobs", "telegram_posts", "channels"):
        assert await _count(url, table) == (2 if table == "channels" else 1), table

    await asyncio.to_thread(command.downgrade, _alembic(url), "0001")
    assert "articles" not in await _tables(url)
    for table in ("published_posts", "processing_jobs", "telegram_posts", "channels"):
        assert await _count(url, table) == (2 if table == "channels" else 1), table


async def test_migrations_on_an_empty_sqlite_database(tmp_path: Path) -> None:
    await _check_migrations(f"sqlite:///{tmp_path / 'empty.db'}")
    await _check_constraints_match(f"sqlite:///{tmp_path / 'empty.db'}")


async def test_phase_1_rows_survive_the_phase_2_migrations_on_sqlite(tmp_path: Path) -> None:
    await _check_phase_1_rows_survive(f"sqlite:///{tmp_path / 'phase1.db'}")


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
    await _check_constraints_match(POSTGRES_URL)


@pytest.mark.postgres
async def test_phase_1_rows_survive_the_phase_2_migrations_on_postgres() -> None:
    if not POSTGRES_URL:
        pytest.skip("WANGER_RAPNEWS_TEST_POSTGRES_URL is not set")
    db = Database.from_url(POSTGRES_URL)
    async with db.engine.begin() as conn:  # empty it: tables of the other tests go
        await conn.run_sync(Base.metadata.drop_all)
        await conn.execute(sa.text("DROP TABLE IF EXISTS alembic_version"))
    await db.dispose()
    await _check_phase_1_rows_survive(POSTGRES_URL)


def _fill_terms(conn: sa.Connection, now: datetime) -> None:
    """A term as Phase 6 wrote it (revision 0007): one per key, no language."""
    meta = sa.MetaData()
    meta.reflect(conn, only=["terminology"])
    conn.execute(
        meta.tables["terminology"]
        .insert()
        .values(
            term="Diss Track",
            term_key="diss track",
            fa="دیس ترک",
            note=None,
            active=True,
            updated_by=OWNER,
            created_at=now,
            updated_at=now,
        )
    )


async def _check_terms_get_a_language(url: str) -> None:
    """D-62 (0008): a Phase 6 term becomes a Persian term; then the same term has a Russian
    form beside it; the downgrade keeps the Persian terms only."""
    await asyncio.to_thread(command.upgrade, _alembic(url), "0007")
    now = datetime(2026, 12, 1, 12, tzinfo=UTC)
    db = Database.from_url(url)
    async with db.engine.begin() as conn:
        await conn.run_sync(_fill_terms, now)
    await db.dispose()

    await asyncio.to_thread(command.upgrade, _alembic(url), "head")
    assert await _drift(url) == []
    db = Database.from_url(url)
    form = {"term": "Diss Track", "term_key": "diss track", "note": None, "active": True}
    async with db.tx() as repos:
        (old,) = await repos.terms.all()
        assert (old.language, old.term, old.fa) == ("fa", "Diss Track", "دیس ترک")
        await repos.terms.upsert(**form, fa="дисс-трек", by=OWNER, now=now, language="ru")
    async with db.tx() as repos:
        rows = [(t.language, t.fa) for t in await repos.terms.all()]
        assert rows == [("fa", "دیس ترک"), ("ru", "дисс-трек")]
        await repos.terms.upsert(**form, fa="дисс", by=OWNER, now=now, language="ru")
    async with db.tx() as repos:  # the Russian row changed, the Persian one did not
        rows = [(t.language, t.fa) for t in await repos.terms.all()]
        assert rows == [("fa", "دیس ترک"), ("ru", "дисс")]
        assert [t.fa for t in await repos.terms.all("ru")] == ["дисс"]
        persian = await repos.terms.get("diss track")
        assert persian is not None and persian.fa == "دیس ترک"
    await db.dispose()

    await asyncio.to_thread(command.downgrade, _alembic(url), "0007")
    assert await _count(url, "terminology") == 1


async def test_terms_get_a_language_on_sqlite(tmp_path: Path) -> None:
    await _check_terms_get_a_language(f"sqlite:///{tmp_path / 'terms.db'}")


@pytest.mark.postgres
async def test_terms_get_a_language_on_postgres() -> None:
    if not POSTGRES_URL:
        pytest.skip("WANGER_RAPNEWS_TEST_POSTGRES_URL is not set")
    db = Database.from_url(POSTGRES_URL)
    async with db.engine.begin() as conn:  # empty it: tables of the other tests go
        await conn.run_sync(Base.metadata.drop_all)
        await conn.execute(sa.text("DROP TABLE IF EXISTS alembic_version"))
    await db.dispose()
    await _check_terms_get_a_language(POSTGRES_URL)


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
