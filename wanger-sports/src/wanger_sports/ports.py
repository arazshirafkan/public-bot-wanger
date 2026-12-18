"""Ports (interfaces) the services depend on. Adapters implement them; tests fake them.

Phase 1 implements Clock, FeedFetcher (adapters/http), BotApi (adapters/telegram). The ports of
later phases are declared here so their place is fixed (ARCHITECTURE.md §3):
AIProvider (Phase 2, Gemini free tier), EventMatcher (Phase 3, clustering), SportsDataProvider
(Phase 4). The queue, the lock and the rate limiter are ports too; Phase 1 implements them on
PostgreSQL (``services/coordination.py``) so a Redis version can be added without touching
the services.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from wanger_sports.adapters.http.fetcher import FetchResult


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


# ---------------------------------------------------------------- later phases (interfaces only)


class AIProvider(Protocol):
    """Phase 2: translation/summary/entity extraction. JSON in, validated JSON out; every call is
    an ``ai_runs`` row. Default implementation: Google Gemini (free tier)."""

    name: str

    async def generate_json(
        self, operation: str, prompt: str, schema: dict[str, Any]
    ) -> dict[str, Any]: ...


class EventMatcher(Protocol):
    """Phase 3: level-3 duplicate detection / story clustering ("same event")."""

    async def find_same_event(self, article_id: int) -> int | None: ...


class SportsDataProvider(Protocol):
    """Phase 4: fixtures, results, lineups, standings. Never required by the news pipeline."""

    async def get_matches(self, **filters: Any) -> list[dict[str, Any]]: ...

    async def get_match(self, match_id: str) -> dict[str, Any] | None: ...

    async def get_live_scores(self) -> list[dict[str, Any]]: ...

    async def get_team(self, team_id: str) -> dict[str, Any] | None: ...

    async def get_player(self, player_id: str) -> dict[str, Any] | None: ...

    async def get_standings(self, competition_id: str) -> list[dict[str, Any]]: ...

    async def get_lineups(self, match_id: str) -> dict[str, Any] | None: ...

    async def get_statistics(self, match_id: str) -> dict[str, Any] | None: ...
