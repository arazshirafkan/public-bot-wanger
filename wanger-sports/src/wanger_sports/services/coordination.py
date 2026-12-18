"""Queue/lock/rate-limit implementations on PostgreSQL (spec A2): no Redis needed.

- ``DbRunLock``: a lease in ``settings`` (acquisition serialized by ``pg_advisory_xact_lock``).
- the job queue: ``JobRepo.claim`` (``processing_jobs`` + ``FOR UPDATE SKIP LOCKED``).
- ``IntervalRateLimiter``: a minimum interval between calls of one key, in process (a run is
  one process; the run lock keeps runs apart).
A Redis implementation of the same ports can be added later without touching the services.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncEngine

from wanger_sports.db.engine import session_factory
from wanger_sports.db.repositories import Repositories
from wanger_sports.ports import Clock


class DbRunLock:
    def __init__(self, engine: AsyncEngine, clock: Clock) -> None:
        self._sessions = session_factory(engine)
        self._clock = clock

    async def acquire(self, name: str, holder: str, ttl: timedelta) -> bool:
        async with self._sessions() as session:
            repos = Repositories(session)
            ok = await repos.locks.acquire(name, holder, self._clock.now(), ttl)
            await repos.commit()
            return ok

    async def release(self, name: str, holder: str) -> None:
        async with self._sessions() as session:
            repos = Repositories(session)
            await repos.locks.release(name, holder)
            await repos.commit()


class IntervalRateLimiter:
    def __init__(
        self,
        min_interval_seconds: float,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._interval = min_interval_seconds
        self._sleep = sleep
        self._monotonic = monotonic
        self._last: dict[str, float] = {}

    async def wait(self, key: str) -> None:
        last = self._last.get(key)
        if last is not None and self._interval > 0:
            remaining = self._interval - (self._monotonic() - last)
            if remaining > 0:
                await self._sleep(remaining)
        self._last[key] = self._monotonic()
