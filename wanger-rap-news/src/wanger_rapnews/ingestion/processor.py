"""Stored updates → handlers, in update order, each exactly once (``processed_at``).

A channel post / edit is handled and marked in ONE transaction. Admin messages and buttons run
their own transactions (a command may send to Telegram, which must never happen inside an open
transaction) and are marked afterwards. One bad update is logged and marked, never blocks the
rest; a database outage stops the cycle (the update stays unprocessed and is retried).
"""

from __future__ import annotations

import logging
from collections import Counter

from pydantic import ValidationError

from wanger_rapnews.bot.notify import Notifier
from wanger_rapnews.bot.router import BotRouter
from wanger_rapnews.core.telegram_types import Update
from wanger_rapnews.ingestion.ingest import IngestResult, IngestService
from wanger_rapnews.ports import WORK_TOPIC, Clock, WakeBus
from wanger_rapnews.storage.db import Database

log = logging.getLogger("wanger_rapnews.processor")


class UpdateProcessor:
    def __init__(
        self,
        db: Database,
        ingest: IngestService,
        router: BotRouter,
        notifier: Notifier,
        clock: Clock,
        wake: WakeBus,
    ) -> None:
        self._db = db
        self._ingest = ingest
        self._router = router
        self._notifier = notifier
        self._clock = clock
        self._wake = wake

    async def run(self, limit: int) -> dict[str, int]:
        async with self._db.tx() as repos:
            pending = await repos.updates.pending(limit)
        counts: Counter[str] = Counter()
        for update_id, payload in pending:
            outcome = await self._one(update_id, payload)
            counts[outcome.split(":", 1)[0]] += 1
        if pending:
            await self._wake.notify(WORK_TOPIC)
        return dict(counts)

    async def _one(self, update_id: int, payload: dict[str, object]) -> str:
        try:
            update = Update.model_validate(payload)
        except ValidationError:
            await self._mark(update_id, "invalid")
            return "invalid"
        channel_msg = update.channel_post or update.edited_channel_post
        if channel_msg is not None:
            try:
                async with self._db.tx() as repos:
                    if update.channel_post is not None:
                        result = await self._ingest.on_post(repos, channel_msg)
                    else:
                        result = await self._ingest.on_edit(repos, channel_msg)
                    await repos.updates.mark(update_id, result.outcome, self._clock.now())
            except Exception as exc:
                log.exception("update_failed", extra={"update_id": update_id})
                result = IngestResult(f"error:{type(exc).__name__}")
                await self._mark(update_id, result.outcome)
            for notice in result.notices:
                await self._notifier.send(notice)
            return result.outcome
        try:
            if update.message is not None:
                outcome = await self._router.on_message(update.message, update_id)
            elif update.callback_query is not None:
                outcome = await self._router.on_callback(update.callback_query, update_id)
            else:
                outcome = "ignored_kind"
        except Exception as exc:
            log.exception("update_failed", extra={"update_id": update_id})
            outcome = f"error:{type(exc).__name__}"
        await self._mark(update_id, outcome)
        return outcome

    async def _mark(self, update_id: int, outcome: str) -> None:
        async with self._db.tx() as repos:
            await repos.updates.mark(update_id, outcome, self._clock.now())
