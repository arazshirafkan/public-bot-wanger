"""Receiving updates. Polling: getUpdates from the stored offset; every update is stored
BEFORE the offset moves (the next getUpdates call confirms it to Telegram), so a crash loses
nothing (core). Webhook: the HTTP route stores the update before answering 200."""

from __future__ import annotations

import logging
from typing import Any

from pydantic import ValidationError

from wanger_rapnews.config.models import TelegramConfig
from wanger_rapnews.core.telegram_client import TelegramNotSent
from wanger_rapnews.core.telegram_types import Update
from wanger_rapnews.ports import WORK_TOPIC, BotApi, Clock, WakeBus
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.repositories import Repos

log = logging.getLogger("wanger_rapnews.inbox")

OFFSET_KEY = "telegram.offset"
PAGE_SIZE = 100


def describe(payload: dict[str, Any]) -> tuple[str, int | None]:
    try:
        update = Update.model_validate(payload)
    except ValidationError:
        return "invalid", None
    return update.kind, update.chat_id


async def store_update(repos: Repos, payload: dict[str, Any], via: str, clock: Clock) -> bool:
    kind, chat_id = describe(payload)
    return await repos.updates.store(payload, kind=kind, chat_id=chat_id, via=via, now=clock.now())


class Poller:
    def __init__(
        self, db: Database, api: BotApi, cfg: TelegramConfig, clock: Clock, wake: WakeBus
    ) -> None:
        self._db = db
        self._api = api
        self._cfg = cfg
        self._clock = clock
        self._wake = wake

    async def prepare(self) -> None:
        """getUpdates does not work while a webhook is set: remove it (pending updates kept)."""
        await self._api.call("deleteWebhook", {"drop_pending_updates": False}, idempotent=True)

    async def poll_once(self, *, wait: int, pages: int = 1) -> int:
        async with self._db.tx() as repos:
            offset = int(await repos.settings.get(OFFSET_KEY, 0) or 0)
        stored = 0
        for page in range(pages):
            payload: dict[str, Any] = {
                "timeout": wait if page == 0 else 0,
                "limit": PAGE_SIZE,
                "allowed_updates": self._cfg.allowed_updates,
            }
            if offset:
                payload["offset"] = offset
            try:
                raw = await self._api.call("getUpdates", payload, idempotent=True)
            except TelegramNotSent as exc:
                if exc.code == 409 and "webhook" in exc.description.lower():
                    log.warning("webhook_active_removing_it")
                    await self.prepare()
                    break
                raise
            if not raw:
                break
            items = [i for i in raw if isinstance(i, dict) and isinstance(i.get("update_id"), int)]
            if not items:
                break
            async with self._db.tx() as repos:
                for item in items:
                    if await store_update(repos, item, "polling", self._clock):
                        stored += 1
                offset = max(int(i["update_id"]) for i in items) + 1
                await repos.settings.set(OFFSET_KEY, offset, self._clock.now())
            # committed: the next getUpdates(offset) confirms these updates to Telegram
            if len(raw) < PAGE_SIZE:
                break
        if stored:
            await self._wake.notify(WORK_TOPIC)
        return stored
