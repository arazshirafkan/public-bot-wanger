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

from tests.fake_ai import FakeAI
from wanger_study.config.loader import load_config
from wanger_study.config.models import AppConfig, SourceConfig, SourcesFile
from wanger_study.core.chatref import ChatRef
from wanger_study.core.db_engine import MEMORY_URL, create_all, create_engine, session_factory
from wanger_study.core.http.fetcher import SafeFetcher
from wanger_study.core.http.robots import RobotsChecker
from wanger_study.core.http.ssrf import StaticResolver, UrlGuard
from wanger_study.core.mother import MotherBot
from wanger_study.core.telegram.client import TelegramNotSent, TelegramUncertain
from wanger_study.db.repositories import Repositories
from wanger_study.domain.enums import PublishMode
from wanger_study.services.coordination import DbRunLock, IntervalRateLimiter
from wanger_study.services.pipeline import Deps, Pipeline, RunOptions, RunSummary
from wanger_study.services.publish import Target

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
    update_id: int = 0
    member_status: str = "administrator"
    can_post: bool = True
    updates: list[dict[str, Any]] = field(default_factory=list)
    #: what getChat answers, by chat id; members of those chats
    chats: dict[Any, dict[str, Any]] = field(default_factory=dict)
    members: set[tuple[Any, int]] = field(default_factory=set)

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
        if method == "getUpdates":
            offset = payload.get("offset", 0)
            self.updates = [u for u in self.updates if u["update_id"] >= offset]
            return self.updates[: payload.get("limit", 100)]
        if method == "copyMessage":
            self.next_id += 1
            return {"message_id": self.next_id}
        if method == "getChat":
            if payload["chat_id"] not in self.chats:
                raise not_sent(400, "Bad Request: chat not found")
            return self.chats[payload["chat_id"]]
        if method in ("editMessageReplyMarkup", "answerCallbackQuery", "editMessageText"):
            return True
        if method == "getMe":
            return {"id": 42, "username": "wanger_study_bot"}
        if method == "getChatMember" and payload["user_id"] != 42:
            joined = (payload["chat_id"], payload["user_id"]) in self.members
            return {"status": "member" if joined else "left"}
        if method == "getChatMember":
            return {"status": self.member_status, "can_post_messages": self.can_post}
        raise AssertionError(f"unexpected method {method}")

    def sent(self) -> list[dict[str, Any]]:
        """Posts in the channel."""
        return [p for p in self._messages() if not _private(p)]

    def private(self) -> list[dict[str, Any]]:
        """Messages to people (cards, answers of the panel)."""
        return [p for p in self._messages() if _private(p)]

    def _messages(self) -> list[dict[str, Any]]:
        return [p for m, p in self.calls if m == "sendMessage"]

    def tap(self, data: str, user: int) -> None:
        self._update(
            callback_query={
                "id": "q",
                "from": {"id": user, "is_bot": False, "first_name": "Sara"},
                "message": {"message_id": 7, "date": 0, "chat": {"id": user, "type": "private"}},
                "data": data,
            }
        )

    def write(self, text: str, user: int, reply_to: int | None = None) -> None:
        chat = {"id": user, "type": "private"}
        message: dict[str, Any] = {
            "message_id": 5,
            "date": 0,
            "chat": chat,
            "from": {"id": user, "is_bot": False, "first_name": "Sara"},
            "text": text,
        }
        if reply_to is not None:
            message["reply_to_message"] = {"message_id": reply_to, "date": 0, "chat": chat}
        self._update(message=message)

    def _update(self, **content: Any) -> None:
        self.update_id += 1
        self.updates.append({"update_id": self.update_id, **content})

    def fail(self, method: str, exc: Exception) -> None:
        self.failures.setdefault(method, []).append(exc)


def _private(payload: dict[str, Any]) -> bool:
    return isinstance(payload["chat_id"], int) and payload["chat_id"] > 0


def not_sent(code: int = 400, description: str = "Bad Request") -> TelegramNotSent:
    return TelegramNotSent(f"{code} {description}", code=code, description=description)


def uncertain() -> TelegramUncertain:
    return TelegramUncertain("sendMessage: ReadTimeout")


# ------------------------------------------------------------------------------- config


def source(sid: str, url: str, **extra: Any) -> SourceConfig:
    """An official university in the UK unless ``extra`` says otherwise."""
    data: dict[str, Any] = {
        "id": sid,
        "name": sid.title(),
        "language": "en",
        "country": "GB",
        "source_type": "official_university",
        "owner_group": sid,
        "reliability_score": 80,
        "rss_url": url,
        "excerpt": True,
        "terms": "test",
        "rate_limit": {"min_fetch_interval_minutes": 0, "max_new_items_per_hour": 30},
        **extra,
    }
    return SourceConfig.model_validate(data)


