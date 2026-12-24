"""Telegram updates without a server: getUpdates on every run.

1. poll: getUpdates from the stored offset; every update is stored BEFORE the offset moves
   (the next getUpdates call confirms them to Telegram), so a crash loses nothing.
   A stranger's update is stored without its content, only to be counted as seen.
2. process: review buttons, edit replies and admin commands (private chat, admins only).
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Coroutine
from typing import Any

from pydantic import ValidationError

from wanger_study.core.telegram.types import Update
from wanger_study.db.repositories import Repositories
from wanger_study.db.tables import TelegramUpdate
from wanger_study.services.commands import CommandService
from wanger_study.services.context import RunContext
from wanger_study.services.review import CALLBACK_PREFIX, ReviewService

log = logging.getLogger("wanger_study.inbox")

OFFSET_KEY = "telegram.offset"
ALLOWED_UPDATES = ["message", "callback_query"]
PAGE_SIZE = 100
MAX_PAGES = 5


class InboxService:
    def __init__(self, commands: CommandService, review: ReviewService) -> None:
        self._commands = commands
        self._review = review

    async def poll(self, repos: Repositories, ctx: RunContext) -> int:
        if ctx.bot is None or ctx.dry_run or not ctx.admin_ids:
            return 0
        offset = int(await repos.settings.get(OFFSET_KEY, 0) or 0)
        stored = 0
        for _ in range(MAX_PAGES):
            payload: dict[str, Any] = {
                "timeout": 0,
                "limit": PAGE_SIZE,
                "allowed_updates": ALLOWED_UPDATES,
            }
            if offset:
                payload["offset"] = offset
            raw = await ctx.bot.call("getUpdates", payload, idempotent=True)
            if not raw:
                break
            kinds: list[tuple[str, bool]] = []
            for item in raw:
                try:
                    upd = Update.model_validate(item)
                    kinds.append((upd.kind, upd.sender_id in ctx.admin_ids))
                except ValidationError:
                    kinds.append(("invalid", False))
            stored += await repos.updates.store(raw, kinds, ctx.now())
            offset = max(int(item["update_id"]) for item in raw) + 1
            await repos.settings.set(OFFSET_KEY, offset, ctx.now())
            await repos.commit()  # stored first; the next getUpdates(offset) confirms them
            if len(raw) < PAGE_SIZE:
                break
        return stored

    async def process(self, repos: Repositories, ctx: RunContext) -> dict[str, int]:
        if ctx.bot is None or ctx.dry_run:  # a dry run decides nothing
            return {}
        counts: dict[str, int] = defaultdict(int)
        # plain values only: a rollback in one update expires every ORM row of the session
        pending = [(row.update_id, row.payload) for row in await repos.updates.pending()]
        for update_id, payload in pending:
            if payload is None:
                await self._mark(repos, ctx, update_id, "ignored:not_admin")
                counts["ignored"] += 1
                continue
            try:
                update = Update.model_validate(payload)
            except ValidationError:
                await self._mark(repos, ctx, update_id, "invalid")
                counts["invalid"] += 1
                continue
            outcome = await self._guarded(repos, ctx, update_id, self._handle(repos, ctx, update))
            counts[outcome.split(":", 1)[0]] += 1
        await repos.commit()
        return dict(counts)

    async def _guarded(
        self,
        repos: Repositories,
        ctx: RunContext,
        update_id: int,
        work: Coroutine[Any, Any, str],
    ) -> str:
        """Run one update's work; on any error roll it back, but still mark it processed."""
        try:
            outcome = await work
        except Exception as exc:  # one bad update must not block the inbox
            await repos.rollback()
            log.exception("update_failed", extra={"update_id": update_id})
            outcome = f"error:{type(exc).__name__}"
        await self._mark(repos, ctx, update_id, outcome)
        return outcome

    async def _mark(
        self, repos: Repositories, ctx: RunContext, update_id: int, outcome: str
    ) -> None:
        row = await repos.session.get(TelegramUpdate, update_id)
        if row is not None:
            await repos.updates.mark(row, outcome, ctx.now())
        await repos.commit()

    async def _handle(self, repos: Repositories, ctx: RunContext, update: Update) -> str:
        if update.callback_query is not None:
            query = update.callback_query
            if (query.data or "").startswith(f"{CALLBACK_PREFIX}:"):
                return await self._review.on_callback(repos, ctx, query)
            return await self._commands.on_callback(repos, ctx, query)
        message = update.message
        if message is None:
            return "ignored:kind"
        sender = message.from_user.id if message.from_user else None
        if message.chat.type == "private" and sender in ctx.admin_ids:
            edited = await self._review.on_edit_reply(repos, ctx, message)
            if edited is not None:
                return edited
        return await self._commands.handle(repos, ctx, message)
