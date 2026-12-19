"""football-data.org v4 (free plan) behind the SportsDataProvider port (spec C7).

- The key travels only in the ``X-Auth-Token`` header; never in a URL, a log or an error.
- One fixed HTTPS host (no user-supplied URL, so no SSRF surface); no redirects followed.
- Free plan: 12 competitions, 10 requests/minute, delayed scores; no line-ups, statistics or
  live minute-by-minute data. Those methods answer "not available" instead of guessing.
- 429 → ``SportsDataRateLimited`` (the stage stops for this run); 5xx / timeouts →
  ``SportsDataUnavailable``; anything else → ``SportsDataError``.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any

import httpx
from pydantic import SecretStr

from wanger_sports.config.models import SportsDataConfig
from wanger_sports.domain.matches import (
    LIVE,
    MatchData,
    StandingRow,
    parse_fd_match,
    parse_fd_matches,
    parse_fd_standings,
)


class SportsDataError(Exception):
    status: int | None = None

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class SportsDataRateLimited(SportsDataError):
    pass


class SportsDataUnavailable(SportsDataError):
    pass


class FootballDataProvider:
    name = "football-data"

    def __init__(
        self,
        token: SecretStr,
        client: httpx.AsyncClient,
        cfg: SportsDataConfig,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._token = token
        self._client = client
        self._cfg = cfg
        self._sleep = sleep
        self._monotonic = monotonic
        self._last: float | None = None
        self.requests = 0

    async def _get(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        gap = 60.0 / self._cfg.requests_per_minute
        if self._last is not None:
            wait = gap - (self._monotonic() - self._last)
            if wait > 0:
                await self._sleep(wait)
        self._last = self._monotonic()
        self.requests += 1
        url = f"{self._cfg.base_url.rstrip('/')}/{path.lstrip('/')}"
        try:
            resp = await self._client.get(
                url,
                params=params,
                headers={"X-Auth-Token": self._token.get_secret_value()},
                timeout=self._cfg.timeout_seconds,
                follow_redirects=False,
            )
        except httpx.TimeoutException as exc:
            raise SportsDataUnavailable(f"timeout: {type(exc).__name__}") from exc
        except httpx.TransportError as exc:
            raise SportsDataUnavailable(f"connect: {type(exc).__name__}") from exc
        if resp.status_code == 429:
            raise SportsDataRateLimited("rate limited (429)", 429)
        if resp.status_code >= 500:
            raise SportsDataUnavailable(f"HTTP {resp.status_code}", resp.status_code)
        if resp.status_code in (401, 403):
            raise SportsDataError(
                f"HTTP {resp.status_code}: key missing/invalid or competition not in the plan",
                resp.status_code,
            )
        if resp.status_code != 200:
            raise SportsDataError(f"HTTP {resp.status_code}", resp.status_code)
        try:
            data = resp.json()
        except ValueError as exc:
            raise SportsDataError("not JSON") from exc
        if not isinstance(data, dict):
            raise SportsDataError("unexpected JSON")
        return data

    # ------------------------------------------------------------------ the port
    async def matches(
        self, date_from: date, date_to: date, competitions: list[str]
    ) -> tuple[list[MatchData], int]:
        params = {"dateFrom": date_from.isoformat(), "dateTo": date_to.isoformat()}
        if competitions:
            params["competitions"] = ",".join(competitions)
        return parse_fd_matches(await self._get("matches", params))

    async def standings(self, competition: str) -> list[StandingRow]:
        return parse_fd_standings(await self._get(f"competitions/{competition}/standings"))

    async def get_matches(self, **filters: Any) -> list[dict[str, Any]]:
        found, _ = await self.matches(
            filters["date_from"], filters["date_to"], list(filters.get("competitions") or [])
        )
        return [{"id": m.external_id, "status": m.status, "score": m.score} for m in found]

    async def get_match(self, match_id: str) -> dict[str, Any] | None:
        data = await self._get(f"matches/{match_id}")
        node = data.get("match", data)
        if not isinstance(node, dict):
            return None
        match = parse_fd_match(node)
        return {"id": match.external_id, "status": match.status, "score": match.score}

    async def get_live_scores(self) -> list[dict[str, Any]]:
        """Free plan: delayed; an always-on process would be needed anyway (not Actions)."""
        today = date.today()
        found, _ = await self.matches(today, today, [])
        return [
            {"id": m.external_id, "status": m.status, "score": m.score}
            for m in found
            if m.status == LIVE
        ]

    async def get_team(self, team_id: str) -> dict[str, Any] | None:
        return await self._get(f"teams/{team_id}")

    async def get_player(self, player_id: str) -> dict[str, Any] | None:
        return await self._get(f"persons/{player_id}")

    async def get_standings(self, competition_id: str) -> list[dict[str, Any]]:
        return [r.as_dict() for r in await self.standings(competition_id)]

    async def get_lineups(self, match_id: str) -> dict[str, Any] | None:
        return None  # not in the free plan: never guessed

    async def get_statistics(self, match_id: str) -> dict[str, Any] | None:
        return None  # not in the free plan: never guessed
