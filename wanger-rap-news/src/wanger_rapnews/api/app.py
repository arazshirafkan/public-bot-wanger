"""HTTP (FastAPI): ``GET /health``, in webhook mode the Telegram webhook, and (Phase 6, D-49) the
read-only dashboard under ``/dashboard`` when its token is set (``api/dashboard.py``).

The webhook is checked before anything else: Telegram sends the ``secret_token`` given to
setWebhook in ``X-Telegram-Bot-Api-Secret-Token``; a request without the right value is refused
(constant-time comparison). The body is size-limited and must be one JSON update. It is STORED
before the 200 answer (Telegram retries until it gets a 2xx), and handled by the worker — a slow
or failing handler can never make Telegram resend or lose an update. No docs/OpenAPI pages.
"""

from __future__ import annotations

import hmac
import json
import logging
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from wanger_rapnews.ingestion.adapter import BotApiWebhook
from wanger_rapnews.observability.metrics import StatsService

if TYPE_CHECKING:
    from wanger_rapnews.api.dashboard import Dashboard

log = logging.getLogger("wanger_rapnews.api")

SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"  # noqa: S105 — a header name
#: a Telegram update is a few KB; a forwarded album item with long entities stays far below this
MAX_BODY_BYTES = 1_000_000


class BodyTooLarge(Exception):
    pass


async def _read_limited(request: Request, limit: int) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise BodyTooLarge
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise BodyTooLarge
    return bytes(body)


def parse_update(body: bytes) -> dict[str, Any] | None:
    """One JSON object with a non-negative integer ``update_id``, else None."""
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    update_id = data.get("update_id")
    if not isinstance(update_id, int) or isinstance(update_id, bool) or update_id < 0:
        return None
    return data


def create_app(
    *,
    stats: StatsService,
    webhook: BotApiWebhook | None = None,
    webhook_path: str = "/telegram/webhook",
    webhook_secret: str | None = None,
    dashboard: Dashboard | None = None,
) -> FastAPI:
    """``webhook`` and ``webhook_secret`` both set = webhook mode; otherwise no webhook route.
    ``dashboard`` (Phase 6): its routes under ``/dashboard``; None = no such route (404)."""
    app = FastAPI(title="wanger-rap-news", docs_url=None, redoc_url=None, openapi_url=None)
    if dashboard is not None:
        app.include_router(dashboard.router)

    @app.api_route("/health", methods=["GET", "HEAD"])
    async def health() -> JSONResponse:
        ok, body = await stats.health()
        return JSONResponse(body, status_code=200 if ok else 503)

    if webhook is not None and webhook_secret:
        expected = webhook_secret.encode()

        @app.post(webhook_path)
        async def telegram_webhook(request: Request) -> Response:
            given = request.headers.get(SECRET_HEADER, "").encode()
            if not hmac.compare_digest(given, expected):
                log.warning("webhook_bad_secret", extra={"client": _client(request)})
                return JSONResponse({"ok": False}, status_code=401)
            try:
                body = await _read_limited(request, MAX_BODY_BYTES)
            except BodyTooLarge:
                return JSONResponse({"ok": False, "error": "too large"}, status_code=413)
            update = parse_update(body)
            if update is None:
                return JSONResponse({"ok": False, "error": "not an update"}, status_code=400)
            try:
                await webhook.receive(update)
            except Exception:
                # not stored: a non-2xx answer makes Telegram deliver it again later
                log.exception("webhook_store_failed", extra={"update_id": update["update_id"]})
                return JSONResponse({"ok": False}, status_code=503)
            return JSONResponse({"ok": True})

    return app


def _client(request: Request) -> str:
    return request.client.host if request.client else "?"
