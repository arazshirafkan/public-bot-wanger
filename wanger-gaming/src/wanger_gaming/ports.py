"""Ports (interfaces) the services depend on. Adapters implement them; tests fake them.

Implemented: Clock, FeedFetcher (adapters/http), BotApi (adapters/telegram), and the run
lock and the rate limiter on PostgreSQL (``services/coordination.py``), so a Redis version could
be added without touching the services. The AI provider port is in
``ai/provider.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from wanger_gaming.adapters.http.fetcher import FetchResult
from wanger_gaming.domain.offers import CalendarEntry


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class FeedFetcher(Protocol):
    async def fetch(
        self, url: str, *, etag: str | None = None, last_modified: str | None = None
    ) -> FetchResult: ...


class CalendarSource(Protocol):
    async def upcoming(self, now: datetime) -> list[CalendarEntry]: ...


class MotherSender(Protocol):
    async def send(self, kind: str, payload: dict[str, Any]) -> bool: ...


class BotApi(Protocol):
    async def call(
        self, method: str, payload: dict[str, Any] | None = None, *, idempotent: bool = False
    ) -> Any: ...


class RunLock(Protocol):
    """Mutual exclusion of whole runs (two cron runs at once → the second one skips)."""

    async def acquire(self, name: str, holder: str, ttl: timedelta) -> bool: ...

    async def release(self, name: str, holder: str) -> None: ...


class RateLimiter(Protocol):
    """Waits until one more call of ``key`` is allowed (Telegram sends)."""

    async def wait(self, key: str) -> None: ...