UNI_URL = "https://uni.example/rss"
FUND_URL = "https://fund.example/rss"
GOV_URL = "https://gov.example/atom"


def default_sources() -> list[SourceConfig]:
    return [
        source("test-uni", UNI_URL, name="Example University"),
        source(
            "test-fund",
            FUND_URL,
            name="Example Scholarship Agency",
            country="DE",
            source_type="official_scholarship",
        ),
        source("test-gov", GOV_URL, name="Example Home Office", source_type="official_government"),
    ]


def make_config(sources: list[SourceConfig] | None = None, **publish: Any) -> AppConfig:
    """The real config/*.yaml with test sources (and optional publish settings)."""
    real = load_config(ROOT / "config", env={})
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
    mother: MotherBot | None = None
    owner_id: int | None = None
    admin_ids: frozenset[int] = frozenset()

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
            target=Target(self.mode, TEST_CHANNEL),
            lock=DbRunLock(self.engine, self.clock),
            limiter=IntervalRateLimiter(0, sleep=no_sleep),
            out=self.output.append,
            ai=self.ai,
            mother=self.mother,
            owner_id=self.owner_id,
            admin_ids=self.admin_ids,
            sleep=no_sleep,
        )

    def pipeline(self) -> Pipeline:
        return Pipeline(self.deps())

    async def run(self, **opts: Any) -> RunSummary:
        return await self.pipeline().run_once(RunOptions(**opts))

    @asynccontextmanager
    async def repos(self) -> AsyncIterator[Repositories]:
        async with session_factory(self.engine)() as session:
            yield Repositories(session)


BASELINE = "Baseline: scholarship already in the feed"


def first_feeds(server: FeedServer) -> None:
    """What the feeds hold at the first run (all of it becomes baseline)."""
    server.add(UNI_URL, feed("wire.xml"))
    server.add(FUND_URL, rss([{"title": BASELINE, "link": "https://fund.example/n/0"}]))
    server.add(GOV_URL, feed("atom.xml"), headers={"content-type": "application/atom+xml"})


FULL = "Fully funded master's scholarships for international students"
ROLLING = "Applications open: rolling admission to the English master's programmes"
FEES = "University announces tuition fees for 2027"
PERSIAN = "فراخوان بورسیه دکتری دانشگاه نمونه"
VISA = "Germany changes student visa rules"
AMBIGUOUS = "Research master scholarship: apply now"
OVER = "Summer scholarship: last call to apply now"
FEE = "Dream scholarship: apply now"
PUBLISHABLE = 4  # FULL, ROLLING, FEES, PERSIAN


def later_items() -> list[dict[str, Any]]:
    """Arrive after the first run (on the scholarship agency's feed)."""
    url = "https://fund.example/n/"
    return [
        {"title": BASELINE, "link": url + "0"},
        # exact duplicate: the university's own article URL (tracking params differ), same deadline
        {
            "title": "Applications open for the Example Master's Scholarship 2027",
            "link": "https://uni.example/news/masters-scholarship?utm_campaign=x",
            "guid": "f-1",
            "desc": "Application deadline: 31 March 2027.",
        },
        # near duplicate (title) of the other university item, another URL, same deadline
        {
            "title": "The PhD studentships in computer science: apply now",
            "link": url + "2",
            "desc": "Applications close on 15 February 2027 at 17:00 GMT.",
        },
        {
            "title": FULL,
            "link": url + "3",
            "desc": "The scholarship covers full tuition and a monthly stipend of 992 euros. "
            "Applicants must have a bachelor's degree. Iranian citizens are eligible. "
            "The application deadline is 31 January 2027, 23:59 CET.",
        },
        {"title": ROLLING, "link": url + "4", "desc": "There is no fixed closing date."},
        {"title": FEES, "link": url + "5", "desc": "International students pay 3,000 euros."},
        {"title": PERSIAN, "link": url + "6", "desc": "مهلت ثبت نام: ۱۵ ژانویهٔ ۲۰۲۷"},
        {
            "title": "Too old: applications for the scholarship are open",
            "link": url + "7",
            "when": NOW - timedelta(days=7),
        },
        # kept for the owner
        {"title": VISA, "link": url + "8"},
        {"title": AMBIGUOUS, "link": url + "9", "desc": "Application deadline: 03/04/2027."},
        # never published
        {"title": OVER, "link": url + "10", "desc": "Application deadline: 1 December 2026."},
        {"title": FEE, "link": url + "11", "desc": "Pay a processing fee of $50 to apply."},
        {"title": "Star singer opens the new campus theatre", "link": url + "12"},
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
