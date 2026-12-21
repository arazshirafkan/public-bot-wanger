"""``TelegramIngestionAdapter`` (spec §4): where updates come from. Phase 1 has the two Bot API
ways (polling, webhook). A future MTProto client (a user account, needed for view / forward
counts, deletions and channel history — things the Bot API does not offer) would be one more
adapter writing into ``telegram_updates`` (``via="mtproto"``) and filling the nullable
``views`` / ``forwards`` columns; nothing after the inbox changes. It is not built: it needs the
owner's own account and api_id, and Telegram's terms for user-bots (ARCHITECTURE.md §4)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from wanger_rapnews.ingestion.inbox import Poller, store_update
from wanger_rapnews.ports import WORK_TOPIC, Clock, WakeBus
from wanger_rapnews.storage.db import Database


@dataclass(frozen=True, slots=True)
class Capabilities:
    views_and_forwards: bool
    deletions: bool
    history: bool


BOT_API = Capabilities(views_and_forwards=False, deletions=False, history=False)


class TelegramIngestionAdapter(Protocol):
    name: str
    capabilities: Capabilities

    async def fetch(self, *, wait: int) -> int:
        """Store new updates; returns how many. Push adapters (webhook) return 0."""
        ...


class BotApiPolling:
    name = "polling"
    capabilities = BOT_API

    def __init__(self, poller: Poller, pages: int = 1) -> None:
        self._poller = poller
        self._pages = pages

    async def fetch(self, *, wait: int) -> int:
        return await self._poller.poll_once(wait=wait, pages=self._pages)


class BotApiWebhook:
    name = "webhook"
    capabilities = BOT_API

    def __init__(self, db: Database, clock: Clock, wake: WakeBus) -> None:
        self._db = db
        self._clock = clock
        self._wake = wake

    async def fetch(self, *, wait: int) -> int:
        return 0

    async def receive(self, payload: dict[str, Any]) -> bool:
        """Stored before the HTTP answer (Telegram retries until it gets a 2xx)."""
        async with self._db.tx() as repos:
            stored = await store_update(repos, payload, "webhook", self._clock)
        if stored:
            await self._wake.notify(WORK_TOPIC)
        return stored
