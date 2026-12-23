"""Bot API client outcome classes (core), configuration, settings and log redaction."""

from __future__ import annotations

import io
import json
import logging
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from wanger_trade.adapters.telegram.client import (
    TelegramClient,
    TelegramNotSent,
    TelegramRateLimited,
    TelegramUncertain,
)
from wanger_trade.config.loader import ConfigError, load_config
from wanger_trade.domain.enums import EventType, PublishMode
from wanger_trade.logging_setup import JsonFormatter, Redactor
from wanger_trade.services.publish import PublishSetupError, resolve_target
from wanger_trade.settings import Settings

from .conftest import ROOT

TOKEN = "123456789:AAEexampleexampleexampleexample_abc"


def client(handler, sleeps: list[float] | None = None) -> TelegramClient:  # type: ignore[no-untyped-def]
    async def sleep(s: float) -> None:
        if sleeps is not None:
            sleeps.append(s)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return TelegramClient(SecretStr(TOKEN), http, rate_limit_max_wait=30, sleep=sleep)


async def test_ok_result_is_unwrapped() -> None:
    bot = client(lambda r: httpx.Response(200, json={"ok": True, "result": {"message_id": 7}}))
    assert await bot.call("sendMessage", {"chat_id": 1, "text": "x"}) == {"message_id": 7}


async def test_short_429_is_waited_out_once() -> None:
    answers = iter(
        [
            httpx.Response(
                429,
                json={
                    "ok": False,
                    "error_code": 429,
                    "description": "Too Many",
                    "parameters": {"retry_after": 3},
                },
            ),
            httpx.Response(200, json={"ok": True, "result": True}),
        ]
    )
    sleeps: list[float] = []
    assert await client(lambda r: next(answers), sleeps).call("sendMessage", {}) is True
    assert sleeps == [3.0]


async def test_long_429_raises_rate_limited() -> None:
    bot = client(
        lambda r: httpx.Response(
            429,
            json={
                "ok": False,
                "error_code": 429,
                "description": "Too Many",
                "parameters": {"retry_after": 99},
            },
        )
    )
    with pytest.raises(TelegramRateLimited) as info:
        await bot.call("sendMessage", {})
    assert info.value.retry_after == 99


async def test_outcome_classes() -> None:
    bad = client(
        lambda r: httpx.Response(
            400, json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
        )
    )
    with pytest.raises(TelegramNotSent):
        await bad.call("sendMessage", {})
    server_error = client(lambda r: httpx.Response(502, text="Bad Gateway"))
    with pytest.raises(TelegramUncertain):
        await server_error.call("sendMessage", {})
    with pytest.raises(TelegramNotSent):  # a read may simply be retried
        await server_error.call("getUpdates", {}, idempotent=True)

    def read_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    with pytest.raises(TelegramUncertain):
        await client(read_timeout).call("sendMessage", {})

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(TelegramNotSent):
        await client(refused).call("sendMessage", {})


async def test_token_never_appears_in_errors() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"timeout for {request.url}", request=request)

    with pytest.raises(TelegramUncertain) as info:
        await client(boom).call("sendMessage", {})
    assert TOKEN not in str(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__


def test_redaction_of_tokens_and_database_passwords() -> None:
    redact = Redactor(["super-secret-value"])
    text = redact(
        f"url=https://api.telegram.org/bot{TOKEN}/getMe "
        "db=postgresql://user:hunter2@host/db other=super-secret-value"
    )
    assert TOKEN not in text and "hunter2" not in text and "super-secret-value" not in text

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter(Redactor([])))
    logger = logging.getLogger("test.redaction")
    logger.addHandler(handler)
    logger.warning("failed", extra={"url": f"https://api.telegram.org/bot{TOKEN}/x"})
    line = json.loads(stream.getvalue())
    assert TOKEN not in stream.getvalue() and line["event"] == "failed"


# ------------------------------------------------------------------ config & settings


