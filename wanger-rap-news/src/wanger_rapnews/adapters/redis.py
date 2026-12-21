"""Optional Redis (docs/DECISIONS.md D-03): wake-ups between processes (pub/sub) and send pacing
shared by every process. PostgreSQL stays the store of record — every Redis error falls back
to the local implementation, so Redis can never lose or duplicate a post."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from wanger_rapnews.ports import LocalThrottle, LocalWakeBus

log = logging.getLogger("wanger_rapnews.redis")

PREFIX = "wanger-rapnews"
#: how long one subscriber read waits; below any socket timeout given to connect()
LISTEN_READ_SECONDS = 0.25
#: pause before subscribing again after a Redis error
LISTEN_RETRY_SECONDS = 5.0


def connect(url: str, *, socket_timeout: float = 5.0) -> Any:
    import redis.asyncio as aioredis  # imported here: Redis is optional

    return aioredis.from_url(
        url,
        socket_timeout=socket_timeout,
        socket_connect_timeout=socket_timeout,
        health_check_interval=30,
    )


async def ping(client: Any) -> bool:
    try:
        return bool(await client.ping())
    except Exception:
        return False


class RedisWakeBus:
    """Publishes wake-ups to other processes and listens for theirs."""

    def __init__(self, client: Any, prefix: str = PREFIX) -> None:
        self._client = client
        self._prefix = prefix
        self._local = LocalWakeBus()
        self._task: asyncio.Task[None] | None = None

    def _channel(self, topic: str) -> str:
        return f"{self._prefix}:wake:{topic}"

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._listen(), name="redis-wake-listener")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None

    async def notify(self, topic: str) -> None:
        await self._local.notify(topic)
        try:
            await self._client.publish(self._channel(topic), "1")
        except Exception as exc:
            log.warning("redis_publish_failed", extra={"error": type(exc).__name__})

    async def wait(self, topic: str, max_wait: float) -> bool:
        return await self._local.wait(topic, max_wait)

    async def _listen(self) -> None:
        while True:
            pubsub = self._client.pubsub()
            try:
                await pubsub.psubscribe(f"{self._prefix}:wake:*")
                while True:
                    # a read with its own short timeout: a quiet channel returns None. (listen()
                    # read with the client's socket timeout, so every quiet spell longer than it
                    # raised TimeoutError and the wake-ups of the pause that followed were lost)
                    message = await pubsub.get_message(
                        ignore_subscribe_messages=True, timeout=LISTEN_READ_SECONDS
                    )
                    if message is None or message.get("type") != "pmessage":
                        continue
                    channel = message.get("channel")
                    if isinstance(channel, bytes):
                        channel = channel.decode()
                    self._local.notify_nowait(str(channel).rsplit(":", 1)[-1])
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # Redis down: local timers keep everything running
                log.warning("redis_listen_failed", extra={"error": type(exc).__name__})
                await asyncio.sleep(LISTEN_RETRY_SECONDS)
            finally:
                with contextlib.suppress(Exception):
                    await pubsub.aclose()


class RedisThrottle:
    """``SET key NX PX interval``: the first process to set the key may send now."""

    def __init__(self, client: Any, prefix: str = PREFIX) -> None:
        self._client = client
        self._prefix = prefix
        self._local = LocalThrottle()

    async def wait(self, chat_id: int, min_interval: float) -> None:
        if min_interval <= 0:
            return
        key = f"{self._prefix}:throttle:{chat_id}"
        try:
            for _ in range(int(min_interval * 20) + 20):
                if await self._client.set(key, "1", nx=True, px=int(min_interval * 1000)):
                    return
                remaining = await self._client.pttl(key)
                await asyncio.sleep(max(50, int(remaining or 50)) / 1000)
        except Exception as exc:
            log.warning("redis_throttle_failed", extra={"error": type(exc).__name__})
        await self._local.wait(chat_id, min_interval)
