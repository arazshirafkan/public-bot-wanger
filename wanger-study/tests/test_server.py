"""The always-on server: heartbeat, standby of scheduled runs, `serve`, `health`."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from wanger_study import cli
from wanger_study.core.heartbeat import Heartbeat
from wanger_study.domain.enums import RunStatus
from wanger_study.serve import Server
from wanger_study.services.pipeline import Deps
from wanger_study.services.server import read_heartbeat, write_heartbeat

from .conftest import NOW, Harness


async def beat(h: Harness) -> None:
    async with h.repos() as repos:
        await write_heartbeat(repos, Heartbeat(at=h.clock.now(), host="vm", version="x"))


async def test_scheduled_runs_stand_by_while_the_server_is_alive(harness: Harness) -> None:
    await beat(harness)
    assert (await harness.run(trigger="cron")).status is RunStatus.STANDBY
    assert harness.server.requests == []
    assert (await harness.run(trigger="manual")).status is RunStatus.OK
    harness.clock.advance(minutes=21)  # the server died: Actions takes over
    assert (await harness.run(trigger="cron")).status is RunStatus.OK


async def test_serve_runs_beats_and_clears_the_heartbeat(harness: Harness) -> None:
    @asynccontextmanager
    async def factory() -> AsyncIterator[Deps]:
        yield harness.deps()

    server = Server(
        harness.config,
        factory,
        harness.engine,
        clock=harness.clock,
        out=harness.output.append,
        interval_seconds=0.01,
        heartbeat_seconds=60,
    )
    task = asyncio.create_task(server.run())
    async with asyncio.timeout(10):
        while server.runs < 2:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await harness.run(trigger="cron")).status is RunStatus.OK  # stopped: no standby


async def test_a_heartbeat_survives_the_round_trip(harness: Harness) -> None:
    await beat(harness)
    async with harness.repos() as repos:
        found = await read_heartbeat(repos)
    assert found is not None and found.at == NOW and found.host == "vm"


def test_cli_health_and_setup_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(Path(__file__).resolve().parents[1])
    monkeypatch.setenv("WANGER_STUDY_DATABASE_URL", "")
    assert cli.main(["serve"]) == 1 and cli.main(["health"]) == 1
    monkeypatch.setenv("WANGER_STUDY_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'health.db'}")
    assert cli.main(["serve"]) == 1  # not migrated
    assert cli.main(["migrate"]) == 0 and cli.main(["seed"]) == 0
    assert cli.main(["db-check"]) == 0
    assert cli.main(["health"]) == 1  # no server
    assert "27 taxonomy terms" in capsys.readouterr().out
