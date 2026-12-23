"""Ports (interfaces) the services depend on. Adapters implement them; tests fake them.

The queue, the lock and the rate limiter are ports too, implemented on PostgreSQL
(``services/coordination.py``). Later phases add AIProvider (Phase 2), EventMatcher (Phase 3) and
MarketDataProvider (Phase 4) here; their place is described in ARCHITECTURE.md.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from wanger_trade.adapters.http.fetcher import FetchResult


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class FeedFetcher(Protocol):
    async def fetch(
        self, url: str, *, etag: str | None = None, last_modified: str | None = None
    ) -> FetchResult: ...


class BotApi(Protocol):
    async def call(
        self, method: str, payload: dict[str, Any] | None = None, *, idempotent: bool = False
    ) -> Any: ...


class RunLock(Protocol):
    """Mutual exclusion of whole runs (two cron runs at once → the second one skips)."""

    async def acquire(self, name: str, holder: str, ttl: timedelta) -> bool: ...

    async def release(self, name: str, holder: str) -> None: ...


class RateLimiter(Protocol):
    """Waits until one more call of ``key`` is allowed (Telegram sends in Phase 1)."""

    async def wait(self, key: str) -> None: ...
