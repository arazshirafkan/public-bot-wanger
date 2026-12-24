"""One-way signed events to the owner's "mother bot": HTTPS POSTs, nothing is ever read back.

``X-Wanger-Signature: sha256=<hex HMAC-SHA256(secret, "<X-Wanger-Timestamp>." + body)>``. The
receiver recomputes it over the raw body, compares in constant time and refuses a timestamp older
than a few minutes (``verify``).
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr

EVENTS_VERSION = 1
MIN_SECRET = 32
SIGNATURE_HEADER = "X-Wanger-Signature"
TIMESTAMP_HEADER = "X-Wanger-Timestamp"


@dataclass(frozen=True, slots=True)
class Delivery:
    ok: bool
    #: never the address: it may be secret
    error: str | None = None


class MotherBot(Protocol):
    async def deliver(self, events: Sequence[dict[str, Any]], now: datetime) -> Delivery: ...


def signature(secret: str, timestamp: str, body: bytes) -> str:
    digest = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256)
    return "sha256=" + digest.hexdigest()


def verify(
    secret: str, timestamp: str, body: bytes, given: str, now: datetime, max_skew: int = 300
) -> bool:
    """For the receiving side, and for the tests."""
    if not timestamp.isdecimal() or abs(now.timestamp() - int(timestamp)) > max_skew:
        return False
    return hmac.compare_digest(signature(secret, timestamp, body), given)


class WebhookMotherBot:
    def __init__(
        self,
        bot: str,
        url: str,
        secret: SecretStr,
        client: httpx.AsyncClient,
        timeout_seconds: float,
    ) -> None:
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname:
            raise ValueError("the mother bot's address must be https://")
        if len(secret.get_secret_value()) < MIN_SECRET:
            raise ValueError(f"the mother bot's secret needs at least {MIN_SECRET} characters")
        self._bot = bot
        self._url = url
        self._secret = secret
        self._client = client
        self._timeout = timeout_seconds

    async def deliver(self, events: Sequence[dict[str, Any]], now: datetime) -> Delivery:
        envelope = {
            "bot": self._bot,
            "version": EVENTS_VERSION,
            "sent_at": now.isoformat(),
            "events": list(events),
        }
        body = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()
        timestamp = str(int(now.timestamp()))
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            TIMESTAMP_HEADER: timestamp,
            SIGNATURE_HEADER: signature(self._secret.get_secret_value(), timestamp, body),
        }
        try:
            response = await self._client.post(
                self._url,
                content=body,
                headers=headers,
                timeout=self._timeout,
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            return Delivery(False, type(exc).__name__)
        if 200 <= response.status_code < 300:
            return Delivery(True)
        return Delivery(False, f"http_{response.status_code}")
