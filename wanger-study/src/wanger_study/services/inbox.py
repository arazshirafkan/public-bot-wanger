"""Telegram updates without a server: getUpdates on every run.

1. poll: getUpdates from the stored offset; every update is stored BEFORE the offset moves
   (the next getUpdates call confirms them to Telegram), so a crash loses nothing.
   Of a user's update only what the answer needs is stored (never a name), and it is emptied
   once it is answered. Everything outside a private chat is stored without its content.
2. process: the admins' buttons, replies and commands; everyone's search and settings.

With the always-on server a loop does both between the runs (``Pipeline.listen``). What admins
decide needs the run lock, because it changes items a run may be working on; users never do.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Coroutine
from typing import Any, Literal

from pydantic import ValidationError

from wanger_study.core.telegram.types import Message, Update, User
from wanger_study.db.repositories import Repositories
from wanger_study.db.tables import TelegramUpdate
from wanger_study.services.commands import CommandService
from wanger_study.services.context import RunContext
from wanger_study.services.review import CALLBACK_PREFIX, ReviewService
from wanger_study.services.users import MAX_TEXT, USER_PREFIX, UserService

log = logging.getLogger("wanger_study.inbox")

OFFSET_KEY = "telegram.offset"
ALLOWED_UPDATES = ["message", "callback_query"]
PAGE_SIZE = 100
MAX_PAGES = 5
Who = Literal["all", "admins", "users"]


class InboxService:
    def __init__(self, commands: CommandService, review: ReviewService, users: UserService) -> None:
        self._commands = commands
        self._review = review
        self._users = users
        self._offset: int | None = None

    async def poll(self, repos: Repositories, ctx: RunContext, wait: int = 0) -> int:
        if ctx.bot is None or ctx.dry_run:
            return 0
        if self._offset is None:
            self._offset = int(await repos.settings.get(OFFSET_KEY, 0) or 0)
            await repos.commit()  # no open transaction while Telegram is waited for
        offset = self._offset
        stored = 0
        for _ in range(MAX_PAGES):
            payload: dict[str, Any] = {
                "timeout": wait,
                "limit": PAGE_SIZE,
                "allowed_updates": ALLOWED_UPDATES,
            }
            if offset:
                payload["offset"] = offset
            raw = await ctx.bot.call("getUpdates", payload, idempotent=True)
            if not raw:
                break
            wait = 0
            items = [self._kept(ctx, item) for item in raw]
            stored += await repos.updates.store(
                [item for item, _, _ in items], [(kind, keep) for _, kind, keep in items], ctx.now()
            )
            offset = max(int(item["update_id"]) for item in raw) + 1
            self._offset = offset
            await repos.settings.set(OFFSET_KEY, offset, ctx.now())
            await repos.commit()  # stored first; the next getUpdates(offset) confirms them
            if len(raw) < PAGE_SIZE:
                break
        return stored

    def _kept(self, ctx: RunContext, item: dict[str, Any]) -> tuple[dict[str, Any], str, bool]:
        """(what is stored, kind, whether the content is stored)"""
        try:
            update = Update.model_validate(item)
        except ValidationError:
            return item, "invalid", False
        if update.sender_id in ctx.admin_ids:
            return item, update.kind, True
        trimmed = _trim(update) if self._users.enabled else None
        return trimmed or item, update.kind, trimmed is not None

    async def process(
        self, repos: Repositories, ctx: RunContext, who: Who = "all"
    ) -> dict[str, int]:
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
            admin = update.sender_id in ctx.admin_ids
            if who != "all" and admin != (who == "admins"):
                counts["left"] += 1
                continue
            outcome = await self._guarded(
                repos, ctx, update_id, self._handle(repos, ctx, update), forget=not admin
            )
            counts[outcome.split(":", 1)[0]] += 1
        await repos.commit()
        return dict(counts)

    async def _guarded(
        self,
        repos: Repositories,
        ctx: RunContext,
        update_id: int,
        work: Coroutine[Any, Any, str],
        *,
        forget: bool,
    ) -> str:
        """Run one update's work; on any error roll it back, but still mark it processed."""
        try:
            outcome = await work
        except Exception as exc:  # one bad update must not block the inbox
            await repos.rollback()
            log.exception("update_failed", extra={"update_id": update_id})
            outcome = f"error:{type(exc).__name__}"
        await self._mark(repos, ctx, update_id, outcome, forget=forget)
        return outcome

    async def _mark(
        self,
        repos: Repositories,
        ctx: RunContext,
        update_id: int,
        outcome: str,
        *,
        forget: bool = False,
    ) -> None:
        row = await repos.session.get(TelegramUpdate, update_id)
        if row is not None:
            await repos.updates.mark(row, outcome, ctx.now(), forget=forget)
        await repos.commit()

    async def _handle(self, repos: Repositories, ctx: RunContext, update: Update) -> str:
        if update.callback_query is not None:
            query = update.callback_query
            prefix = (query.data or "").partition(":")[0]
            if prefix == CALLBACK_PREFIX:
                return await self._review.on_callback(repos, ctx, query)
            if prefix == USER_PREFIX and self._users.enabled:
                return await self._users.on_callback(repos, ctx, query)
            return await self._commands.on_callback(repos, ctx, query)
        message = update.message
        if message is None:
            return "ignored:kind"
        if message.chat.type != "private":
            return "ignored:not_private"
        sender = message.from_user.id if message.from_user else None
        if sender in ctx.admin_ids:
            edited = await self._review.on_edit_reply(repos, ctx, message)
            if edited is not None:
                return edited
            if self._commands.knows(message):
                return await self._commands.handle(repos, ctx, message)
        if self._users.enabled:
            return await self._users.on_message(repos, ctx, message)
        return "ignored:not_admin" if sender not in ctx.admin_ids else "ignored:text"


def _trim(update: Update) -> dict[str, Any] | None:
    """What answering a user needs; None: nothing to answer."""

    def message(m: Message) -> dict[str, Any]:
        return {
            "message_id": m.message_id,
            "date": m.date,
            "chat": {"id": m.chat.id, "type": m.chat.type},
        }

    def person(user: User) -> dict[str, Any]:
        return {"id": user.id, "language_code": user.language_code}

    if (query := update.callback_query) is not None:
        content: dict[str, Any] = {
            "id": query.id,
            "from": person(query.from_user),
            "data": query.data,
        }
        if query.message is not None:
            content["message"] = message(query.message)
        return {"update_id": update.update_id, "callback_query": content}
    m = update.message
    if m is None or m.from_user is None or m.from_user.is_bot or m.chat.type != "private":
        return None
    content = {**message(m), "from": person(m.from_user), "text": m.body[:MAX_TEXT]}
    return {"update_id": update.update_id, "message": content}
