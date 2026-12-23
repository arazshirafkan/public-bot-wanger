"""Bot API client outcome classes (core), configuration, settings and log redaction."""

from __future__ import annotations

import io
import json
import logging
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from wanger_gaming.adapters.telegram.client import (
    TelegramClient,
    TelegramNotSent,
    TelegramRateLimited,
    TelegramUncertain,
)
from wanger_gaming.config.loader import ConfigError, load_config
from wanger_gaming.domain.chatref import ChatRef
from wanger_gaming.domain.enums import EventType, PublishMode
from wanger_gaming.logging_setup import JsonFormatter, Redactor
from wanger_gaming.services.targets import PublishSetupError, resolve_target
from wanger_gaming.settings import Settings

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
    assert {e.id for e in config.gaming.events} == set(EventType) - {EventType.OTHER}
    assert {p.id for p in config.gaming.platforms} == {
        "pc",
        "playstation",
        "xbox",
        "nintendo",
        "mobile",
        "vr",
    }
    assert config.pipeline.publish.max_article_age_hours == 6
    assert config.pipeline.timezone == "Asia/Tehran"
    inactive = [s for s in config.sources.sources if not s.active]
    assert all(s.inactive_reason for s in inactive)  # a failed feed always says why
    assert all(s.owner_group for s in config.sources.sources)


def _config_dir(tmp_path: Path, source: str) -> Path:
    names = ("gaming", "pipeline", "languages", "glossary", "editorial")
    for name in (f"{n}.yaml" for n in names):
        (tmp_path / name).write_text((ROOT / "config" / name).read_text("utf-8"), "utf-8")
    (tmp_path / "sources.yaml").write_text(f"sources:\n  - {source}\n", "utf-8")
    return tmp_path


def test_active_source_needs_a_language_with_keywords(tmp_path: Path) -> None:
    source = (
        "{id: bad, name: Bad, language: ja, source_type: specialized_media,"
        " reliability_score: 50, rss_url: https://x.example/rss}"
    )
    with pytest.raises(ConfigError, match="'ja' has no keywords"):
        load_config(_config_dir(tmp_path, source), env={})


def test_active_source_needs_a_feed(tmp_path: Path) -> None:
    source = (
        "{id: bad, name: Bad, language: en, source_type: specialized_media, reliability_score: 50}"
    )
    with pytest.raises(ConfigError, match="needs rss_url"):
        load_config(_config_dir(tmp_path, source), env={})


def test_settings_use_the_bot_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WANGER_GAMING_BOT_TOKEN", f"bot{TOKEN}")
    monkeypatch.setenv("WANGER_GAMING_OWNER_ID", "1234567")
    monkeypatch.setenv("WANGER_GAMING_TELEGRAM_TEST_CHANNEL_ID", "-1001234567890")
    monkeypatch.setenv("WANGER_GAMING_MAX_POSTS_PER_RUN", "")
    monkeypatch.setenv("WANGER_NEWS_BOT_TOKEN", "999:another-bot-token-must-be-ignored-xx")
    monkeypatch.delenv("WANGER_GAMING_PUBLISH_MODE", raising=False)
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.bot_token is not None and settings.bot_token.get_secret_value() == TOKEN
    assert settings.owner_id == 1234567 and settings.admin_id_set == {1234567}
    assert settings.publish_mode is PublishMode.DRY_RUN  # the default
    assert settings.max_posts_per_run is None
    assert (
        settings.test_channel_ref is not None
        and settings.test_channel_ref.chat_id == -1001234567890
    )


def test_owner_is_not_hard_coded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WANGER_GAMING_OWNER_ID", raising=False)
    assert Settings(_env_file=None).owner_id is None  # type: ignore[call-arg]


def test_the_test_channel_and_the_dry_run() -> None:
    test = ChatRef.parse("-1001111111111")
    with pytest.raises(PublishSetupError, match="TEST_CHANNEL_ID"):
        resolve_target(PublishMode.TEST, None, dry_run=False)
    assert resolve_target(PublishMode.TEST, test, dry_run=False).chat == test
    assert resolve_target(PublishMode.TEST, test, dry_run=True).mode is PublishMode.DRY_RUN
    assert resolve_target(PublishMode.MAIN, None, dry_run=True).chat is None


def test_main_needs_the_ai_and_a_separate_channel_per_language() -> None:
    test, fa, en = (ChatRef.parse(f"-100111111111{n}") for n in (1, 2, 3))

    def main(channels: dict[str, ChatRef], ai: bool = True) -> object:
        return resolve_target(PublishMode.MAIN, test, dry_run=False, channels=channels, ai=ai)

    with pytest.raises(PublishSetupError, match="GEMINI_API_KEY"):
        main({"fa": fa}, ai=False)
    with pytest.raises(PublishSetupError, match="at least one language channel"):
        main({})
    for channels in ({"fa": fa, "en": fa}, {"fa": test}):
        with pytest.raises(PublishSetupError, match="same channel"):
            main(channels)
    target = resolve_target(
        PublishMode.MAIN, test, dry_run=False, channels={"fa": fa, "en": en}, ai=True
    )
    assert target.chat is None and target.chat_for("fa") == fa and target.chat_for("ru") is None


def test_every_language_has_its_channel_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    packs = load_config(ROOT / "config", env={}).languages.languages
    envs = {code: pack.chat_env for code, pack in packs.items()}
    assert len(packs) == 13 and len(set(envs.values())) == 13
    assert Settings(_env_file=None).language_channels(envs) == {}
    for n, name in enumerate(envs.values()):
        monkeypatch.setenv(name, f"-10022222222{n:02}")
    assert set(Settings(_env_file=None).language_channels(envs)) == set(packs)
