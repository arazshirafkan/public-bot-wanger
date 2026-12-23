"""HTTP: ``/health`` (acceptance 1, in-process) and the webhook's secret-token check (spec §9)."""

from __future__ import annotations

import json

import httpx
import pytest

from tests.conftest import Harness
from wanger_rapnews import PHASE
from wanger_rapnews.api.app import MAX_BODY_BYTES, SECRET_HEADER, create_app

SECRET = "s3cret_token-for-tests-0123456789"


def _client(h: Harness, *, webhook: bool = True) -> httpx.AsyncClient:
    app = create_app(
        stats=h.rt.stats,
        webhook=h.rt.webhook if webhook else None,
        webhook_secret=SECRET if webhook else None,
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://bot")


async def test_health_answers_without_secrets(h: Harness) -> None:
    async with _client(h) as client:
        response = await client.get("/health")
        head = await client.head("/health")
    assert response.status_code == 200 and head.status_code == 200
    body = response.json()
    assert body["status"] == "ok" and body["database"] == "ok" and body["phase"] == PHASE
    assert body["paused"] is False
    assert set(body["heartbeats"]) == {"app", "worker", "scheduler"}
    text = response.text.lower()
    assert "token" not in text and "postgres" not in text


async def test_health_is_503_when_the_database_is_down(h: Harness) -> None:
    h.rt.db.tx = lambda: _Broken()  # type: ignore[method-assign]
    async with _client(h) as client:
        response = await client.get("/health")
    assert response.status_code == 503
    assert response.json()["database"].startswith("error")


class _Broken:
    async def __aenter__(self) -> None:
        raise ConnectionError("database down")

    async def __aexit__(self, *args: object) -> None:
        return None


async def test_webhook_needs_the_secret_token(ready: Harness) -> None:
    h = ready
    update = h.u.post(h.source(), 10, text="از وبهوک")
    async with _client(h) as client:
        missing = await client.post("/telegram/webhook", json=update)
        wrong = await client.post("/telegram/webhook", json=update,
                                  headers={SECRET_HEADER: "wrong"})  # fmt: skip
        assert missing.status_code == 401 and wrong.status_code == 401
        async with h.rt.db.tx() as repos:
            assert await repos.updates.count_pending() == 0  # nothing stored
        ok = await client.post("/telegram/webhook", json=update, headers={SECRET_HEADER: SECRET})
        again = await client.post("/telegram/webhook", json=update, headers={SECRET_HEADER: SECRET})
    assert ok.status_code == 200 and again.status_code == 200  # a retry by Telegram is fine
    await h.run()
    assert len(h.destination()) == 1


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (b"not json", 400),
        (b"[1, 2]", 400),
        (b'{"update_id": "x"}', 400),
        (b'{"update_id": -1}', 400),
        (json.dumps({"update_id": 1, "x": "y" * (MAX_BODY_BYTES + 10)}).encode(), 413),
    ],
)
async def test_webhook_validates_the_body(h: Harness, body: bytes, status: int) -> None:
    async with _client(h) as client:
        response = await client.post(
            "/telegram/webhook",
            content=body,
            headers={SECRET_HEADER: SECRET, "content-type": "application/json"},
        )
    assert response.status_code == status


async def test_no_webhook_route_in_polling_mode(h: Harness) -> None:
    async with _client(h, webhook=False) as client:
        response = await client.post("/telegram/webhook", json={"update_id": 1})
        docs = await client.get("/docs")
    assert response.status_code in (404, 405)
    assert docs.status_code == 404  # no API pages


async def test_webhook_store_failure_is_503_so_telegram_retries(h: Harness) -> None:
    async def failing(payload: dict[str, object]) -> bool:
        raise ConnectionError("db down")

    h.rt.webhook.receive = failing  # type: ignore[method-assign]
    async with _client(h) as client:
        response = await client.post(
            "/telegram/webhook", json={"update_id": 5}, headers={SECRET_HEADER: SECRET}
        )
    assert response.status_code == 503
