"""Middleware chain for every private message and button press (spec §9: the admin check is a
middleware). Order: private chats only → admins only (strangers get «دسترسی ندارید», at most
once per cooldown, so the bot cannot be used to flood a chat)."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Protocol

from wanger_rapnews.bot.texts import ACCESS_DENIED
from wanger_rapnews.core.telegram_client import TelegramError
from wanger_rapnews.core.telegram_types import CallbackQuery, Message
from wanger_rapnews.ports import BotApi


@dataclass(frozen=True, slots=True)
class Event:
    update_id: int
    user_id: int | None
    chat_id: int | None
    chat_type: str | None
    message: Message | None = None
    callback: CallbackQuery | None = None

    @classmethod
    def of_message(cls, msg: Message, update_id: int) -> Event:
        return cls(
            update_id=update_id,
            user_id=msg.from_user.id if msg.from_user else None,
            chat_id=msg.chat.id,
            chat_type=msg.chat.type,
            message=msg,
        )

    @classmethod
    def of_callback(cls, cq: CallbackQuery, update_id: int) -> Event:
        chat = cq.message.chat if cq.message else None
        return cls(
            update_id=update_id,
            user_id=cq.from_user.id,
            chat_id=chat.id if chat else None,
            chat_type=chat.type if chat else None,
            callback=cq,
        )


Handler = Callable[[Event], Awaitable[str]]


class Middleware(Protocol):
    async def __call__(self, event: Event, call_next: Handler) -> str: ...


async def run_chain(middlewares: Sequence[Middleware], event: Event, handler: Handler) -> str:
    async def call(index: int, current: Event) -> str:
        if index == len(middlewares):
            return await handler(current)
        return await middlewares[index](current, lambda e: call(index + 1, e))

    return await call(0, event)


class PrivateChatOnly:
    """Groups and channels never get an answer (the bot is a tool for its admins)."""

    async def __call__(self, event: Event, call_next: Handler) -> str:
        if event.chat_type != "private":
            return "ignored_not_private"
        return await call_next(event)


class AdminOnly:
    def __init__(
        self,
        admins: Iterable[int],
        api: BotApi | None,
        cooldown_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._admins = set(admins)
        self._api = api
        self._cooldown = cooldown_seconds
        self._clock = clock
        self._told: dict[int, float] = {}

    def is_admin(self, user_id: int | None) -> bool:
        return user_id is not None and user_id in self._admins

    async def __call__(self, event: Event, call_next: Handler) -> str:
        if self.is_admin(event.user_id):
            return await call_next(event)
        if self._api is None:
            return "denied"
        try:
            if event.callback is not None:  # always answered: the button stops spinning
                await self._api.call(
                    "answerCallbackQuery",
                    {
                        "callback_query_id": event.callback.id,
                        "text": ACCESS_DENIED,
                        "show_alert": True,
                    },
                )
            elif event.user_id is not None and event.chat_id is not None:
                now = self._clock()
                last = self._told.get(event.user_id)
                if last is None or now - last >= self._cooldown:
                    self._told[event.user_id] = now
                    self._forget_old(now)
                    await self._api.call(
                        "sendMessage", {"chat_id": event.chat_id, "text": ACCESS_DENIED}
                    )
        except TelegramError:
            pass
        return "denied"

    def _forget_old(self, now: float) -> None:
        if len(self._told) > 10_000:
            self._told = {k: v for k, v in self._told.items() if now - v < self._cooldown}
