"""Signed reports to the owner's "mother bot" (Phase 6). Off unless both
WANGER_SPORTS_MOTHER_URL and WANGER_SPORTS_MOTHER_SECRET are set.

The same protocol as Wanger News (``wanger-news/src/wanger_news/adapters/mother.py``), so one
mother bot reads both: a POST of ``{"bot": "wanger-sports", "version", "kind", "sent_at",
"payload"}`` with ``X-Wanger-Timestamp`` (Unix seconds), ``X-Wanger-Event`` (the kind) and
``X-Wanger-Signature: sha256=<hex>`` = HMAC-SHA256 of ``<timestamp>.<body>``. HTTPS only; the
host is also SSRF-checked before every call; no redirects; a failure is logged and never stops
a run. Payloads are counts and ids, never secrets or article text.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
from pydantic import SecretStr

from wanger_sports import __version__
from wanger_sports.adapters.http.ssrf import SsrfBlocked, UrlGuard

log = logging.getLogger("wanger_sports.mother")

SIGNATURE_HEADER = "X-Wanger-Signature"
TIMESTAMP_HEADER = "X-Wanger-Timestamp"
EVENT_HEADER = "X-Wanger-Event"


def sign(secret: str, timestamp: str, body: bytes) -> str:
    mac = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


class MotherWebhook:
    def __init__(
        self,
        url: SecretStr,
        secret: SecretStr,
        client: httpx.AsyncClient,
        guard: UrlGuard,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not url.get_secret_value().lower().startswith("https://"):
            raise ValueError("WANGER_SPORTS_MOTHER_URL must be an https:// address")
        self._url = url
        self._secret = secret
        self._client = client
        self._guard = guard
        self._clock = clock

    async def send(self, kind: str, payload: dict[str, Any]) -> bool:
        url = self._url.get_secret_value()
        try:
            await self._guard.check(url)
        except SsrfBlocked as exc:
            log.warning("mother_webhook_blocked", extra={"reason": str(exc)[:200]})
            return False
        document = {
            "bot": "wanger-sports",
            "version": __version__,
            "kind": kind,
            "sent_at": datetime.fromtimestamp(self._clock(), UTC).isoformat(),
            "payload": payload,
        }
        body = json.dumps(document, ensure_ascii=False, default=str, separators=(",", ":"))
        raw = body.encode()
        timestamp = str(int(self._clock()))
        headers = {
            "Content-Type": "application/json",
            "User-Agent": f"wanger-sports/{__version__}",
            TIMESTAMP_HEADER: timestamp,
            SIGNATURE_HEADER: sign(self._secret.get_secret_value(), timestamp, raw),
            EVENT_HEADER: kind,
        }
        try:
            response = await self._client.post(
                url, content=raw, headers=headers, timeout=10, follow_redirects=False
            )
        except httpx.HTTPError as exc:
            log.warning("mother_webhook_failed", extra={"error": type(exc).__name__})
            return False
        if response.status_code >= 300:
            log.warning("mother_webhook_status", extra={"status": response.status_code})
            return False
        return True
