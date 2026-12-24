"""The always-on server: heartbeat, stand-by of scheduled runs, the ``serve`` loops."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import SecretStr

from wanger_gaming.db.engine import create_all, create_engine
from wanger_gaming.domain.enums import RunStatus
from wanger_gaming.domain.server import Heartbeat, alive
from wanger_gaming.serve import Server
from wanger_gaming.services.pipeline import Deps
from wanger_gaming.services.server import read_heartbeat, write_heartbeat

from .conftest import NOW, Harness


def test_heartbeat_age() -> None:
    beat = Heartbeat(at=NOW)
    assert alive(beat, NOW + timedelta(minutes=4), 5)
    assert not alive(beat, NOW + timedelta(minutes=5), 5)
    assert not alive(None, NOW, 5)
    assert Heartbeat.from_value({"at": NOW.isoformat(), "stopped": True}) is None
    assert Heartbeat.from_value({"at": "nonsense"}) is None


@pytest.mark.parametrize(
    ("trigger", "status"),
    [
        ("cron", RunStatus.STANDBY),
        ("schedule", RunStatus.STANDBY),
        ("manual", RunStatus.OK),
        ("server", RunStatus.OK),
    ],
)
async def test_scheduled_runs_stand_by_while_the_server_is_alive(
    harness: Harness, trigger: str, status: RunStatus
) -> None:
    async with harness.repos() as repos:
        await write_heartbeat(repos, Heartbeat(at=NOW))
    assert (await harness.run(trigger=trigger)).status is status
    harness.clock.advance(minutes=6)  # the server died: the schedule takes over
    assert (await harness.run(trigger=trigger)).status is RunStatus.OK


async def test_serve_runs_beats_and_clears_the_heartbeat_when_stopped(
    harness: Harness, tmp_path: Path
) -> None:
    # the two loops use their own connections: a file database, not the shared in-memory one
    harness.engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'serve.db'}")
    await create_all(harness.engine)
    calls = 0

    @asynccontextmanager
    async def factory() -> AsyncIterator[Deps]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("one crashed iteration never stops the server")
        yield harness.deps()

    server = Server(
        harness.config,
        factory,
        harness.engine,
        clock=harness.clock,
        out=harness.output.append,
        interval_seconds=2,
        heartbeat_seconds=60,
    )
    task = asyncio.create_task(server.run())
    async with asyncio.timeout(20):
        while server.runs < 1:  # noqa: ASYNC110 — a counter of the code under test
            await asyncio.sleep(0.01)
    async with harness.repos() as repos:
        assert alive(await read_heartbeat(repos), harness.clock.now(), 5)
    # Both loops are asleep now. Cancelling in the middle of a query can hang aiosqlite's close for
    # ever; tests/test_postgres.py checks that case with the driver the server really uses.
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with harness.repos() as repos:
        assert await read_heartbeat(repos) is None
    await harness.engine.dispose()


async def test_the_dashboard_is_optional_and_never_stops_the_server(harness: Harness) -> None:
    def dashboard(token: str | None) -> object:
        secret = SecretStr(token) if token else None
        server = Server(
            harness.config,
            lambda: None,  # type: ignore[arg-type, return-value]
            harness.engine,
            clock=harness.clock,
            out=harness.output.append,
            dashboard_token=secret,
        )
        return server._dashboard(harness.engine)

    assert dashboard(None) is None and dashboard("short") is None
    assert "dashboard off" in harness.output[-1]
    loop = dashboard("a-long-enough-token")
    assert loop is not None
    loop.close()  # type: ignore[attr-defined]
