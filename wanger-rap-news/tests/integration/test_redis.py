"""Redis (optional, docs/DECISIONS.md D-03): wake-ups between processes, shared send pacing,
and the whole flow with Redis on. Needs WANGER_RAPNEWS_TEST_REDIS_URL; a broken Redis falls
back to the local implementation."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest

from tests.conftest import REDIS_URL, make_harness
from wanger_rapnews.adapters.redis import RedisThrottle, RedisWakeBus, connect, ping
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.ports import WORK_TOPIC
from wanger_rapnews.storage.db import Database

pytestmark = pytest.mark.redis


@pytest.fixture
async def redis_client() -> AsyncIterator[Any]:
    if not REDIS_URL:
        pytest.skip("WANGER_RAPNEWS_TEST_REDIS_URL is not set")
    client = connect(REDIS_URL)
    if not await ping(client):
        pytest.skip("redis does not answer")
    yield client
    await client.aclose()


async def test_a_wake_up_reaches_another_process(redis_client: Any) -> None:
    sender = RedisWakeBus(redis_client, prefix=f"t{time.time_ns()}")
    listener = RedisWakeBus(connect(REDIS_URL or ""), prefix=sender._prefix)
    await listener.start()
    try:
        await asyncio.sleep(0.2)  # the subscription is set up
        await sender.notify(WORK_TOPIC)
        assert await listener.wait(WORK_TOPIC, 3.0)
    finally:
        await listener.stop()


async def test_a_quiet_listener_keeps_listening(
    redis_client: Any, caplog: pytest.LogCaptureFixture
) -> None:
    # regression: the subscriber read with the client's socket timeout, so every quiet period
    # longer than it raised TimeoutError, the listener paused 5 s and missed wake-ups meanwhile
    sender = RedisWakeBus(redis_client, prefix=f"t{time.time_ns()}")
    quiet = connect(REDIS_URL or "", socket_timeout=0.5)
    listener = RedisWakeBus(quiet, prefix=sender._prefix)
    await listener.start()
    try:
        await asyncio.sleep(1.5)  # quiet for three socket timeouts
        await sender.notify(WORK_TOPIC)
        assert await listener.wait(WORK_TOPIC, 2.0)
    finally:
        await listener.stop()
        await quiet.aclose()
    assert not [r for r in caplog.records if r.getMessage() == "redis_listen_failed"]


async def test_send_pacing_is_shared(redis_client: Any) -> None:
    prefix = f"t{time.time_ns()}"
    a, b = RedisThrottle(redis_client, prefix), RedisThrottle(connect(REDIS_URL or ""), prefix)
    started = time.monotonic()
    await a.wait(-100, 0.3)
    await b.wait(-100, 0.3)  # the other process must wait for the interval
    assert time.monotonic() - started >= 0.25


async def test_a_broken_redis_falls_back_to_local() -> None:
    broken = connect("redis://127.0.0.1:1/0")
    bus, throttle = RedisWakeBus(broken), RedisThrottle(broken)
    await bus.notify(WORK_TOPIC)  # logged, not raised
    assert await bus.wait(WORK_TOPIC, 0.1)  # the local wake-up still works
    await throttle.wait(-1, 0.01)
    await broken.aclose()


async def test_the_whole_flow_with_redis(sqlite_db: Database, cfg: AppConfig,
                                         redis_client: Any) -> None:  # fmt: skip
    h = make_harness(sqlite_db, cfg, redis_client=redis_client)
    await h.rt.start()
    try:
        await h.setup_channels()
        await h.deliver(h.u.post(h.source(), 1, text="با ردیس"))
        await h.run()
        assert len(h.destination()) == 1
        ok, body = await h.rt.stats.health()
        assert ok and body["redis"] == "ok"
    finally:
        await h.rt.close()
