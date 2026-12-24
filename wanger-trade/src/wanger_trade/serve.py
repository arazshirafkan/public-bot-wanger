"""The always-on server: ``python -m wanger_trade serve`` (deploy/, ADR-T08).

Loops in one process, for a small free VM (the same design as Wanger News):
- **scheduler** — a full run every ``worker.interval_seconds`` (60 s); feeds
  keep their own per-source intervals;
- **heartbeat** — ``settings["server.heartbeat"]`` every ``worker.heartbeat_seconds``. While it
  is fresh, scheduled GitHub Actions runs stand by; when the server stops or dies they take
  over, so the bot keeps working and Telegram is never read twice (the run lock as well);
- **dashboard** — the read-only page and API (``api/app.py``), only with
  WANGER_TRADE_DASHBOARD_TOKEN.

Buttons and commands are read by every run.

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

from wanger_trade import __version__
from wanger_trade.config.models import AppConfig
from wanger_trade.db.engine import create_engine
from wanger_trade.db.repositories import Repositories
from wanger_trade.domain.server import Heartbeat
from wanger_trade.ports import Clock, SystemClock
from wanger_trade.runtime import SetupError, build
from wanger_trade.services.pipeline import Deps, Pipeline, RunOptions
from wanger_trade.services.publish import PublishSetupError
from wanger_trade.services.server import HEARTBEAT_KEY, write_heartbeat
from wanger_trade.settings import Settings

log = logging.getLogger("wanger_trade.serve")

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
        dashboard_token: SecretStr | None = None,
    ) -> None:
        worker = config.pipeline.worker
        self._config = config
        self._factory = factory
        self._database = database
        self._clock = clock or SystemClock()
        self._out = out
        self._token = dashboard_token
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
        if (dashboard := self._dashboard(engine)) is not None:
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
            self._out("ℹ dashboard off (set WANGER_TRADE_DASHBOARD_TOKEN to serve it)")
            return None
        try:
            import uvicorn

            from wanger_trade.api.app import create_app
        except ImportError:
            self._out("ℹ dashboard off: install the [api] extra (fastapi, uvicorn)")
            return None
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(self._config, engine, self._token, self._clock),
                host=worker.dashboard_host,
                port=worker.dashboard_port,
                log_level="warning",
                access_log=False,
                lifespan="off",
            )
        )
        self._out(f"✔ dashboard on port {worker.dashboard_port}")
        return self._serve_dashboard(server)

    @staticmethod
    async def _serve_dashboard(server: Any) -> None:
        """A dashboard that cannot start (the port is taken) must never stop the news."""
        try:
            await server.serve()
        except SystemExit:
            log.error("dashboard_failed")
        await asyncio.Event().wait()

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
