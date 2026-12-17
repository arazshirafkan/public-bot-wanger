"""Phase 7: the always-on server — heartbeat, instant listener, timed runs, and GitHub Actions
standing by while the server is alive (and taking over when it is not)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from wanger_news.config.models import PipelineConfig
from wanger_news.db.engine import create_all, create_engine
from wanger_news.db.repositories import Repositories
from wanger_news.db.tables import PipelineRun
from wanger_news.domain.enums import RunStatus
from wanger_news.domain.server import Heartbeat, alive
from wanger_news.serve import Server
from wanger_news.services.pipeline import Deps, RunOptions
from wanger_news.services.server import (
    HEARTBEAT_KEY,
    INBOX_LOCK,
    read_heartbeat,
    status_line,
    write_heartbeat,
)

from .conftest import OWNER, Harness, Updates


@pytest.fixture
async def engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    """A file database: the server's loops use separate connections at the same time."""
    eng = create_engine(f"sqlite:///{tmp_path / 'server.db'}")
    await create_all(eng)
    yield eng
    await eng.dispose()


async def beat(h: Harness, minutes_ago: float, **extra: Any) -> Heartbeat:
    heartbeat = Heartbeat(at=h.clock.now() - timedelta(minutes=minutes_ago), host="vm-1")
    async with AsyncSession(h.engine) as session:
        repos = Repositories(session)
        if extra:
            await repos.settings.set(HEARTBEAT_KEY, {**heartbeat.as_dict(), **extra}, h.clock.now())
            await repos.commit()
        else:
            await write_heartbeat(repos, heartbeat)
    return heartbeat


def polled(h: Harness) -> list[dict[str, Any]]:
    return [p for m, p in h.telegram.calls if m == "getUpdates"]


async def run_rows(h: Harness) -> list[PipelineRun]:
    return [r[0] for r in await h.rows(sa.select(PipelineRun))]


# ------------------------------------------------------------------ heartbeat (pure)


def test_heartbeat_round_trip_and_freshness(harness: Harness) -> None:
    now = harness.clock.now()
    hb = Heartbeat(at=now - timedelta(minutes=3), host="vm", version="0.7.0", started_at=now)
    assert Heartbeat.from_value(hb.as_dict()) == hb
    assert alive(hb, now, 15) and not alive(hb, now, 2)
    assert not alive(None, now, 15)
    assert Heartbeat.from_value({**hb.as_dict(), "stopped": True}) is None
    assert Heartbeat.from_value({"at": "yesterday"}) is None
    worker = harness.config.pipeline.worker
    assert "سرور همیشه‌روشن (vm)" in status_line(hb, now, worker)
    assert "سرور خاموش است" in status_line(Heartbeat(at=now - timedelta(hours=1)), now, worker)
    assert "GitHub Actions" in status_line(None, now, worker)


def test_the_long_poll_must_fit_in_the_request_timeout(harness: Harness) -> None:
    data = harness.config.pipeline.model_dump()
    data["worker"]["long_poll_seconds"] = 25  # telegram.request_timeout_seconds is 20
    with pytest.raises(ValueError, match="long_poll_seconds"):
        PipelineConfig.model_validate(data)


# ------------------------------------------------------------------ GitHub Actions stand by


async def test_a_scheduled_run_stands_by_while_the_server_is_alive(harness: Harness) -> None:
    await beat(harness, minutes_ago=2)
    summary = await harness.run(trigger="cron")
    assert summary.status is RunStatus.SKIPPED_SERVER
    assert polled(harness) == [] and harness.telegram.channel_posts() == []
    assert await run_rows(harness) == []  # nothing ran, nothing recorded


async def test_a_manual_run_works_but_never_reads_telegram_beside_the_server(
    harness: Harness,
) -> None:
    await beat(harness, minutes_ago=2)
    summary = await harness.run()
    assert summary.status is RunStatus.OK
    assert polled(harness) == []  # the server's listener is the only reader
    assert len(harness.telegram.channel_posts()) > 0  # but publishing works


