"""Ports (core pattern): services depend on these; ``runtime.py`` plugs in the adapters."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import Any, Protocol


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class BotApi(Protocol):
    """The Bot API (``core.telegram_client.TelegramClient``; ``FakeTelegram`` in tests)."""

    async def call(
        self, method: str, payload: dict[str, Any] | None = None, *, idempotent: bool = False
    ) -> Any: ...


#: the one wake-up topic: new updates, new jobs, a resumed queue — the worker looks at all
WORK_TOPIC = "work"


class WakeBus(Protocol):
    """Wake another loop at once (a webhook update for the worker …). Only an optimisation:
    every loop also wakes up on its own timer, so a lost wake-up only costs a few seconds."""

    async def notify(self, topic: str) -> None: ...

    async def wait(self, topic: str, max_wait: float) -> bool: ...


class LocalWakeBus:
    """Within one process (all roles in one ``serve``)."""

    def __init__(self) -> None:
        self._events: dict[str, asyncio.Event] = {}

    def _event(self, topic: str) -> asyncio.Event:
        return self._events.setdefault(topic, asyncio.Event())

    async def notify(self, topic: str) -> None:
        self._event(topic).set()

    def notify_nowait(self, topic: str) -> None:
        self._event(topic).set()

    async def wait(self, topic: str, max_wait: float) -> bool:
        event = self._event(topic)
        try:
            await asyncio.wait_for(event.wait(), timeout=max(0.0, max_wait))
            return True
        except TimeoutError:
            return False
        finally:
            event.clear()


class SendThrottle(Protocol):
    """At most one message per ``min_interval`` seconds per chat (Telegram's limits)."""

    async def wait(self, chat_id: int, min_interval: float) -> None: ...


class LocalThrottle:
    def __init__(self) -> None:
        self._last: dict[int, float] = {}
        self._lock = asyncio.Lock()

    async def wait(self, chat_id: int, min_interval: float) -> None:
        async with self._lock:
            last = self._last.get(chat_id)
            now = time.monotonic()
            if last is not None and now - last < min_interval:
                await asyncio.sleep(min_interval - (now - last))
            self._last[chat_id] = time.monotonic()
