"""Shared test helpers. Everything is offline: feeds come from fixtures through httpx.MockTransport,
DNS from a static resolver, Telegram from FakeTelegram, the database is in-memory SQLite (or a
real PostgreSQL for the tests marked ``postgres``)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from wanger_trade.adapters.http.fetcher import SafeFetcher
from wanger_trade.adapters.http.robots import RobotsChecker
from wanger_trade.adapters.http.ssrf import StaticResolver, UrlGuard
from wanger_trade.adapters.telegram.client import TelegramNotSent, TelegramUncertain
from wanger_trade.config.loader import load_config
from wanger_trade.config.models import AppConfig, SourceConfig, SourcesFile
from wanger_trade.db.engine import MEMORY_URL, create_all, create_engine, session_factory
from wanger_trade.db.repositories import Repositories
from wanger_trade.domain.chatref import ChatRef
from wanger_trade.domain.enums import PublishMode
from wanger_trade.services.coordination import DbRunLock, IntervalRateLimiter
from wanger_trade.services.pipeline import Deps, Pipeline, RunOptions, RunSummary
from wanger_trade.services.publish import Target

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
TEST_CHANNEL = ChatRef.parse("-1001234567890")
MAIN_CHANNEL = ChatRef.parse("-1009876543210")
OWNER_ID = 5550001  # a made-up id (the real one is only ever read from the environment)
PUBLIC_IP = ["93.184.216.34"]


def feed(name: str) -> bytes:
    return (FIXTURES / "feeds" / name).read_bytes()


def rss(items: list[dict[str, Any]], title: str = "Feed") -> bytes:
    """A small RSS 2.0 document. Item keys: title, link, guid, desc, when (datetime|None),
    category."""
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>',
        f"<title>{escape(title)}</title><link>https://feed.example/</link>",
    ]
    for item in items:
        parts.append("<item>")
        parts.append(f"<title>{escape(item['title'])}</title>")
        parts.append(f"<link>{escape(item['link'])}</link>")
        parts.append(f'<guid isPermaLink="false">{escape(item.get("guid", item["link"]))}</guid>')
        if item.get("desc"):
            parts.append(f"<description>{escape(item['desc'])}</description>")
        when = item.get("when", NOW - timedelta(hours=1))
        if when is not None:
            parts.append(f"<pubDate>{format_datetime(when, usegmt=True)}</pubDate>")
        if item.get("category"):
            parts.append(f"<category>{escape(item['category'])}</category>")
        parts.append("</item>")
    parts.append("</channel></rss>")
    return "".join(parts).encode()


class FakeClock:
    def __init__(self, now: datetime = NOW) -> None:
        self.current = now

    def now(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> None:
        self.current += timedelta(**kwargs)


async def no_sleep(_seconds: float) -> None:
    return None


# ------------------------------------------------------------------------------- feeds


Responder = Callable[[httpx.Request], httpx.Response]


class FeedServer:
    """URL → response. A value may be a callable (to raise timeouts, count calls …)."""

    def __init__(self) -> None:
        self.routes: dict[str, Responder | tuple[int, bytes, dict[str, str]]] = {}
        self.requests: list[httpx.Request] = []

    def add(
        self, url: str, body: bytes = b"", status: int = 200, headers: dict[str, str] | None = None
    ) -> None:
        self.routes[url] = (status, body, headers or {"content-type": "application/rss+xml"})

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        route = self.routes.get(url)
        if route is None:
            if url.endswith("/robots.txt"):
                return httpx.Response(404)
            return httpx.Response(404, text="not found")
        if callable(route):
            return route(request)
        status, body, headers = route
        return httpx.Response(status, content=body, headers=headers)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


# ------------------------------------------------------------------------------- telegram


@dataclass
class FakeTelegram:
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    failures: dict[str, list[Exception]] = field(default_factory=dict)
    next_id: int = 1000
    member_status: str = "administrator"
    can_post: bool = True
    updates: list[dict[str, Any]] = field(default_factory=list)  # served by getUpdates

    async def call(
        self, method: str, payload: dict[str, Any] | None = None, *, idempotent: bool = False
    ) -> Any:
        payload = payload or {}
        self.calls.append((method, payload))
        queue = self.failures.get(method)
        if queue:
            raise queue.pop(0)
        if method == "sendMessage":
            self.next_id += 1
            return {"message_id": self.next_id}
        if method == "getMe":
            return {"id": 42, "username": "wanger_trade_bot"}
        if method == "getChatMember":
            return {"status": self.member_status, "can_post_messages": self.can_post}
        if method == "getUpdates":
            offset = int(payload.get("offset") or 0)
            return [u for u in self.updates if int(u["update_id"]) >= offset]
        if method in ("answerCallbackQuery", "editMessageReplyMarkup"):
            return True
        raise AssertionError(f"unexpected method {method}")

    def sent(self) -> list[dict[str, Any]]:
        return [p for m, p in self.calls if m == "sendMessage"]

    def fail(self, method: str, exc: Exception) -> None:
        self.failures.setdefault(method, []).append(exc)


def not_sent(code: int = 400, description: str = "Bad Request") -> TelegramNotSent:
    return TelegramNotSent(f"{code} {description}", code=code, description=description)


def uncertain() -> TelegramUncertain:
    return TelegramUncertain("sendMessage: ReadTimeout")


# ------------------------------------------------------------------------------- config


def source(sid: str, url: str, *, market: str | None = None, **extra: Any) -> SourceConfig:
    data: dict[str, Any] = {
        "id": sid,
        "name": extra.pop("name", sid.title()),
        "language": extra.pop("language", "en"),
        "source_type": "financial_news",
        "owner_group": sid,
        "reliability_score": 80,
        "rss_url": url,
        "market": market,
        "terms": "test",
        "rate_limit": {"min_fetch_interval_minutes": 0, "max_new_items_per_hour": 30},
        **extra,
    }
    return SourceConfig.model_validate(data)


WIRE_URL = "https://wire.example/rss"
MULTI_URL = "https://multi.example/rss"
BANK_URL = "https://bank.example/atom"


def default_sources() -> list[SourceConfig]:
    return [
        source("test-wire", WIRE_URL, name="Example Wire"),
        source("test-multi", MULTI_URL, name="Example Markets"),
        source(
            "test-bank",
            BANK_URL,
            market="macro",
            name="Example Central Bank",
            source_type="official_central_bank",
        ),
    ]


def make_config(sources: list[SourceConfig] | None = None, **publish: Any) -> AppConfig:
    """The real config/*.yaml with test sources (and optional publish settings)."""
    real = load_config(ROOT / "config", env={})
    config = real.model_copy(
        update={
            "sources": SourcesFile(sources=sources if sources is not None else default_sources()),
            # tests of Phase 4 switch them on themselves
            "calendar": real.calendar.model_copy(update={"enabled": False}),
        }
    )
    return config.with_publish(min_interval_seconds=0, **publish)


# ------------------------------------------------------------------------------- harness


@dataclass
class Harness:
    engine: AsyncEngine
    config: AppConfig
    clock: FakeClock
    server: FeedServer
    telegram: FakeTelegram
    http: httpx.AsyncClient
    mode: PublishMode = PublishMode.TEST
    output: list[str] = field(default_factory=list)
    robots: bool = False
    chat: ChatRef = TEST_CHANNEL
    ai: Any = None  # tests/fake_ai.FakeAI for the Phase 2 tests
    owner_id: int | None = None
    admin_ids: frozenset[int] = frozenset()
    edition_chats: dict[str, ChatRef] = field(default_factory=dict)
    prices: Any = None
    reference: Any = None

    def deps(self) -> Deps:
        http_cfg = self.config.pipeline.http
        resolver = StaticResolver({}, default=PUBLIC_IP)
        fetcher = SafeFetcher(
            self.http, UrlGuard(resolver, http_cfg.allowed_ports), http_cfg, sleep=no_sleep
        )
        return Deps(
            config=self.config,
            engine=self.engine,
            clock=self.clock,
            fetcher=fetcher,
            robots=RobotsChecker(fetcher, http_cfg.robots_user_agent) if self.robots else None,
            bot=self.telegram,
            target=Target(self.mode, self.chat),
            lock=DbRunLock(self.engine, self.clock),
            limiter=IntervalRateLimiter(0, sleep=no_sleep),
            out=self.output.append,
            ai=self.ai,
            owner_id=self.owner_id,
            admin_ids=self.admin_ids,
            sleep=no_sleep,
            edition_chats=self.edition_chats,
            prices=self.prices,
            reference=self.reference,
        )

    def pipeline(self) -> Pipeline:
        return Pipeline(self.deps())

    async def run(self, **opts: Any) -> RunSummary:
        return await self.pipeline().run_once(RunOptions(**opts))

    @asynccontextmanager
    async def repos(self) -> AsyncIterator[Repositories]:
        async with session_factory(self.engine)() as session:
            yield Repositories(session)


def first_feeds(server: FeedServer) -> None:
    """What the feeds hold at the first run (all of it becomes baseline)."""
    server.add(WIRE_URL, feed("wire.xml"))
    server.add(
        MULTI_URL,
        rss(
            [
                {
                    "title": "Baseline: gold prices already in the feed",
                    "link": "https://multi.example/n/0",
                }
            ]
        ),
    )
    server.add(BANK_URL, feed("atom.xml"), headers={"content-type": "application/atom+xml"})


OPEC = "OPEC+ agrees to raise oil output by 411,000 barrels a day"
RETAIL = "US retail sales rise 0.6% in November"
CPI_OTHER = "Eurozone inflation eases to 2.3% in October"
CPI_FA = "تورم بریتانیا در ماه نوامبر به ۱٫۹ درصد رسید"
HACK = "Crypto exchange Example hacked, $40 million in bitcoin stolen"
PUBLISHABLE = 4  # OPEC, RETAIL, CPI_OTHER, CPI_FA


def later_multi_items() -> list[dict[str, Any]]:
    """Arrive after the first run (on the multi-market feed)."""
    return [
        {"title": "Baseline: gold prices already in the feed", "link": "https://multi.example/n/0"},
        # exact duplicate: the same article URL as the wire's (tracking params differ)
        {
            "title": "Eurozone inflation eases to 2.1% in November",
            "link": "https://wire.example/news/euro-inflation?utm_campaign=multi",
            "guid": "m-1",
        },
        # near duplicate (title) of the wire's item, a different URL
        {
            "title": "The eurozone inflation eases to 2.1% in November",
            "link": "https://multi.example/n/2",
        },
        # NOT a duplicate: a different number
        {"title": CPI_OTHER, "link": "https://multi.example/n/3"},
        {
            "title": OPEC,
            "link": "https://multi.example/n/4",
            "desc": "Brent crude was little changed after the decision.",
        },
        {"title": RETAIL, "link": "https://multi.example/n/5"},
        {"title": CPI_FA, "link": "https://multi.example/n/6"},
        {
            "title": "Too old: oil inventories of last week",
            "link": "https://multi.example/n/7",
            "when": NOW - timedelta(days=7),
        },
        # sensitive: kept for the owner
        {"title": HACK, "link": "https://multi.example/n/8"},
        # never published
        {
            "title": "Claim the new token airdrop on Solana today",
            "link": "https://multi.example/n/9",
        },
        {
            "title": "Bitcoin technical analysis: 100-hour moving average in focus",
            "link": "https://multi.example/n/10",
        },
        {
            "title": "Star singer announces a world tour for next summer",
            "link": "https://multi.example/n/11",
        },
    ]


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    eng = create_engine(MEMORY_URL)
    await create_all(eng)
    yield eng
    await eng.dispose()


@pytest.fixture
async def harness(engine: AsyncEngine) -> AsyncIterator[Harness]:
    server = FeedServer()
    first_feeds(server)
    async with server.client() as http:
        yield Harness(
            engine=engine,
            config=make_config(),
            clock=FakeClock(),
            server=server,
            telegram=FakeTelegram(),
            http=http,
        )
