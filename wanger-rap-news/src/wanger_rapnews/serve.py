"""Running the roles (spec §3: app, worker, scheduler — one process or one each).

- **app**: HTTP (``/health``, the webhook) and Telegram ingestion. Polling: the ONE reader of
  getUpdates, under the ``inbox`` lease lock (two readers would steal each other's updates).
  Webhook: setWebhook with the secret token; the scheduler re-registers it when it goes missing.
- **worker**: updates → album flush → jobs (process / publish / edit) → review cards.
- **scheduler**: stale sends → ``uncertain``, stuck jobs, webhook check, daily purge; and
  (Phase 2) the collector: public sources → articles → their AI step (D-22).

Every role writes a heartbeat (``settings``: ``server.heartbeat.<role>``) and clears it on a
clean stop. ``run_once`` (GitHub Actions fallback) does the work of every role whose heartbeat
is stale and nothing else: a running server is never doubled.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import time
from collections.abc import Callable, Iterator
from datetime import timedelta
from typing import Any

from wanger_rapnews import __version__
from wanger_rapnews.api.app import create_app
from wanger_rapnews.core.heartbeat import Heartbeat, alive
from wanger_rapnews.core.telegram_client import TelegramError
from wanger_rapnews.observability.metrics import heartbeat_key, heartbeats
from wanger_rapnews.runtime import Runtime
from wanger_rapnews.scheduler.scheduler import webhook_payload
from wanger_rapnews.settings import ROLES

log = logging.getLogger("wanger_rapnews.serve")

INBOX_LOCK = "inbox"
#: pause after a failed Telegram / database call in a loop
ERROR_PAUSE_SECONDS = 5.0
#: time the HTTP server gets to finish open requests on stop
HTTP_STOP_SECONDS = 5.0


def parse_roles(raw: str) -> set[str]:
    roles = {part.strip() for part in raw.split(",") if part.strip()}
    unknown = roles - set(ROLES)
    if unknown or not roles:
        raise ValueError(f"roles must be a comma-separated subset of {', '.join(ROLES)}")
    return roles


def _uvicorn_server(app: Any, host: str, port: int) -> Any:
    import uvicorn

    class _Server(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self) -> Iterator[None]:
            # serve.py owns SIGTERM / SIGINT: it stops every role and clears the heartbeats
            yield

    config = uvicorn.Config(
        app, host=host, port=port, log_level="warning", access_log=False, lifespan="off"
    )
    return _Server(config)


class Server:
    def __init__(self, rt: Runtime, roles: set[str], out: Callable[[str], None]) -> None:
        self.rt = rt
        self.roles = roles
        self._out = out
        self._started_at = rt.clock.now()
        self._host = socket.gethostname()
        self._tasks: list[asyncio.Task[Any]] = []
        self._http: Any = None
        self._http_task: asyncio.Task[Any] | None = None

    async def run(self) -> None:
        """Until cancelled (SIGTERM / SIGINT) or a role crashes; then a clean stop."""
        await self.rt.start()
        await self._beat()
        self._spawn()
        try:
            done, _ = await asyncio.wait(self._tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                exc = task.exception() if not task.cancelled() else None
                if exc is not None:
                    raise exc
        finally:
            await self._stop()

    def _spawn(self) -> None:
        rt, settings = self.rt, self.rt.settings
        if "app" in self.roles:
            secret = settings.webhook_secret.get_secret_value() if settings.webhook_secret else None
            webhook_mode = settings.telegram_mode == "webhook"
            app = create_app(
                stats=rt.stats,
                webhook=rt.webhook if webhook_mode else None,
                webhook_path=rt.cfg.pipeline.telegram.webhook_path,
                webhook_secret=secret if webhook_mode else None,
                dashboard=rt.dashboard,  # Phase 6 (D-49): None unless its token is set
            )
            self._http = _uvicorn_server(app, settings.http_host, settings.http_port)
            self._http_task = asyncio.create_task(self._http.serve(), name="http")
            self._tasks.append(self._http_task)
            if rt.api is None:
                log.warning("no_bot_token: Telegram is not read and nothing is sent")
            elif webhook_mode:
                self._tasks.append(asyncio.create_task(self._register_webhook(), name="webhook"))
            else:
                self._tasks.append(asyncio.create_task(self._poll_forever(), name="poller"))
        if "worker" in self.roles:
            self._tasks.append(asyncio.create_task(rt.worker.run_forever(), name="worker"))
        if "scheduler" in self.roles:
            self._tasks.append(asyncio.create_task(self._schedule_forever(), name="scheduler"))
            self._tasks.append(asyncio.create_task(self._collect_forever(), name="collector"))
        self._tasks.append(asyncio.create_task(self._beat_forever(), name="heartbeat"))

    # ---------------------------------------------------------------- app: Telegram
    async def _poll_forever(self) -> None:
        rt = self.rt
        assert rt.poller is not None
        cfg = rt.cfg.pipeline
        ttl = timedelta(seconds=cfg.locks.poll_ttl_seconds)
        prepared = False
        while True:
            try:
                async with rt.db.tx() as repos:
                    mine = await repos.locks.acquire(INBOX_LOCK, rt.worker_id, rt.clock.now(), ttl)
                if not mine:  # another process reads Telegram (never two getUpdates readers)
                    await asyncio.sleep(cfg.locks.poll_ttl_seconds / 4)
                    continue
                if not prepared:
                    await rt.poller.prepare()  # no webhook while polling
                    prepared = True
                await rt.poller.poll_once(wait=cfg.telegram.long_poll_seconds)
            except asyncio.CancelledError:
                raise
            except TelegramError as exc:
                log.warning("poll_failed", extra={"error": exc.description, "code": exc.code})
                await asyncio.sleep(ERROR_PAUSE_SECONDS)
            except Exception:
                log.exception("poll_crashed")
                await asyncio.sleep(ERROR_PAUSE_SECONDS)

    async def _register_webhook(self) -> None:
        rt = self.rt
        assert rt.api is not None
        payload = webhook_payload(rt.settings, rt.cfg)
        delay = ERROR_PAUSE_SECONDS
        while True:
            try:
                await rt.api.call("setWebhook", payload, idempotent=True)
                log.info("webhook_set")
                return
            except TelegramError as exc:
                log.warning("webhook_set_failed", extra={"error": exc.description})
                await asyncio.sleep(delay)
                delay = min(delay * 2, 300)

    # ---------------------------------------------------------------- scheduler
    async def _schedule_forever(self) -> None:
        every = self.rt.cfg.pipeline.worker.scheduler_seconds
        while True:
            try:
                result = await self.rt.scheduler.tick()
                if result.get("stale_claims") or result.get("stuck_jobs"):
                    log.warning("scheduler_repaired", extra={"result": result})
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("scheduler_tick_failed")
            await asyncio.sleep(every)

    async def _collect_forever(self) -> None:
        """Phase 2: public sources, in the scheduler role under the ``collector`` lock."""
        every = self.rt.cfg.pipeline.sources.tick_seconds
        while True:
            try:
                result = await self.rt.collector.tick()
                if result.get("sources") or result.get("articles"):
                    log.info("collector_tick", extra={"result": result})
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("collector_tick_failed")
            await asyncio.sleep(every)

    # ---------------------------------------------------------------- heartbeats
    async def _beat(self) -> None:
        now = self.rt.clock.now()
        beat = Heartbeat(at=now, host=self._host, version=__version__, started_at=self._started_at)
        async with self.rt.db.tx() as repos:
            for role in self.roles:
                await repos.settings.set(heartbeat_key(role), beat.as_dict(), now)

    async def _beat_forever(self) -> None:
        every = self.rt.cfg.pipeline.worker.heartbeat_seconds
        while True:
            await asyncio.sleep(every)
            try:
                await self._beat()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("heartbeat_failed")

    async def _stop(self) -> None:
        if self._http is not None:
            self._http.should_exit = True
        if self._http_task is not None and not self._http_task.done():
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(self._http_task), HTTP_STOP_SECONDS)
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        now = self.rt.clock.now()
        try:
            async with self.rt.db.tx() as repos:
                for role in self.roles:  # a clean stop: the fallback may take over at once
                    await repos.settings.set(
                        heartbeat_key(role), {"stopped": True, "at": now.isoformat()}, now
                    )
                await repos.locks.release(INBOX_LOCK, self.rt.worker_id)
        except Exception:
            log.exception("heartbeat_clear_failed")
        await self.rt.close()


async def run_once(rt: Runtime, *, trigger: str, max_seconds: float) -> dict[str, Any]:
    """One pass of every role whose server heartbeat is stale (GitHub Actions fallback)."""
    cfg = rt.cfg.pipeline
    summary: dict[str, Any] = {"trigger": trigger}
    await rt.start()
    now = rt.clock.now()
    async with rt.db.tx() as repos:
        beats = await heartbeats(repos)
    live = {role for role in ROLES if alive(beats[role], now, cfg.worker.fallback_after_minutes)}
    summary["server_roles_alive"] = sorted(live)
    if live == set(ROLES):
        summary["status"] = "skipped_server"
        return summary
    if "app" not in live:
        summary["telegram"] = await _poll_pages(rt)
    if "scheduler" not in live:  # before the worker, so approved articles go out in this run
        summary["collector"] = await rt.collector.tick()
    if "worker" not in live:
        summary["worker"] = await _work_until_idle(rt, max_seconds)
    if "scheduler" not in live:
        summary["scheduler"] = await rt.scheduler.tick()
    summary["status"] = "ok"
    return summary


async def _poll_pages(rt: Runtime) -> Any:
    if rt.poller is None:
        return "no_bot_token"
    cfg = rt.cfg.pipeline
    ttl = timedelta(seconds=cfg.locks.poll_ttl_seconds)
    async with rt.db.tx() as repos:
        if not await repos.locks.acquire(INBOX_LOCK, rt.worker_id, rt.clock.now(), ttl):
            return "locked"
    try:
        return {"stored": await rt.poller.poll_once(wait=0, pages=cfg.telegram.poll_max_pages)}
    except TelegramError as exc:
        return {"error": exc.description}
    finally:
        async with rt.db.tx() as repos:
            await repos.locks.release(INBOX_LOCK, rt.worker_id)


async def _work_until_idle(rt: Runtime, max_seconds: float) -> dict[str, Any]:
    """Worker cycles until nothing is due soon (albums wait for their window) or time is up."""
    deadline = time.monotonic() + max_seconds
    idle = rt.cfg.pipeline.worker.idle_seconds
    totals: dict[str, Any] = {"cycles": 0}
    while True:
        counts = await rt.worker.cycle()
        if counts.get("locked"):
            totals["locked"] = True
            break
        totals["cycles"] += 1
        for key in ("updates", "jobs"):
            for name, value in (counts.get(key) or {}).items():
                bucket = totals.setdefault(key, {})
                bucket[name] = bucket.get(name, 0) + value
        totals["albums"] = totals.get("albums", 0) + int(counts.get("albums") or 0)
        wait = await rt.worker.next_wait()
        if wait >= idle or time.monotonic() + wait > deadline:
            break
        await asyncio.sleep(wait)
    return totals
