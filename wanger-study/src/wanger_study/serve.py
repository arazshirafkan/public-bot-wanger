"""The always-on server: ``python -m wanger_study serve`` (deploy/, ADR-S03).

Loops in one process, for a small free VM (the same design as Wanger News):
- **scheduler** — a full run every ``worker.interval_seconds`` (15 minutes); feeds
  keep their own per-source intervals;
- **heartbeat** — ``settings["server.heartbeat"]`` every ``worker.heartbeat_seconds``. While it
  is fresh, scheduled GitHub Actions runs stand by; when the server stops or dies they take
  over, so the bot keeps working and Telegram is never read twice (the run lock as well);
- **listen** — long polling between the runs, so users and the owner are answered at once
  (``worker.listen``); without a server everything is read at the start of each run.

A crash inside one iteration is logged and retried; a stop (SIGTERM from Docker) clears the
heartbeat so Actions takes over at once.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from wanger_study import __version__
from wanger_study.config.models import AppConfig
from wanger_study.core.db_engine import create_engine
from wanger_study.core.heartbeat import Heartbeat
from wanger_study.db.repositories import Repositories
from wanger_study.ports import Clock, SystemClock
from wanger_study.runtime import SetupError, build
from wanger_study.services.pipeline import Deps, Pipeline, RunOptions
from wanger_study.services.publish import PublishSetupError
from wanger_study.services.server import HEARTBEAT_KEY, write_heartbeat
from wanger_study.settings import Settings

log = logging.getLogger("wanger_study.serve")

#: then fresh adapters
LISTEN_SECONDS = 1800

DepsFactory = Callable[[], AbstractAsyncContextManager[Deps]]


class Server:
    def __init__(
        self,
        config: AppConfig,
        factory: DepsFactory,
        database: str | AsyncEngine,  # the URL, or an engine (tests)
        *,
        clock: Clock | None = None,
        out: Callable[[str], None] = print,
        interval_seconds: float | None = None,
        heartbeat_seconds: float | None = None,
    ) -> None:
        worker = config.pipeline.worker
        self._config = config
        self._factory = factory
        self._database = database
        self._clock = clock or SystemClock()
        self._out = out
        self._interval = interval_seconds or worker.interval_seconds
        self._heartbeat = heartbeat_seconds or worker.heartbeat_seconds
        self._host = socket.gethostname()[:64]
        self._started: datetime | None = None
        self.runs = 0
        #: a run of this process, or an admin's decision, is at work
        self._busy = asyncio.Lock()

    async def run(self) -> None:
        """Until cancelled. A loop that stops unexpectedly stops the server (Docker restarts)."""
        self._started = self._clock.now()
        own = isinstance(self._database, str)
        engine = (
            create_engine(self._database) if isinstance(self._database, str) else self._database
        )
        loops: list[Coroutine[Any, Any, None]] = [
            self._heartbeat_loop(engine),
            self._scheduler_loop(),
        ]
        if self._config.pipeline.worker.listen:
            loops.append(self._listen_loop())
        try:
            await asyncio.gather(*loops)
        finally:
            try:
                await asyncio.shield(asyncio.wait_for(self._clear_heartbeat(engine), 10))
            except Exception:  # stopping must not hang on a dead database
                log.warning("heartbeat_not_cleared")
            if own:
                await engine.dispose()

    async def _heartbeat_loop(self, engine: AsyncEngine) -> None:
        while True:
            try:
                async with AsyncSession(engine) as session:
                    await write_heartbeat(
                        Repositories(session),
                        Heartbeat(
                            at=self._clock.now(),
                            host=self._host,
                            version=__version__,
                            started_at=self._started,
                        ),
                    )
            except Exception:
                log.exception("heartbeat_failed")
            await asyncio.sleep(self._heartbeat)

    async def _scheduler_loop(self) -> None:
        while True:
            started = time.monotonic()
            try:
                async with self._busy, self._factory() as deps:
                    summary = await Pipeline(deps).run_once(RunOptions(trigger="server"))
                self.runs += 1
                self._out(json.dumps(summary.as_dict(), ensure_ascii=False, default=str))
            except (SetupError, PublishSetupError) as exc:
                self._out(f"✖ {exc}")
            except Exception:
                log.exception("server_run_crashed")
            gap = min(5.0, self._interval)  # never a busy loop
            await asyncio.sleep(max(gap, self._interval - (time.monotonic() - started)))

    async def _listen_loop(self) -> None:
        while True:
            try:
                async with self._factory() as deps:
                    await Pipeline(deps).listen(LISTEN_SECONDS, self._busy)
            except (SetupError, PublishSetupError):  # the scheduler's loop says what is wrong
                await asyncio.sleep(60)
            except Exception:
                log.exception("listen_failed")
                await asyncio.sleep(10)

    async def _clear_heartbeat(self, engine: AsyncEngine) -> None:
        async with AsyncSession(engine) as session:
            repos = Repositories(session)
            now = self._clock.now()
            await repos.settings.set(
                HEARTBEAT_KEY, {"at": now.isoformat(), "host": self._host, "stopped": True}, now
            )
            await repos.commit()


def factory_for(settings: Settings, config: AppConfig, out: Callable[[str], None]) -> DepsFactory:
    """Fresh adapters for every run."""

    @asynccontextmanager
    async def make() -> AsyncIterator[Deps]:
        async with build(settings, config, dry_run=False, out=out) as deps:
            yield deps

    return make
