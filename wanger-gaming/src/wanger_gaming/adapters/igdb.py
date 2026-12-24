"""IGDB (Twitch): upcoming releases for the calendar.

Official API, free for non-commercial use, 4 requests a second, documented at
https://api-docs.igdb.com. The client id and secret belong to the owner's own Twitch application.
An access token is asked for when needed and kept in memory only.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import httpx
from pydantic import SecretStr

from wanger_gaming.config.models import CalendarConfig
from wanger_gaming.domain.languages import PartialDate
from wanger_gaming.domain.offers import CalendarEntry, merge_platforms

TOKEN_URL = "https://id.twitch.tv/oauth2/token"  # noqa: S105 (an address, not a secret)
GAMES_URL = "https://api.igdb.com/v4/games"
FIELDS = (
    "name,url,hypes,release_dates.y,release_dates.m,release_dates.d,"
    "release_dates.date_format.format,release_dates.release_region.region,"
    "release_dates.status.name,release_dates.platform.name"
)
#: a date only for one of the other regions is not shown as the game's date
REGIONS = frozenset({"worldwide", "north_america", "europe"})


class CalendarError(Exception):
    """Never carries a credential: the text is written to logs."""


def _date(row: dict[str, Any]) -> PartialDate | None:
    shape = str((row.get("date_format") or {}).get("format") or "").upper()
    year, month, day = row.get("y"), row.get("m"), row.get("d")
    if not isinstance(year, int):
        return None
    if shape == "YYYYMMMMDD":
        return PartialDate(year, month, day) if month and day else None
    if shape == "YYYYMMMM":
        return PartialDate(year, month) if month else None
    if shape == "YYYY":
        return PartialDate(year)
    if len(shape) == 6 and shape.startswith("YYYYQ") and shape[5] in "1234":
        return PartialDate(year, quarter=int(shape[5]))
    return None  # TBD


def entries_of(games: list[Any], cfg: CalendarConfig) -> list[CalendarEntry]:
    found: list[CalendarEntry] = []
    for game in games:
        if not isinstance(game, dict) or not game.get("name"):
            continue
        for row in game.get("release_dates") or []:
            if not isinstance(row, dict):
                continue
            region = str((row.get("release_region") or {}).get("region") or "worldwide").lower()
            status = str((row.get("status") or {}).get("name") or "").lower()
            date = _date(row)
            platform = cfg.platforms.get(str((row.get("platform") or {}).get("name") or ""))
            if date is None or platform is None or region.replace(" ", "_") not in REGIONS:
                continue
            if "cancel" in status or "offline" in status:
                continue
            url = str(game.get("url") or "")
            found.append(
                CalendarEntry(
                    game=str(game["name"])[:200],
                    platforms=(platform,),
                    date=date,
                    hypes=int(game.get("hypes") or 0),
                    url=url if url.startswith("https://") else "https://www.igdb.com/",
                )
            )
    return merge_platforms(found)


class IgdbCalendar:
    def __init__(
        self,
        client: httpx.AsyncClient,
        client_id: SecretStr,
        client_secret: SecretStr,
        cfg: CalendarConfig,
    ) -> None:
        self._http = client
        self._id = client_id
        self._secret = client_secret
        self._cfg = cfg
        self._token: str | None = None

    async def _post(self, url: str, **kwargs: Any) -> Any:
        try:
            response = await self._http.post(url, **kwargs)
        except httpx.HTTPError as exc:  # its text may hold the request: only the kind is kept
            raise CalendarError(f"{httpx.URL(url).host}: {type(exc).__name__}") from None
        if response.status_code != 200:
            raise CalendarError(f"{httpx.URL(url).host}: HTTP {response.status_code}")
        try:
            return response.json()
        except ValueError:
            raise CalendarError(f"{httpx.URL(url).host}: the answer is not JSON") from None

    async def _login(self) -> str:
        data = await self._post(
            TOKEN_URL,
            data={
                "client_id": self._id.get_secret_value(),
                "client_secret": self._secret.get_secret_value(),
                "grant_type": "client_credentials",
            },
        )
        token = data.get("access_token") if isinstance(data, dict) else None
        if not token:
            raise CalendarError("id.twitch.tv: no access token in the answer")
        return str(token)

    async def upcoming(self, now: datetime) -> list[CalendarEntry]:
        """The most followed games whose first release is within the horizon."""
        self._token = self._token or await self._login()
        start = int((now - timedelta(days=1)).timestamp())
        end = int((now + timedelta(days=self._cfg.horizon_days)).timestamp())
        query = (
            f"fields {FIELDS}; where first_release_date > {start} & first_release_date < {end}"
            f" & hypes >= {self._cfg.min_hypes}; sort hypes desc; limit {self._cfg.max_games};"
        )
        headers = {
            "Client-ID": self._id.get_secret_value(),
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
        }
        try:
            data = await self._post(GAMES_URL, content=query, headers=headers)
        except CalendarError:
            self._token = None  # perhaps expired: the next refresh logs in again
            raise
        if not isinstance(data, list):
            raise CalendarError("api.igdb.com: the answer is not a list")
        return entries_of(data, self._cfg)