def test_real_config_is_valid() -> None:
    config = load_config(ROOT / "config", env={})
    assert {m.id for m in config.markets.markets} == {
        "crypto", "forex", "metals", "energy", "stocks", "indices", "bonds", "macro",
    }  # fmt: skip
    for item in [*config.markets.markets, *config.markets.assets]:
        assert not set(item.hashtag) & set(" #-\u200c")
    assert {e.id for e in config.events.events} == set(EventType)
    assert config.pipeline.publish.max_article_age_hours == 3
    assert config.pipeline.timezone == "Asia/Tehran"
    for source in config.sources.sources:
        assert source.terms and source.owner_group
        assert source.active or source.inactive_reason  # a failed feed always says why
        if source.is_official:
            assert source.reliability_score == 100


def broken_config(tmp_path: Path, name: str, old: str, new: str) -> Path:
    for path in (ROOT / "config").glob("*.yaml"):
        text = path.read_text("utf-8")
        if path.name == name:
            assert old in text
            text = text.replace(old, new)
        (tmp_path / path.name).write_text(text, "utf-8")
    return tmp_path


def test_unknown_market_is_refused(tmp_path: Path) -> None:
    folder = broken_config(tmp_path, "sources.yaml", "market: energy", "market: weather")
    with pytest.raises(ConfigError, match="weather"):
        load_config(folder, env={})


def test_mandatory_review_cannot_be_switched_off(tmp_path: Path) -> None:
    folder = broken_config(tmp_path, "editorial.yaml", "hack_exploit, ", "")
    with pytest.raises(ConfigError, match="hack_exploit"):
        load_config(folder, env={})


def test_settings_use_the_bot_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WANGER_TRADE_BOT_TOKEN", f"bot{TOKEN}")
    monkeypatch.setenv("WANGER_TRADE_OWNER_ID", "987654321")
    monkeypatch.setenv("WANGER_TRADE_TELEGRAM_TEST_CHANNEL_ID", "-1001234567890")
    monkeypatch.setenv("WANGER_TRADE_MAX_POSTS_PER_RUN", "")
    monkeypatch.setenv("WANGER_NEWS_BOT_TOKEN", "999:another-bot-token-must-be-ignored-xx")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.bot_token is not None and settings.bot_token.get_secret_value() == TOKEN
    assert settings.owner_id == 987654321 and settings.admin_id_set == {987654321}
    assert settings.publish_mode is PublishMode.DRY_RUN  # the default
    assert settings.max_posts_per_run is None
    assert (
        settings.test_channel_ref is not None
        and settings.test_channel_ref.chat_id == -1001234567890
    )


def test_owner_is_not_hard_coded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WANGER_TRADE_OWNER_ID", raising=False)
    assert Settings(_env_file=None).owner_id is None  # type: ignore[call-arg]


def test_main_channel_needs_the_persian_summaries() -> None:
    from wanger_trade.domain.chatref import ChatRef

    test, main = ChatRef.parse("-1001111111111"), ChatRef.parse("-1002222222222")
    with pytest.raises(PublishSetupError, match="GEMINI"):
        resolve_target(PublishMode.MAIN, test, main, dry_run=False)
    with pytest.raises(PublishSetupError, match="CHANNEL_ID"):
        resolve_target(PublishMode.MAIN, test, None, dry_run=False, ai_active=True)
    with pytest.raises(PublishSetupError, match="must not be"):
        resolve_target(PublishMode.MAIN, main, main, dry_run=False, ai_active=True)
    target = resolve_target(PublishMode.MAIN, test, main, dry_run=False, ai_active=True)
    assert target.chat == main and target.role.value == "main"
    with pytest.raises(PublishSetupError, match="TEST_CHANNEL_ID"):
        resolve_target(PublishMode.TEST, None, main, dry_run=False)
    with pytest.raises(PublishSetupError, match="must not be"):
        resolve_target(PublishMode.TEST, main, main, dry_run=False)
    assert resolve_target(PublishMode.TEST, test, main, dry_run=True).mode is PublishMode.DRY_RUN
    assert resolve_target(PublishMode.MAIN, None, main, dry_run=True).chat is None
