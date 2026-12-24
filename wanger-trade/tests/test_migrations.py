"""Migrations upgrade and downgrade cleanly, and match the ORM models (no drift)."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext

from wanger_trade.db import tables as _tables  # noqa: F401 — registers every table
from wanger_trade.db.base import Base

ROOT = Path(__file__).resolve().parents[1]
PHASE1_TABLES = {
    "sources",
    "source_health",
    "markets",
    "assets",
    "channels",
    "articles",
    "published_posts",
    "processing_jobs",
    "system_logs",
    "settings",
}
PHASE2_TABLES = {
    "ai_runs",
    "summaries",
    "review_requests",
    "name_glossary",
    "telegram_updates",
}
PHASE3_TABLES = {"story_clusters", "claims", "evidence"}
PHASE4_TABLES = {"calendar_events"}
PHASE5_TABLES = {"trending_topics"}
TABLES = PHASE1_TABLES | PHASE2_TABLES | PHASE3_TABLES | PHASE4_TABLES | PHASE5_TABLES


def alembic_config(url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.attributes["database_url"] = url
    cfg.attributes["skip_logging"] = True
    return cfg


def sync_url(url: str) -> str:
    return (
        url.replace("+aiosqlite", "")
        .replace("postgresql://", "postgresql+psycopg://")
        .replace("postgres://", "postgresql+psycopg://")
    )


def tables(url: str) -> set[str]:
    engine = sa.create_engine(sync_url(url))
    try:
        return set(sa.inspect(engine).get_table_names()) - {"alembic_version"}
    finally:
        engine.dispose()


def drift(url: str) -> list[object]:
    engine = sa.create_engine(sync_url(url))
    try:
        with engine.connect() as conn:
            ctx = MigrationContext.configure(conn, opts={"compare_type": True})
            return list(compare_metadata(ctx, Base.metadata))
    finally:
        engine.dispose()


def roundtrip(url: str) -> None:
    cfg = alembic_config(url)
    command.downgrade(cfg, "base")  # a clean start even after an interrupted earlier run
    command.upgrade(cfg, "head")
    assert tables(url) == TABLES
    assert drift(url) == []
    command.downgrade(cfg, "base")
    assert tables(url) == set()
    command.upgrade(cfg, "head")  # and up again: downgrade left nothing behind
    assert tables(url) == TABLES
    command.downgrade(cfg, "base")


def test_metadata_has_only_known_tables() -> None:
    assert set(Base.metadata.tables) == TABLES


def test_sqlite_upgrade_downgrade(tmp_path: Path) -> None:
    roundtrip(f"sqlite+aiosqlite:///{tmp_path / 'm.db'}")


def test_phase_1_items_survive_the_upgrade_and_the_way_back(tmp_path: Path) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'm.db'}"
    cfg = alembic_config(url)
    command.upgrade(cfg, "0001")
    engine = sa.create_engine(sync_url(url))
    old = sa.Table("articles", sa.MetaData(), autoload_with=engine)
    sources = sa.Table("sources", sa.MetaData(), autoload_with=engine)
    jobs = sa.Table("processing_jobs", sa.MetaData(), autoload_with=engine)

    def fill(table: sa.Table, **values: object) -> dict[str, object]:
        for column in table.columns:
            if column.name in values or column.nullable or column.server_default is not None:
                continue
            if column.name == "id" and isinstance(column.type, sa.Integer):
                continue
            kind = column.type
            if isinstance(kind, sa.DateTime):
                values[column.name] = datetime(2026, 12, 20, tzinfo=UTC)
            elif isinstance(kind, sa.JSON):
                values[column.name] = []
            elif isinstance(kind, sa.Integer):
                values[column.name] = 1
            elif isinstance(kind, sa.Boolean):
                values[column.name] = False
            else:
                values[column.name] = f"{column.name}-{values.get('id', 1)}"
        return values

    states = {1: "queued", 2: "held", 3: "published"}

    def status() -> dict[int, str]:
        with engine.connect() as conn:
            return {
                r.id: r.status for r in conn.execute(sa.text("SELECT id, status FROM articles"))
            }

    with engine.begin() as conn:
        conn.execute(sources.insert().values(**fill(sources, id="s")))
        for number, state in states.items():
            conn.execute(old.insert().values(**fill(old, id=number, source_id="s", status=state)))
        conn.execute(
            jobs.insert().values(**fill(jobs, article_id=1, stage="publish", status="pending"))
        )
    command.upgrade(cfg, "head")
    assert status() == {1: "new", 2: "held", 3: "published"}
    with engine.begin() as conn:
        assert conn.scalar(sa.text("SELECT count(*) FROM processing_jobs")) == 0
        conn.execute(sa.text("UPDATE articles SET status = 'pending_review' WHERE id = 1"))
        conn.execute(sa.text("UPDATE articles SET status = 'merged' WHERE id = 3"))
    command.downgrade(cfg, "0001")
    assert status() == {1: "held", 2: "held", 3: "duplicate"}  # never back to "queued"
    engine.dispose()


@pytest.mark.postgres
def test_postgres_upgrade_downgrade() -> None:
    url = os.environ.get("WANGER_TRADE_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("WANGER_TRADE_TEST_POSTGRES_URL not set")
    roundtrip(url)
