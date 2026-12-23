"""Shared test helpers. Everything is offline: feeds come from fixtures through httpx.MockTransport,
DNS from a static resolver, Telegram from FakeTelegram, the database is in-memory SQLite (or a
real PostgreSQL for the tests marked ``postgres``)."""

from __future__ import annotations

import functools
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

from wanger_gaming.adapters.http.fetcher import SafeFetcher
from wanger_gaming.adapters.http.robots import RobotsChecker
from wanger_gaming.adapters.http.ssrf import StaticResolver, UrlGuard
from wanger_gaming.adapters.telegram.client import TelegramNotSent, TelegramUncertain
from wanger_gaming.config.loader import load_config
from wanger_gaming.config.models import AppConfig, SourceConfig, SourcesFile
from wanger_gaming.db.engine import MEMORY_URL, create_all, create_engine, session_factory
from wanger_gaming.db.repositories import Repositories
from wanger_gaming.domain.chatref import ChatRef
from wanger_gaming.domain.enums import PublishMode
from wanger_gaming.services.coordination import DbRunLock, IntervalRateLimiter
from wanger_gaming.services.pipeline import Deps, Pipeline, RunOptions, RunSummary
from wanger_gaming.services.targets import Target

from .fake_ai import FakeAI

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
TEST_CHANNEL = ChatRef.parse("-1001234567890")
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
    updates: list[dict[str, Any]] = field(default_factory=list)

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
            return {"id": 42, "username": "wanger_gaming_bot"}
        if method == "getChatMember":
            return {"status": self.member_status, "can_post_messages": self.can_post}
        if method == "getUpdates":
            return [u for u in self.updates if u["update_id"] >= payload.get("offset", 0)][:100]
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


def source(sid: str, url: str, **extra: Any) -> SourceConfig:
    data: dict[str, Any] = {
        "id": sid,
        "name": extra.pop("name", sid.title()),
        "language": extra.pop("language", "en"),
        "source_type": "specialized_media",
        "scope": "gaming",
        "reliability_score": 80,
        "rss_url": url,
        "rate_limit": {"min_fetch_interval_minutes": 0, "max_new_items_per_hour": 30},
        **extra,
    }
    return SourceConfig.model_validate(data)


GAMES_URL = "https://games.example/rss"
MIXED_URL = "https://mixed.example/rss"
OFFICIAL_URL = "https://platform.example/atom"


def default_sources() -> list[SourceConfig]:
    return [
        source("test-games", GAMES_URL, name="Example Games"),
        source("test-mixed", MIXED_URL, name="Example Mixed", scope="mixed"),
        source(
            "test-official",
            OFFICIAL_URL,
            name="Example Platform",
            source_type="official_platform",
        ),
    ]


@functools.cache
def real_config() -> AppConfig:
    return load_config(ROOT / "config", env={})


def make_config(sources: list[SourceConfig] | None = None, **publish: Any) -> AppConfig:
    """The real config/*.yaml with test sources (and optional publish settings)."""
    real = real_config()  # read once: every change below is a copy
    config = real.model_copy(
        update={
            "sources": SourcesFile(sources=sources if sources is not None else default_sources())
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
    ai: FakeAI | None = None
    channels: dict[str, ChatRef] = field(default_factory=dict)
    owner_id: int | None = None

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
            bot=None if self.mode is PublishMode.DRY_RUN else self.telegram,
            target=Target(
                self.mode, None if self.mode is PublishMode.MAIN else TEST_CHANNEL, self.channels
            ),
            lock=DbRunLock(self.engine, self.clock),
            limiter=IntervalRateLimiter(0, sleep=no_sleep),
            out=self.output.append,
            ai=self.ai,
            ai_sleep=no_sleep,
            owner_id=self.owner_id,
            admin_ids=frozenset() if self.owner_id is None else frozenset({self.owner_id}),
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
    server.add(GAMES_URL, feed("games.xml"))
    server.add(
        MIXED_URL,
        rss(
            [
                {
                    "title": "Baseline game item already in the feed",
                    "link": "https://mixed.example/n/0",
                }
            ]
        ),
    )
    server.add(OFFICIAL_URL, feed("atom.xml"), headers={"content-type": "application/atom+xml"})


def later_items() -> list[dict[str, Any]]:
    """Arrive after the first run, on the mixed feed. Exactly four of them may be published."""
    return [
        {"title": "Baseline game item already in the feed", "link": "https://mixed.example/n/0"},
        # exact duplicate: the same article URL as the games feed's (tracking params differ)
        {
            "title": "Hollow Knight: Silksong gets free DLC Steelslayer in 2027",
            "link": "https://games.example/news/silksong-dlc?utm_campaign=mixed&ref=x",
            "guid": "m-1",
        },
        # near duplicate (title) of the games feed's item, a different URL
        {
            "title": "Hollow Knight Silksong gets a free DLC Steelslayer in 2027",
            "link": "https://mixed.example/n/2",
        },
        # NOT a duplicate: a different year
        {
            "title": "Hollow Knight: Silksong gets free DLC Steelslayer in 2028",
            "link": "https://mixed.example/n/3",
        },
        {
            "title": "Fable delayed to February 2027 on PS5 and Xbox Series X",
            "link": "https://mixed.example/n/4",
            "desc": "Playground Games needs more time for the game.",
        },
        {
            "title": "A tiny studio announces its first co-op game",
            "link": "https://mixed.example/n/5",
        },
        {
            "title": "Mortal Shell 2 sales top 1 million copies on Steam",
            "link": "https://mixed.example/n/6",
        },
        {
            "title": "Too old: a game story from last week",
            "link": "https://mixed.example/n/7",
            "when": NOW - timedelta(days=7),
        },
        # never published: a film, a guide, a sensitive story, piracy
        {"title": "Avengers: Doomsday hits $1 billion", "link": "https://mixed.example/n/8"},
        {"title": "GTA 6 guide: all gun locations", "link": "https://mixed.example/n/9"},
        {"title": "Fable studio lays off 50 people", "link": "https://mixed.example/n/10"},
        {"title": "GTA 6 PC torrent is online", "link": "https://mixed.example/n/11"},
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