async def test_actions_take_over_when_the_server_is_down_and_tell_the_owner_once(
    harness: Harness,
) -> None:
    await beat(harness, minutes_ago=40)
    summary = await harness.run(trigger="cron")
    assert summary.status is RunStatus.OK and polled(harness)
    notices = [t for t in harness.telegram.owner_messages() if "سرور همیشه‌روشن جواب نمی‌دهد" in t]
    assert len(notices) == 1 and "۴۰ دقیقه پیش" in notices[0]
    harness.clock.advance(minutes=10)
    await harness.run(trigger="cron")
    notices = [t for t in harness.telegram.owner_messages() if "سرور همیشه‌روشن جواب نمی‌دهد" in t]
    assert len(notices) == 1  # once per outage


async def test_a_server_stopped_on_purpose_is_no_outage(harness: Harness) -> None:
    await beat(harness, minutes_ago=1, stopped=True)
    summary = await harness.run(trigger="cron")
    assert summary.status is RunStatus.OK and polled(harness)
    assert not any("جواب نمی‌دهد" in t for t in harness.telegram.owner_messages())


async def test_the_servers_own_runs_leave_telegram_to_the_listener(harness: Harness) -> None:
    await beat(harness, minutes_ago=0)
    summary = await harness.pipeline().run_once(RunOptions(trigger="server", skip_inbox=True))
    assert summary.status is RunStatus.OK and polled(harness) == []
    assert len(harness.telegram.channel_posts()) > 0


# ------------------------------------------------------------------ the listener


async def test_the_listener_answers_at_once_with_one_long_poll(harness: Harness) -> None:
    updates = Updates()
    harness.telegram.updates = [updates.private("/status")]
    counts = await harness.pipeline().listen_once(15)
    assert counts == {"stored": 1, "command": 1}
    [poll] = polled(harness)
    assert poll["timeout"] == 15
    [reply] = harness.telegram.owner_messages()
    assert reply.startswith("<b>📊 وضعیت</b>") and "GitHub Actions" in reply
    again = await harness.pipeline().listen_once(15)
    assert again == {"stored": 0}  # confirmed updates are not handled twice
    assert harness.telegram.owner_messages() == [reply]


async def test_only_one_listener_reads_telegram(harness: Harness) -> None:
    async with AsyncSession(harness.engine) as session:
        repos = Repositories(session)
        assert await repos.locks.acquire(
            INBOX_LOCK, "other", harness.clock.now(), timedelta(minutes=5)
        )
        await repos.commit()
    assert await harness.pipeline().listen_once(15) == {"locked": 1}
    assert polled(harness) == []


# ------------------------------------------------------------------ the whole server


async def test_the_server_runs_answers_beats_and_clears_its_heartbeat(harness: Harness) -> None:
    updates = Updates()
    harness.telegram.updates = [updates.private("/help")]

    @asynccontextmanager
    async def factory() -> AsyncIterator[Deps]:
        yield harness.pipeline().d

    lines: list[str] = []
    server = Server(
        harness.config,
        factory,
        harness.engine,
        clock=harness.clock,
        out=lines.append,
        interval_seconds=3600,
        heartbeat_seconds=0.2,
        refresh_seconds=0.5,
    )
    task = asyncio.create_task(server.run())
    for _ in range(100):  # up to ~10 s
        await asyncio.sleep(0.1)
        if server.runs >= 1 and server.handled >= 1:
            break
    async with AsyncSession(harness.engine) as session:
        live = await read_heartbeat(Repositories(session))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert server.runs == 1 and server.handled == 1
    assert live is not None and live.version and live.started_at == harness.clock.now()
    assert any(t.startswith("<b>Wanger News") for t in harness.telegram.owner_messages())
    assert any('"status": "ok"' in line for line in lines)  # the timed run's summary
    async with AsyncSession(harness.engine) as session:
        assert await read_heartbeat(Repositories(session)) is None  # stopped on purpose
    assert OWNER in {p.get("chat_id") for _, p in harness.telegram.calls}
