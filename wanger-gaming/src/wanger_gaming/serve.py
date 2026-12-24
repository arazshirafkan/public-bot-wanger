"""The always-on server: ``python -m wanger_gaming serve`` (deploy/, ADR-009).

The loops in one process, for a small free VM (the same design as the other bots):
- **scheduler** — a full run every ``worker.interval_seconds``; feeds keep their own intervals;
- **dashboard** — read-only (``api/app.py``), when WANGER_GAMING_DASHBOARD_TOKEN is set;
- **heartbeat** — ``settings["server.heartbeat"]`` every ``worker.heartbeat_seconds``. While it
  is fresh, scheduled GitHub Actions runs stand by; when the server stops or dies they take over.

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

from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from wanger_gaming import __version__
from wanger_gaming.config.models import AppConfig
from wanger_gaming.db.engine import create_engine
from wanger_gaming.db.repositories import Repositories
from wanger_gaming.domain.server import Heartbeat
from wanger_gaming.ports import Clock, SystemClock
from wanger_gaming.runtime import SetupError, build
from wanger_gaming.services.pipeline import Deps, Pipeline, RunOptions
from wanger_gaming.services.server import HEARTBEAT_KEY, write_heartbeat
from wanger_gaming.services.targets import PublishSetupError
from wanger_gaming.settings import Settings

log = logging.getLogger("wanger_gaming.serve")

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
        dashboard_token: SecretStr | None = None,
        mode: str = "",
        interval_seconds: float | None = None,
        heartbeat_seconds: float | None = None,
    ) -> None:
        worker = config.pipeline.worker
        self._config = config
        self._factory = factory
        self._database = database
        self._clock = clock or SystemClock()
        self._out = out
        self._token = dashboard_token
        self._mode = mode
        self._interval = interval_seconds or worker.interval_seconds
        self._heartbeat = heartbeat_seconds or worker.heartbeat_seconds
        self._host = socket.gethostname()[:64]
        self._started: datetime | None = None
        self.runs = 0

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
        dashboard = self._dashboard(engine)
        if dashboard is not None:
            loops.append(dashboard)
        try:
            await asyncio.gather(*loops)
        finally:
            try:
                await asyncio.shield(asyncio.wait_for(self._clear_heartbeat(engine), 10))
            except Exception:  # stopping must not hang on a dead database
                log.warning("heartbeat_not_cleared")
            if own:
                await engine.dispose()

    def _dashboard(self, engine: AsyncEngine) -> Coroutine[Any, Any, None] | None:
        worker = self._config.pipeline.worker
        if not worker.dashboard or self._token is None:
            self._out("ℹ dashboard off (set WANGER_GAMING_DASHBOARD_TOKEN to serve it)")
            return None
        try:
            import uvicorn

            from wanger_gaming.api.app import create_app

            app = create_app(self._config, engine, self._token, self._clock, self._mode)
        except (ImportError, ValueError) as exc:  # the bot itself must not stop for it
            self._out(f"✖ dashboard off: {exc}")
            return None
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host=worker.dashboard_host,
                port=worker.dashboard_port,
                log_level="warning",
                access_log=False,
                lifespan="off",
            )
        )
        self._out(f"✔ dashboard on port {worker.dashboard_port}")
        return server.serve()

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
                async with self._factory() as deps:
                    summary = await Pipeline(deps).run_once(RunOptions(trigger="server"))
                self.runs += 1
                self._out(json.dumps(summary.as_dict(), ensure_ascii=False, default=str))
            except (SetupError, PublishSetupError) as exc:
                self._out(f"✖ {exc}")
            except Exception:
                log.exception("server_run_crashed")
            gap = min(5.0, self._interval)  # never a busy loop
            await asyncio.sleep(max(gap, self._interval - (time.monotonic() - started)))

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
