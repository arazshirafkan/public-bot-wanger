"""Prices beside the news: unit, source and time always; old, missing or failed = no line."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from wanger_trade.adapters.http.fetcher import FetchError, FetchResult
from wanger_trade.adapters.market_data import CoinGecko, EcbReference
from wanger_trade.config.loader import load_config
from wanger_trade.config.models import AppConfig
from wanger_trade.domain.market_data import Quote, ReferenceRate, shown_price
from wanger_trade.ports import MarketDataError

from .conftest import (
    NOW,
    OWNER_ID,
    ROOT,
    WIRE_URL,
    FakeClock,
    FakeTelegram,
    FeedServer,
    Harness,
    first_feeds,
    make_config,
    rss,
)
from .fake_ai import FakeAI
from .test_phase2_pipeline import message, posts, step

CFG = load_config(ROOT / "config", env={}).market_data
HEADLINE = "Bitcoin rises 3% as ETF inflows grow"


def test_the_owner_has_not_switched_coingecko_on() -> None:
    assert not CFG.coingecko.enabled


@pytest.mark.parametrize(
    ("price", "shown"),
    [
        ("97431.224", "97,431.22"),
        ("1", "1.00"),
        ("0.51234", "0.5123"),
        ("0.00001234", "0.00001234"),
    ],
)
def test_shown_price(price: str, shown: str) -> None:
    assert shown_price(Decimal(price)) == shown


async def ask(answer: httpx.Response, key: str | None = None) -> tuple[list[Quote], httpx.Request]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = CoinGecko(CFG.coingecko, http, SecretStr(key) if key else None)
        return await client.quotes(["BTC", "ETH", "NOPE"]), seen[0]


async def test_coingecko_quotes() -> None:
    body = (
        '{"bitcoin": {"usd": 97431.22, "usd_24h_change": -2.13, "last_updated_at": 1798000000}, '
        '"strange": {"usd": 1}}'
    )
    (quote,), request = await ask(httpx.Response(200, text=body), "CG-secret")
    assert (quote.symbol, quote.price, quote.unit) == ("BTC", Decimal("97431.22"), "USD")
    assert quote.at.timestamp() == 1798000000 and quote.change_24h == Decimal("-2.13")
    assert request.headers["x-cg-demo-api-key"] == "CG-secret"
    assert "CG-secret" not in str(request.url) and "ids=bitcoin%2Cethereum" in str(request.url)


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(429, text="limit"),
        httpx.Response(200, text="<html>"),
        httpx.Response(200, text='{"bitcoin": {"usd": 97431}}'),  # no time: no price
        httpx.Response(200, text='{"bitcoin": {"usd": 0, "last_updated_at": 1798000000}}'),
        httpx.Response(200, text='{"bitcoin": {"usd": null, "last_updated_at": 1798000000}}'),
    ],
)
async def test_a_bad_answer_is_no_price(answer: httpx.Response) -> None:
    with pytest.raises(MarketDataError) as caught:
        await ask(answer, "CG-secret")
    assert "CG-secret" not in str(caught.value)


ECB = b"""<?xml version="1.0"?><gesmes:Envelope xmlns:gesmes="g" xmlns="e"><Cube>
<Cube time='2026-12-23'><Cube currency='USD' rate='1.0678'/></Cube></Cube></gesmes:Envelope>"""


class OneFile:
    def __init__(self, body: bytes) -> None:
        self.body = body

    async def fetch(self, url: str, **_: Any) -> FetchResult:
        if not self.body:
            raise FetchError("timeout", "ReadTimeout", True)
        return FetchResult(url, 200, self.body, None, None, None)


async def test_ecb_gives_only_its_own_pairs() -> None:
    ecb = EcbReference(CFG.ecb_reference, OneFile(ECB), None)
    rate = await ecb.rate("EUR/USD")
    assert rate is not None and (rate.rate, rate.day) == (Decimal("1.0678"), date(2026, 12, 23))
    assert await ecb.rate("GBP/USD") is None and await ecb.rate("EUR/XXX") is None
    for body in (b"", b"<html>", b"<!DOCTYPE x><a/>", ECB.replace(b"1.0678", b"n/a")):
        with pytest.raises(MarketDataError):
            await EcbReference(CFG.ecb_reference, OneFile(body), None).rate("EUR/USD")


# ------------------------------------------------------------------------------- in a post


class FakePrices:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.age = timedelta(minutes=1)
        self.error = False
        self.calls = 0

    async def quotes(self, symbols: Sequence[str]) -> list[Quote]:
        self.calls += 1
        if self.error:
            raise MarketDataError("coingecko: HTTP 500")
        at: datetime = self.clock.now() - self.age
        price, change = Decimal("97431.22"), Decimal("-2.13")
        link = CFG.coingecko.link
        return [Quote("BTC", price, "USD", change, at, CFG.coingecko.attribution, link)]


class FakeReference:
    day = NOW.date() - timedelta(days=1)

    async def rate(self, pair: str) -> ReferenceRate | None:
        return ReferenceRate(pair, Decimal("1.0678"), self.day, "ECB", "https://ecb.example")


def switched_on() -> AppConfig:
    config = make_config()
    coingecko = config.market_data.coingecko.model_copy(update={"enabled": True})
    market_data = config.market_data.model_copy(update={"coingecko": coingecko})
    return config.model_copy(update={"market_data": market_data})


@pytest.fixture
async def h(engine: Any) -> AsyncIterator[Harness]:
    server = FeedServer()
    first_feeds(server)
    clock = FakeClock()
    ai = FakeAI()
    ai.drafts[HEADLINE] = {
        "title": "بیت‌کوین ۳ درصد بالا رفت",
        "summary": "بیت‌کوین ۳ درصد افزایش یافت.",
        "event_type": "price_move",
    }
    async with server.client() as http:
        yield Harness(
            engine=engine,
            config=switched_on(),
            clock=clock,
            server=server,
            telegram=FakeTelegram(),
            http=http,
            ai=ai,
            owner_id=OWNER_ID,
            admin_ids=frozenset({OWNER_ID}),
            prices=FakePrices(clock),
            reference=FakeReference(),
        )


async def crypto_post(h: Harness) -> str:
    await h.run()
    h.server.add(WIRE_URL, rss([{"title": HEADLINE, "link": "https://wire.example/s/btc"}]))
    h.clock.advance(minutes=15)
    await h.run()
    (text,) = posts(h)
    return text


async def test_the_price_has_unit_change_time_and_source(h: Harness) -> None:
    text = await crypto_post(h)
    assert "💵 قیمت BTC: ۹۷٬۴۳۱٫۲۲ دلار (۲۴ ساعت: ۲٫۱٪ کاهش) · ساعت " in text
    assert "تهران\n<a href=" in text and "Price data by CoinGecko</a>" in text
    assert text.endswith("نه توصیهٔ مالی.")


@pytest.mark.parametrize("problem", ["old", "error", "off", "budget"])
async def test_the_news_goes_out_without_a_price(h: Harness, problem: str) -> None:
    if problem == "old":
        h.prices.age = timedelta(minutes=11)
    elif problem == "error":
        h.prices.error = True
    elif problem == "off":
        h.config = make_config()
    else:
        async with h.repos() as repos:
            day = f"{(NOW + timedelta(minutes=15)):%Y-%m-%d}"
            spent = {"day": day, "calls": CFG.coingecko.max_calls_per_day}
            await repos.settings.set("market_data.coingecko_calls", spent, NOW)
            await repos.commit()
    text = await crypto_post(h)
    assert "💵" not in text and "بیت‌کوین" in text
    assert h.prices.calls == (0 if problem in ("off", "budget") else 1)


async def test_the_asset_command(h: Harness) -> None:
    h.telegram.updates = [message(1, "/asset BTC"), message(2, "/asset eurusd")]
    await step(h)
    btc, euro = (p["text"] for p in h.telegram.sent() if p["chat_id"] == OWNER_ID)
    assert "💵 قیمت BTC" in btc
    assert "نرخ مرجع EUR/USD: ۱٫۰۶۷۸" in euro and "قیمت لحظه‌ای بازار نیست" in euro
    h.reference.day = NOW.date() - timedelta(days=9)
    h.telegram.updates.append(message(3, "/asset EUR/USD"))
    await step(h)
    assert "در دسترس نیست" in h.telegram.sent()[-1]["text"]
