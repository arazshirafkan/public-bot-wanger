"""Ports (interfaces) the services depend on. Adapters implement them; tests fake them.

The queue, the lock and the rate limiter are ports too, implemented on PostgreSQL
(``services/coordination.py``). The AI port is ``ai/provider.py``.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from wanger_trade.adapters.http.fetcher import FetchResult
from wanger_trade.domain.market_data import Quote, ReferenceRate


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class FeedFetcher(Protocol):
    async def fetch(
        self, url: str, *, etag: str | None = None, last_modified: str | None = None
    ) -> FetchResult: ...


class MarketDataError(Exception):
    """No usable answer: the post goes out without a price."""


class MarketDataProvider(Protocol):
    """Current prices. Every quote carries its unit, source and the provider's own time."""

    async def quotes(self, symbols: Sequence[str]) -> list[Quote]: ...


class ReferenceRateProvider(Protocol):
    """Official daily fixings (not current prices)."""

    async def rate(self, pair: str) -> ReferenceRate | None: ...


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


class MotherSender(Protocol):
    """Reports to the owner's mother bot; False when it was not delivered."""

    async def send(self, kind: str, payload: dict[str, Any]) -> bool: ...
