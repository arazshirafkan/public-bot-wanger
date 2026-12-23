"""Telegram updates without a server of our own: getUpdates on every run.

1. poll: from the stored offset; every update is stored BEFORE the offset moves (the next
   getUpdates call confirms them to Telegram), so a crash loses nothing.
2. process: review buttons, edit replies and commands (private chat, admins only). Strangers get
   no answer and nothing of what they wrote is stored.
"""

from __future__ import annotations

import logging
from collections import Counter
from typing import Any

from pydantic import ValidationError

from wanger_gaming.adapters.telegram.types import Update
from wanger_gaming.db.repositories import Repositories
from wanger_gaming.services.commands import CommandService
from wanger_gaming.services.context import RunContext
from wanger_gaming.services.review import ReviewService

log = logging.getLogger("wanger_gaming.inbox")

OFFSET_KEY = "telegram.offset"
ALLOWED_UPDATES = ["message", "callback_query"]
PAGE_SIZE = 100
MAX_PAGES = 5


def sender_of(update: Update) -> int | None:
    if update.callback_query is not None:
        return update.callback_query.from_user.id
    message = update.message
    return message.from_user.id if message and message.from_user else None


class InboxService:
    def __init__(self, commands: CommandService, review: ReviewService) -> None:
        self._commands = commands
        self._review = review

    async def poll(self, repos: Repositories, ctx: RunContext) -> int:
        if ctx.bot is None or ctx.dry_run:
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
            for item in raw:
                update_id = int(item["update_id"])
                try:
                    update = Update.model_validate(item)
                    kind, known = update.kind, sender_of(update) in ctx.admin_ids
                except ValidationError:
                    kind, known = "invalid", False
                content = item if known else {"update_id": update_id}
                stored += await repos.updates.store(update_id, kind, content, ctx.now())
                offset = max(offset, update_id + 1)
            await repos.settings.set(OFFSET_KEY, offset, ctx.now())
            await repos.commit()
            if len(raw) < PAGE_SIZE:
                break
        return stored

    async def process(self, repos: Repositories, ctx: RunContext) -> dict[str, int]:
        counts: Counter[str] = Counter()
        # plain values only: a rollback in one update expires every row of the session
        pending = [(row.update_id, row.payload) for row in await repos.updates.pending()]
        for update_id, payload in pending:
            try:
                outcome = await self._handle(repos, ctx, Update.model_validate(payload))
            except Exception as exc:  # one bad update must not block the inbox
                await repos.rollback()
                log.exception("update_failed", extra={"update_id": update_id})
                outcome = f"error:{type(exc).__name__}"
            await repos.updates.mark(update_id, outcome, ctx.now())
            await repos.commit()
            counts[outcome.split(":", 1)[0]] += 1
        return dict(counts)

    async def _handle(self, repos: Repositories, ctx: RunContext, update: Update) -> str:
        if sender_of(update) not in ctx.admin_ids:
            return "ignored:not_admin"
        if update.callback_query is not None:
            return await self._review.on_callback(repos, ctx, update.callback_query)
        message = update.message
        if message is None or message.chat.type != "private":
            return "ignored:not_private"
        edited = await self._review.on_edit_reply(repos, ctx, message)
        return edited or await self._commands.handle(repos, ctx, message)
