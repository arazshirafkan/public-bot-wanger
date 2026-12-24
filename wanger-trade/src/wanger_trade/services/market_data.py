"""Prices beside the news (config/market_data.yaml). Never in the way: whatever goes wrong here, the
post goes out without the price, and no number is guessed or reused when it is old."""

from __future__ import annotations

from datetime import timedelta
from zoneinfo import ZoneInfo

from wanger_trade.config.models import AppConfig
from wanger_trade.db.repositories import Repositories
from wanger_trade.db.tables import Article
from wanger_trade.domain.market_data import Quote
from wanger_trade.formatting.market_data import price_lines, reference_line
from wanger_trade.ports import MarketDataError, MarketDataProvider, ReferenceRateProvider
from wanger_trade.services.context import RunContext

CALLS_KEY = "market_data.coingecko_calls"


class MarketDataService:
    def __init__(
        self,
        config: AppConfig,
        prices: MarketDataProvider | None = None,
        reference: ReferenceRateProvider | None = None,
    ) -> None:
        self._cfg = config.market_data
        self._prices = prices if self._cfg.coingecko.enabled else None
        self._reference = reference if self._cfg.ecb_reference.enabled else None
        self._tz = ZoneInfo(config.pipeline.timezone)
        self._quotes: dict[str, Quote] = {}
        self._failed = False

    def start(self) -> None:
        """A new run: nothing is kept from the last one."""
        self._quotes, self._failed = {}, False

    async def for_article(
        self, repos: Repositories, ctx: RunContext, article: Article
    ) -> list[str]:
        """The price lines of a crypto post, asked at the moment it is sent."""
        if article.market != "crypto":
            return []
        wanted = [s for s in article.assets or [] if s in self._cfg.coingecko.ids]
        return price_lines(
            await self.quotes(repos, ctx, wanted[: self._cfg.coingecko.max_assets_per_post]),
            self._tz,
        )

    async def quotes(self, repos: Repositories, ctx: RunContext, symbols: list[str]) -> list[Quote]:
        if self._prices is None or not symbols:
            return []
        max_age = timedelta(minutes=self._cfg.coingecko.max_age_minutes)

        def current() -> list[Quote]:
            known = [self._quotes[s] for s in symbols if s in self._quotes]
            return [q for q in known if q.current(ctx.now(), max_age)]

        if len(current()) < len(symbols) and not self._failed and await self._allowed(repos, ctx):
            try:  # all assets in one call: the next post of this run needs no other
                found = await self._prices.quotes(list(self._cfg.coingecko.ids))
                self._quotes = {q.symbol: q for q in found}
            except MarketDataError as exc:
                self._failed = True  # not again in this run
                await ctx.event(repos, "warning", "market_data_failed", error=str(exc)[:200])
                await repos.commit()
        return current()

    async def _allowed(self, repos: Repositories, ctx: RunContext) -> bool:
        """The monthly limit of the free plan, as a daily one."""
        today = f"{ctx.now():%Y-%m-%d}"
        stored = await repos.settings.get(CALLS_KEY) or {}
        calls = int(stored.get("calls", 0)) if stored.get("day") == today else 0
        if calls >= self._cfg.coingecko.max_calls_per_day:
            return False
        await repos.settings.set(CALLS_KEY, {"day": today, "calls": calls + 1}, ctx.now())
        await repos.commit()
        return True

    async def for_asset(self, repos: Repositories, ctx: RunContext, symbol: str) -> list[str]:
        """For /asset: a current price, or the official daily rate of a euro pair."""
        if symbol in self._cfg.coingecko.ids:
            if self._prices is None:
                return ["ℹ️ قیمت لحظه‌ای خاموش است (config/market_data.yaml)."]
            quotes = await self.quotes(repos, ctx, [symbol])
            return price_lines(quotes, self._tz) or ["ℹ️ قیمت تازه در دسترس نیست."]
        if self._reference is None or not symbol.startswith("EUR/"):
            return []
        try:
            rate = await self._reference.rate(symbol)
        except MarketDataError as exc:
            await ctx.event(repos, "warning", "market_data_failed", error=str(exc)[:200])
            await repos.commit()
            rate = None
        if (
            rate is None
            or (ctx.now().date() - rate.day).days > self._cfg.ecb_reference.max_age_days
        ):
            return ["ℹ️ نرخ مرجع ECB الان در دسترس نیست."]
        return [reference_line(rate)]
