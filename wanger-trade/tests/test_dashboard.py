"""The read-only dashboard and its API."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from wanger_trade.api.app import create_app
from wanger_trade.serve import Server
from wanger_trade.services.pipeline import Deps

from .conftest import OWNER_ID, Harness
from .fake_ai import FakeAI
from .test_phase2_pipeline import news_run

TOKEN = "t" * 24
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ROUTES = ("overview", "articles", "stories", "sources", "ai", "trending")


@asynccontextmanager
async def client(h: Harness) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(h.config, h.engine, SecretStr(TOKEN), h.clock)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://dashboard") as http:
        yield http


async def test_nothing_without_the_token(harness: Harness) -> None:
    async with client(harness) as http:
        for route in ROUTES:
            for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}):
                assert (await http.get(f"/api/{route}", headers=headers)).status_code == 401
            assert (await http.post(f"/api/{route}", headers=AUTH)).status_code == 405  # read-only
        for path in ("/docs", "/openapi.json", "/redoc"):
            assert (await http.get(path)).status_code == 404
        page = await http.get("/")
    assert (
        page.status_code == 200 and "script-src 'self'" in page.headers["content-security-policy"]
    )
    assert TOKEN not in page.text and "<script>" not in page.text
    with pytest.raises(ValueError, match="16"):
        create_app(harness.config, harness.engine, SecretStr("short"), harness.clock)


async def test_the_data(harness: Harness) -> None:
    h = harness
    h.ai, h.owner_id, h.admin_ids = FakeAI(), OWNER_ID, frozenset({OWNER_ID})
    await news_run(h)
    async with client(h) as http:

        async def get(path: str) -> Any:
            response = await http.get(f"/api/{path}", headers=AUTH)
            assert response.status_code == 200, response.text
            return response.json()

        overview = await get("overview")
        assert overview["posts_24h"]["news"] >= 1 and overview["markets_24h"]["اقتصاد کلان"] >= 1
        assert overview["paused"] is False and overview["server_seconds_ago"] is None
        waiting = await get("articles")
        assert waiting and all(row["reason"] and "content" not in row for row in waiting)
        assert await get("articles?status=published")
        assert (await http.get("/api/articles?status=baseline", headers=AUTH)).status_code == 400
        assert (await http.get("/api/articles?status=x", headers=AUTH)).status_code == 422
        assert (await get("stories"))[0]["independent_sources"] >= 1
        assert {s["id"] for s in await get("sources")} == {"test-wire", "test-multi", "test-bank"}
        assert {row["operation"] for row in await get("ai")} >= {"summarize", "verify"}
        assert await get("trending") == []


async def test_a_dashboard_that_cannot_start_never_stops_the_news(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uvicorn

    async def busy(self: Any, sockets: Any = None) -> None:
        raise SystemExit(1)

    monkeypatch.setattr(uvicorn.Server, "serve", busy)

    @asynccontextmanager
    async def factory() -> AsyncIterator[Deps]:
        yield harness.deps()

    server = Server(
        harness.config,
        factory,
        harness.engine,
        clock=harness.clock,
        out=harness.output.append,
        interval_seconds=0.01,
        dashboard_token=SecretStr(TOKEN),
    )
    task = asyncio.create_task(server.run())
    async with asyncio.timeout(10):
        while server.runs < 2:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert any("dashboard on port" in o for o in harness.output)
