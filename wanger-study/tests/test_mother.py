"""Phase 6: signed events to the mother bot."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from tests.conftest import FUND_URL, Harness, make_config, rss, source
from wanger_study.core.mother import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    Delivery,
    WebhookMotherBot,
    verify,
)
from wanger_study.runtime import SetupError, mother_bot
from wanger_study.settings import Settings

NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)
SECRET = "s" * 32
URL = "https://mother.example/hook"
TITLE = "Applications open for the Rosalind Master's Scholarship 2027"


class FakeMother:
    def __init__(self) -> None:
        self.batches: list[list[dict[str, Any]]] = []
        self.ok = True

    async def deliver(self, events: Sequence[dict[str, Any]], now: datetime) -> Delivery:
        self.batches.append(list(events))
        return Delivery(self.ok, None if self.ok else "http_500")


async def _deliver(status: int) -> tuple[Delivery, httpx.Request]:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, headers={"Location": "https://other.example/"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        bot = WebhookMotherBot("wanger-study", URL, SecretStr(SECRET), client, 5)
        result = await bot.deliver([{"id": "a"}], NOW)
    assert len(seen) == 1  # a redirect is not followed
    return result, seen[0]


async def test_the_signature_covers_the_body_and_the_time() -> None:
    result, request = await _deliver(204)
    assert result.ok
    stamp, given = request.headers[TIMESTAMP_HEADER], request.headers[SIGNATURE_HEADER]
    assert verify(SECRET, stamp, request.content, given, NOW)
    assert not verify(SECRET, stamp, request.content + b" ", given, NOW)
    assert not verify("x" * 32, stamp, request.content, given, NOW)
    assert not verify(SECRET, stamp, request.content, given, NOW.replace(hour=13))
    assert json.loads(request.content)["bot"] == "wanger-study"


@pytest.mark.parametrize("status", [302, 401, 500])
async def test_anything_but_2xx_is_a_failure(status: int) -> None:
    result, _ = await _deliver(status)
    assert result == Delivery(False, f"http_{status}")


async def test_the_settings_are_checked() -> None:
    config = make_config()

    def build(url: str | None, secret: str | None) -> Any:
        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            mother_url=SecretStr(url) if url else None,
            mother_secret=SecretStr(secret) if secret else None,
        )
        return mother_bot(settings, config, client)

    async with httpx.AsyncClient() as client:
        assert build(None, None) is None
        assert build(URL, SECRET) is not None
        for url, secret in ((URL, None), (None, SECRET), ("http://m.example", SECRET), (URL, "x")):
            with pytest.raises(SetupError) as error:
                build(url, secret)
            assert "m.example" not in str(error.value)


@pytest.fixture
async def h(harness: Harness) -> Harness:
    harness.config = make_config(
        [source("fund", FUND_URL, name="Rosalind Trust", source_type="official_scholarship")]
    )
    harness.mother = FakeMother()
    harness.server.add(FUND_URL, rss([{"title": "Baseline", "link": "https://fund.example/0"}]))
    await harness.run()
    return harness


async def publish(h: Harness, until: str) -> None:
    desc = f"Application deadline: {until}."
    item = {"title": TITLE, "desc": desc, "link": "https://fund.example/1"}
    h.server.add(FUND_URL, rss([item]))
    await later(h)


async def later(h: Harness, minutes: int = 30) -> None:
    h.clock.advance(minutes=minutes)
    assert (await h.run()).errors == []


async def test_what_the_channel_shows_is_told_once(h: Harness) -> None:
    mother = h.mother
    assert isinstance(mother, FakeMother)
    assert mother.batches == []  # the first run only sets the start
    await publish(h, "31 January 2027")
    ((event,),) = mother.batches
    assert event["type"] == "post.published" and "Rosalind" in event["html"]
    assert event["item"]["official"] is True and event["item"]["countries"] == ["GB"]
    await later(h)
    assert len(mother.batches) == 1
    await publish(h, "15 March 2027")
    assert [e["type"] for e in mother.batches[-1]] == ["post.corrected"]


async def test_a_failure_waits_and_sends_the_same_events_again(h: Harness) -> None:
    mother = h.mother
    assert isinstance(mother, FakeMother)
    mother.ok = False
    await publish(h, "31 January 2027")
    await later(h, 5)
    assert len(mother.batches) == 1  # still waiting
    mother.ok = True
    await later(h, 30)
    assert [e["id"] for e in mother.batches[1]] == [e["id"] for e in mother.batches[0]]


async def test_nothing_about_users_leaves(h: Harness) -> None:
    mother = h.mother
    assert isinstance(mother, FakeMother)
    await publish(h, "31 January 2027")
    h.telegram.write("/start", 501)
    await later(h)
    h.telegram.tap("u:add:2", 501)
    await later(h)
    h.clock.current = datetime(2027, 1, 24, 12, tzinfo=UTC)
    await later(h)
    kinds = {e["type"] for batch in mother.batches for e in batch}
    assert kinds and not any("personal" in k or "owner" in k for k in kinds)
    assert "501" not in json.dumps([[e.get("channel") for e in b] for b in mother.batches])
