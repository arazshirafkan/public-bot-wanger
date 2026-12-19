"""Phase 7: extra channels and languages (editions), recommendation, the always-on server
(heartbeat, standby) and the read-only dashboard API."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from pydantic import SecretStr, ValidationError

from wanger_sports.api.app import create_app
from wanger_sports.config.models import ChannelRoute, ChannelsFile
from wanger_sports.db.engine import create_all, create_engine
from wanger_sports.db.tables import AIRun, Summary
from wanger_sports.domain import localize as loc
from wanger_sports.domain.chatref import ChatRef
from wanger_sports.domain.enums import RunStatus
from wanger_sports.domain.recommend import Candidate, recommend
from wanger_sports.domain.routing import ItemFacts, matches
from wanger_sports.domain.server import Heartbeat
from wanger_sports.formatting.templates_i18n import render_localized_post
from wanger_sports.runtime import edition_chats
from wanger_sports.serve import Server
from wanger_sports.services.pipeline import Deps
from wanger_sports.services.server import HEARTBEAT_KEY, read_heartbeat, write_heartbeat

from .conftest import (
    OWNER_ID,
    FakeClock,
    FakeTelegram,
    FeedServer,
    Harness,
    make_config,
    rss,
    source,
)
from .fake_ai import FakeAI

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)

# ------------------------------------------------------------------ pure


def route(**kw: Any) -> ChannelRoute:
    return ChannelRoute.model_validate(
        {"id": "c1", "name": "C", "chat_env": "WANGER_SPORTS_X", **kw}
    )


def facts(**kw: Any) -> ItemFacts:
    base = dict(
        sport="football",
        competition="premier_league",
        event_type="transfer",
        importance=70,
        confidence=80,
        breaking=False,
    )
    return ItemFacts(**{**base, **kw})


def test_routing() -> None:
    assert matches(route(), facts())
    assert not matches(route(enabled=False), facts())
    assert not matches(route(sports=["tennis"]), facts())
    assert matches(route(competitions=["premier_league"]), facts())
    assert not matches(route(event_types=["injury"]), facts())
    assert not matches(route(min_importance=80), facts())
    assert not matches(route(min_confidence=90), facts())
    assert not matches(route(breaking_only=True), facts())
    assert matches(route(breaking_only=True), facts(breaking=True))
    with pytest.raises(ValidationError):
        route(min_confidence=40)  # never below the main channel's floor
    with pytest.raises(ValidationError):
        route(chat_env="TELEGRAM_CHAT")  # only this bot's own variables
    with pytest.raises(ValidationError):
        ChannelsFile.model_validate(
            {
                "channels": [
                    {"id": "aa", "name": "A", "chat_env": "WANGER_SPORTS_A"},
                    {"id": "bb", "name": "B", "chat_env": "WANGER_SPORTS_A"},
                ]
            }
        )


def test_channel_config_references_and_env() -> None:
    config = make_config()
    bad = ChannelsFile.model_validate(
        {
            "channels": [
                {"id": "aa", "name": "A", "chat_env": "WANGER_SPORTS_A", "sports": ["quidditch"]}
            ]
        }
    )
    with pytest.raises(ValidationError):
        type(config).model_validate({**config.model_dump(), "channels": bad.model_dump()})
    real = make_config()
    assert {c.id for c in real.channels.channels} == {"football-fa", "english", "transfers"}
    assert not any(c.enabled for c in real.channels.channels)  # off until the owner says so
    on = real.model_copy(
        update={
            "channels": ChannelsFile(
                channels=[c.model_copy(update={"enabled": True}) for c in real.channels.channels]
            )
        }
    )
    chats = edition_chats(on, {"WANGER_SPORTS_EN_CHANNEL_ID": "@wanger_en", "OTHER": "x"})
    assert chats == {"english": ChatRef.parse("@wanger_en")}


def test_recommend() -> None:
    def c(sid: int, names: set[str], imp: int = 50, hours: float = 1) -> Candidate:
        return Candidate(sid, f"s{sid}", frozenset(names), imp, NOW - timedelta(hours=hours))

    found = recommend(
        {"kane", "bayern"},
        [c(1, {"kane"}), c(2, {"kane", "bayern"}), c(3, {"salah"}), c(4, {"bayern"}, 99, 200)],
        NOW,
        exclude=[1],
    )
    assert [r.candidate.story_id for r in found] == [2, 4]
    assert found[0].shared == ("bayern", "kane")


def test_localize_check() -> None:
    allowed = "کین با قرارداد ۴ ساله به بایرن رفت؛ مبلغ ۱۰۰ میلیون یورو. 1,000 fans"
    ok = loc.check(
        "Kane joins Bayern",
        "A 4-year deal, 100 million euros; 1000 fans.",
        allowed_text=allowed,
        max_title=100,
        max_summary=300,
    )
    assert ok == ""
    assert loc.check(
        "Kane", "A 5-year deal", allowed_text=allowed, max_title=100, max_summary=300
    ).startswith("new_numbers:")
    assert loc.check("", "x", allowed_text="", max_title=10, max_summary=10) == "empty"
    assert loc.check("t" * 20, "x", allowed_text="", max_title=10, max_summary=10) == "too_long"


def test_localized_post_escapes_and_limits() -> None:
    text = render_localized_post(
        language="en",
        title="A <b>bold</b> & claim",
        summary="x" * 5000,
        source_name="BBC <Sport>",
        url="https://bbc.example/a?b=1&c=2",
        breaking=True,
        limit=1000,
    )
    assert "&lt;b&gt;bold&lt;/b&gt; &amp; claim" in text and "BREAKING" in text
    assert "BBC &lt;Sport&gt;" in text and 'href="https://bbc.example/a?b=1&amp;c=2"' in text
    assert len(text) <= 1000
    ar = render_localized_post(
        language="ar", title="t", summary="s", source_name="n", url="https://x.example"
    )
    assert "المصدر" in ar


# ------------------------------------------------------------------ pipeline

A_URL = "https://a.example/rss"
KANE = {
    "event_type": "team_news",
    "entities": [{"fa": "کین", "original": "Kane", "type": "player"}],
    "importance": {"significance": 6, "stage": 6, "international_scope": 6, "rarity": 6},
}


def channels(*routes: dict[str, Any]) -> ChannelsFile:
    return ChannelsFile.model_validate({"channels": list(routes)})


@asynccontextmanager
async def harness_on(engine: Any) -> AsyncIterator[Harness]:
    server = FeedServer()
    server.add(A_URL, rss([{"title": "Baseline", "link": "https://n.example/b"}]))
    async with server.client() as http:
        config = make_config([source("src-a", A_URL, sport="football", name="SRC-A", priority=100)])
        config = config.model_copy(
            update={
                "channels": channels(
                    {
                        "id": "football-fa",
                        "name": "F",
                        "chat_env": "WANGER_SPORTS_F",
                        "sports": ["football"],
                    },
                    {"id": "english", "name": "E", "chat_env": "WANGER_SPORTS_E", "language": "en"},
                )
            }
        )
        harness = Harness(
            engine=engine,
            config=config,
            clock=FakeClock(),
            server=server,
            telegram=FakeTelegram(),
            http=http,
            ai=FakeAI(drafts={"Kane": KANE}),
        )
        assert (await harness.run()).status is RunStatus.OK
        yield harness


@pytest.fixture
async def h(engine: Any) -> AsyncIterator[Harness]:
    async with harness_on(engine) as harness:
        yield harness


@pytest.fixture
async def h_file(tmp_path: Any) -> AsyncIterator[Harness]:
    """A file database: the server's loops use several connections at once, as on PostgreSQL
    (the shared in-memory connection of the other tests cannot hold two transactions)."""
    eng = create_engine(f"sqlite:///{tmp_path / 'server.db'}")
    await create_all(eng)
    try:
        async with harness_on(eng) as harness:
            yield harness
    finally:
        await eng.dispose()


def channel(h: Harness) -> list[str]:
    chat = h.chat.api_value if h.chat else ""
    return [p["text"] for p in h.telegram.sent() if p["chat_id"] == chat]


async def publish(h: Harness, *items: dict[str, Any]) -> None:
    h.server.add(A_URL, rss(list(items)))
    h.clock.advance(minutes=15)
    assert (await h.run()).status is RunStatus.OK


async def test_editions_in_test_mode(h: Harness) -> None:
    ai = h.ai
    assert isinstance(ai, FakeAI)
    await publish(
        h, {"title": "Bayern sign Kane on a four-year deal", "link": "https://n.example/1"}
    )
    posts = channel(h)
    assert len(posts) == 3  # the main post, the Persian channel's copy, the English edition
    main, *editions = posts
    assert main in editions  # the Persian channel gets the very same post
    english = next(p for p in editions if p != main)
    assert "Source:" in english and "https://n.example/1" in english
    assert ai.count("localize") == 1
    h.clock.advance(minutes=5)
    await h.run()
    assert len(channel(h)) == 3  # never twice
    assert ai.count("localize") == 1  # never translated twice
    async with h.repos() as repos:
        runs = (
            await repos.session.scalars(sa.select(AIRun).where(AIRun.operation == "localize"))
        ).all()
        stored = (
            await repos.session.scalars(sa.select(Summary).where(Summary.language == "en"))
        ).all()
    assert len(runs) == 1 and runs[0].status == "ok"
    assert len(stored) == 1 and stored[0].valid


async def test_localization_with_new_numbers_is_not_published(h: Harness) -> None:
    ai = h.ai
    assert isinstance(ai, FakeAI)
    ai.localized["کین"] = {"title": "Kane signs", "summary": "A deal worth 250 million euros."}
    ai.localized[""] = {"title": "Kane signs", "summary": "A deal worth 250 million euros."}
    await publish(
        h, {"title": "Bayern sign Kane on a four-year deal", "link": "https://n.example/1"}
    )
    posts = channel(h)
    assert len(posts) == 2 and not any("Source:" in p for p in posts)
    async with h.repos() as repos:
        stored = (
            await repos.session.scalars(sa.select(Summary).where(Summary.language == "en"))
        ).one()
    assert not stored.valid and stored.guard == {"localize_check": "new_numbers:250"}


async def test_editions_paused_and_main_mode_needs_chat(h: Harness) -> None:
    h.telegram.updates = [
        {
            "update_id": 1,
            "message": {
                "message_id": 1,
                "date": 1,
                "chat": {"id": OWNER_ID, "type": "private"},
                "from": {"id": OWNER_ID, "first_name": "O"},
                "text": "/pause",
            },
        }
    ]
    h.clock.advance(minutes=1)
    await h.run()
    await publish(
        h, {"title": "Bayern sign Kane on a four-year deal", "link": "https://n.example/1"}
    )
    assert channel(h) == []


async def test_recommend_command(h: Harness) -> None:
    await publish(
        h, {"title": "Bayern sign Kane on a four-year deal", "link": "https://n.example/1"}
    )
    h.telegram.updates = [
        {
            "update_id": 7,
            "message": {
                "message_id": 7,
                "date": 1,
                "chat": {"id": OWNER_ID, "type": "private"},
                "from": {"id": OWNER_ID, "first_name": "O"},
                "text": "/recommend Kane",
            },
        }
    ]
    h.clock.advance(minutes=5)
    await h.run()
    answers = [p["text"] for p in h.telegram.sent() if p["chat_id"] == OWNER_ID]
    assert any("🧭" in a and "https://n.example/1" in a for a in answers)


# ------------------------------------------------------------------ server, standby


async def test_standby_while_the_server_is_alive(h: Harness) -> None:
    async with h.repos() as repos:
        await write_heartbeat(repos, Heartbeat(at=h.clock.now(), host="vm"))
    assert (await h.run(trigger="cron")).status is RunStatus.STANDBY
    assert (await h.run(trigger="manual")).status is RunStatus.OK  # a person's run still runs
    h.clock.advance(minutes=10)  # the server died: Actions takes over
    assert (await h.run(trigger="cron")).status is RunStatus.OK


async def test_server_heartbeat_runs_and_clean_stop(h_file: Harness) -> None:
    h = h_file

    @asynccontextmanager
    async def factory() -> AsyncIterator[Deps]:
        yield h.deps()

    lines: list[str] = []
    server = Server(
        h.config,
        factory,
        h.engine,
        clock=h.clock,
        out=lines.append,
        interval_seconds=0.05,
        heartbeat_seconds=0.05,
    )
    task = asyncio.create_task(server.run())
    for _ in range(100):
        await asyncio.sleep(0.05)
        if server.runs >= 2:
            break
    async with h.repos() as repos:
        beat = await read_heartbeat(repos)
    assert server.runs >= 2 and beat is not None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with h.repos() as repos:
        assert await read_heartbeat(repos) is None  # cleared: Actions takes over at once
        assert (await repos.settings.get(HEARTBEAT_KEY))["stopped"] is True
    assert any("dashboard off" in line for line in lines)


# ------------------------------------------------------------------ dashboard API

TOKEN = "t" * 24


async def test_dashboard_api(h: Harness) -> None:
    await publish(
        h, {"title": "Bayern sign Kane on a four-year deal", "link": "https://n.example/1"}
    )
    app = create_app(h.config, h.engine, SecretStr(TOKEN), h.clock)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        page = await client.get("/")
        assert page.status_code == 200 and "Wanger Sports" in page.text
        assert "script-src 'self'" in page.headers["content-security-policy"]
        assert (await client.get("/api/overview")).status_code == 401
        bad = {"Authorization": "Bearer " + "x" * 24}
        assert (await client.get("/api/overview", headers=bad)).status_code == 401
        response = await client.get("/api/overview", headers=auth)
        overview = response.json()
        assert overview["posts_24h"]["news"] == 1 and overview["phase"] == 7
        published = (await client.get("/api/articles?status=published", headers=auth)).json()
        assert published and published[0]["url"] == "https://n.example/1"
        assert (await client.get("/api/articles?status=x", headers=auth)).status_code == 400
        for path in ("/api/stories", "/api/sources", "/api/ai", "/api/trending"):
            assert (await client.get(path, headers=auth)).status_code == 200, path
        rec = await client.get("/api/recommend?names=Kane", headers=auth)
        assert rec.status_code == 200 and rec.json()[0]["url"] == "https://n.example/1"
        assert (await client.post("/api/overview", headers=auth)).status_code == 405  # read-only
    with pytest.raises(ValueError):
        create_app(h.config, h.engine, SecretStr("short"), h.clock)
