"""The always-on server (Phase 7): ``python -m wanger_news serve``.

Three loops in one process (for a small free VM, ADR-061):
- **listener** — long-polls Telegram and handles every update at once (panel, commands, review
  buttons, source-channel posts), so the owner gets answers in seconds instead of minutes;
- **scheduler** — a full pipeline run every ``worker.interval_seconds`` (feeds, AI, publishing,
  reports), without reading Telegram itself;
- **heartbeat** — writes ``settings["server.heartbeat"]`` every ``worker.heartbeat_seconds``. While
  it is fresh, scheduled GitHub Actions runs stand by; when the server stops or dies they take over
  (``Pipeline.run_once``), so the bot keeps working and Telegram is never read twice.

A crash inside one iteration is logged and retried; a stop (SIGTERM from Docker) clears the
heartbeat so the fallback starts at once.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from wanger_news import __version__
from wanger_news.config.models import AppConfig
from wanger_news.db.engine import create_engine
from wanger_news.db.repositories import Repositories
from wanger_news.domain.server import Heartbeat
from wanger_news.ports import Clock, SystemClock
from wanger_news.runtime import SetupError, build
from wanger_news.services.pipeline import Deps, Pipeline, RunOptions
from wanger_news.services.server import HEARTBEAT_KEY, write_heartbeat
from wanger_news.services.targets import TargetError
from wanger_news.settings import Settings

log = logging.getLogger("wanger_news.serve")

DepsFactory = Callable[[], AbstractAsyncContextManager[Deps]]
MIN_POLL_SECONDS = 1.0  # a long poll that returns at once (no wait) must not spin the CPU
RETRY_SECONDS = 10.0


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
        refresh_seconds: float | None = None,
    ) -> None:
        worker = config.pipeline.worker
        self._config = config
        self._factory = factory
        self._database = database
        self._clock = clock or SystemClock()
        self._out = out
        self._interval = interval_seconds or worker.interval_seconds
        self._heartbeat = heartbeat_seconds or worker.heartbeat_seconds
        self._refresh = refresh_seconds or worker.refresh_minutes * 60
        self._long_poll = worker.long_poll_seconds
        self._host = socket.gethostname()[:64]
        self._started: datetime | None = None
        self.runs = 0
        self.handled = 0

    async def run(self) -> None:
        """Until cancelled. Any loop that stops unexpectedly stops the server (Docker restarts)."""
        self._started = self._clock.now()
        own = isinstance(self._database, str)
        engine = (
            create_engine(self._database) if isinstance(self._database, str) else self._database
        )
        try:
            await asyncio.gather(
                self._heartbeat_loop(engine), self._scheduler_loop(), self._listener_loop()
            )
        finally:
            try:
                await asyncio.shield(asyncio.wait_for(self._clear_heartbeat(engine), 10))
            except Exception:  # stopping must not hang on a dead database
                log.warning("heartbeat_not_cleared")
            if own:
                await engine.dispose()

    # ---------------------------------------------------------------- loops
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
                    summary = await Pipeline(deps).run_once(
                        RunOptions(trigger="server", skip_inbox=True)
                    )
                self.runs += 1
                self._out(json.dumps(summary.as_dict(), ensure_ascii=False))
            except (SetupError, TargetError) as exc:
                self._out(f"✖ {exc}")
            except Exception:
                log.exception("server_run_crashed")
            await asyncio.sleep(max(5.0, self._interval - (time.monotonic() - started)))

    async def _listener_loop(self) -> None:
        while True:
            try:
                async with self._factory() as deps:
                    if deps.bot is None:
                        self._out("ℹ no bot token: the listener is off (runs still work)")
                        await asyncio.sleep(self._refresh)
                        continue
                    pipeline = Pipeline(deps)
                    until = time.monotonic() + self._refresh  # then re-read the panel's settings
                    while time.monotonic() < until:
                        began = time.monotonic()
                        counts = await pipeline.listen_once(self._long_poll)
                        handled = sum(v for k, v in counts.items() if k not in ("stored", "locked"))
                        self.handled += handled
                        if handled:
                            log.info("listener_handled", extra={"counts": counts})
                        if counts.get("locked") or not counts.get("stored"):
                            await asyncio.sleep(
                                max(0.0, MIN_POLL_SECONDS - (time.monotonic() - began))
                                + (RETRY_SECONDS / 2 if counts.get("locked") else 0)
                            )
            except asyncio.CancelledError:
                raise
            except (SetupError, TargetError) as exc:
                self._out(f"✖ listener: {exc}")
                await asyncio.sleep(RETRY_SECONDS * 6)
            except Exception:
                log.exception("listener_crashed")
                await asyncio.sleep(RETRY_SECONDS)

    async def _clear_heartbeat(self, engine: AsyncEngine) -> None:
        async with AsyncSession(engine) as session:
            repos = Repositories(session)
            now = self._clock.now()
            await repos.settings.set(
                HEARTBEAT_KEY, {"at": now.isoformat(), "host": self._host, "stopped": True}, now
            )
            await repos.commit()


def factory_for(settings: Settings, config: AppConfig, out: Callable[[str], None]) -> DepsFactory:
    """Fresh adapters and the panel's current settings for every run / listener cycle."""

    @asynccontextmanager
    async def make() -> AsyncIterator[Deps]:
        async with build(settings, config, dry_run=False, out=out) as deps:
            yield deps

    return make
