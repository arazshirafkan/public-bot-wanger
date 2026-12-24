"""Market data from two documented public interfaces (config/market_data.yaml).

CoinGecko: ``/simple/price`` with the free Demo key in a header (never in the URL or in an error).
ECB: the daily file of euro reference rates. A bad answer is a MarketDataError: no number is
repaired or guessed.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree

import httpx
from pydantic import SecretStr

from wanger_trade.adapters.http.fetcher import FetchError
from wanger_trade.adapters.http.robots import RobotsChecker
from wanger_trade.config.models import CoinGeckoConfig, EcbReferenceConfig
from wanger_trade.domain.market_data import Quote, ReferenceRate
from wanger_trade.ports import FeedFetcher, MarketDataError


class CoinGecko:
    def __init__(
        self, cfg: CoinGeckoConfig, http: httpx.AsyncClient, key: SecretStr | None = None
    ) -> None:
        self._cfg = cfg
        self._http = http
        self._key = key

    async def quotes(self, symbols: Sequence[str]) -> list[Quote]:
        ids = {self._cfg.ids[s]: s for s in symbols if s in self._cfg.ids}
        if not ids:
            return []
        headers = {"accept": "application/json"}
        if self._key is not None:
            headers["x-cg-demo-api-key"] = self._key.get_secret_value()
        params = {
            "ids": ",".join(ids),
            "vs_currencies": "usd",
            "include_24hr_change": "true",
            "include_last_updated_at": "true",
        }
        try:
            resp = await self._http.get(
                f"{self._cfg.api_base}/simple/price", params=params, headers=headers
            )
        except httpx.HTTPError as exc:
            raise MarketDataError(f"coingecko: {type(exc).__name__}") from None
        if resp.status_code != 200:
            raise MarketDataError(f"coingecko: HTTP {resp.status_code}")
        try:
            data = json.loads(resp.text, parse_float=Decimal, parse_int=Decimal)
            return [self._quote(ids[i], entry) for i, entry in data.items() if i in ids]
        except (ValueError, KeyError, TypeError, AttributeError, InvalidOperation) as exc:
            raise MarketDataError(f"coingecko: unexpected answer ({type(exc).__name__})") from None

    def _quote(self, symbol: str, entry: dict[str, Decimal | None]) -> Quote:
        price, at, change = entry["usd"], entry["last_updated_at"], entry.get("usd_24h_change")
        if price is None or at is None or not price > 0:
            raise ValueError("no price")
        return Quote(
            symbol=symbol,
            price=price,
            unit="USD",
            change_24h=change,
            at=datetime.fromtimestamp(int(at), UTC),
            source=self._cfg.attribution,
            url=self._cfg.link,
        )


class EcbReference:
    def __init__(
        self, cfg: EcbReferenceConfig, fetcher: FeedFetcher, robots: RobotsChecker | None
    ) -> None:
        self._cfg = cfg
        self._fetcher = fetcher
        self._robots = robots

    async def rate(self, pair: str) -> ReferenceRate | None:
        """Only the pairs the ECB publishes itself (EUR/x); None for any other."""
        base, _, quote = pair.partition("/")
        if base != "EUR" or not quote:
            return None
        if self._robots is not None and not (await self._robots.check(self._cfg.url)).allowed:
            raise MarketDataError("ecb: not allowed by robots.txt")
        try:
            result = await self._fetcher.fetch(self._cfg.url)
        except FetchError as exc:
            raise MarketDataError(f"ecb: {exc}") from None
        if b"<!DOCTYPE" in result.body:  # the real file has none: no entity tricks
            raise MarketDataError("ecb: unexpected file")
        try:
            root = ElementTree.fromstring(result.body)  # noqa: S314 — a file without a DTD
            cubes = [e for e in root.iter() if e.tag.endswith("}Cube")]
            day = date.fromisoformat(next(e.attrib["time"] for e in cubes if "time" in e.attrib))
            found = [e.attrib["rate"] for e in cubes if e.attrib.get("currency") == quote]
            if not found:
                return None
            rate = Decimal(found[0])
        except (ElementTree.ParseError, StopIteration, ValueError, InvalidOperation) as exc:
            raise MarketDataError(f"ecb: unexpected file ({type(exc).__name__})") from None
        return ReferenceRate(pair, rate, day, "ECB", self._cfg.link)
