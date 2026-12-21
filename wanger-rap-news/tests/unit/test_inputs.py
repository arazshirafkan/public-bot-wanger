"""Validated input (spec §8): environment settings, admin commands, channel references, per-channel
settings; plus retry backoff and the «دسترسی ندارید» cooldown."""

from __future__ import annotations

import pytest

from tests.conftest import OWNER, STRANGER, make_settings
from tests.fakes import FakeTelegram
from wanger_rapnews.bot.middlewares import AdminOnly, Event, PrivateChatOnly, run_chain
from wanger_rapnews.bot.parsing import chat_ref, parse_command, split_args
from wanger_rapnews.bot.texts import ACCESS_DENIED
from wanger_rapnews.channel_settings import (
    DestinationConfig,
    SettingError,
    SourceSettings,
    effective_mode,
)
from wanger_rapnews.config.models import DestinationDefaults, PublishConfig, SourceDefaults
from wanger_rapnews.core.chatref import ChatRef, post_url
from wanger_rapnews.enums import EditBehavior, Mode
from wanger_rapnews.settings import token_problems
from wanger_rapnews.workers.jobs import backoff

TOKEN = "123456789:" + "A" * 35  # the shape of a token, not a real one

# ---------------------------------------------------------------- environment


def test_a_pasted_token_is_cleaned() -> None:
    assert make_settings(bot_token=f' "bot{TOKEN}" ').bot_token.get_secret_value() == TOKEN  # type: ignore[union-attr]
    pasted = f"Use this token to access the HTTP API:\n{TOKEN}\nKeep it secure"
    assert make_settings(bot_token=pasted).bot_token.get_secret_value() == TOKEN  # type: ignore[union-attr]
    assert make_settings(bot_token="  ").bot_token is None


def test_token_problems_never_echo_the_value() -> None:
    assert token_problems(TOKEN) == []
    problems = token_problems("https://t.me/BotFather secret-ish")
    assert problems and not any("secret-ish" in p for p in problems)


def test_admin_ids() -> None:
    settings = make_settings(admin_ids=f" {OWNER}, 222333444 ;{OWNER} ")
    assert settings.admin_list == [OWNER, 222333444] and settings.owner_id == OWNER
    with pytest.raises(ValueError, match="not a numeric id"):
        _ = make_settings(admin_ids="@owner").admin_list
    assert make_settings(admin_ids="").owner_id is None


def test_webhook_settings_are_checked() -> None:
    bad = make_settings(telegram_mode="webhook", webhook_url="http://x", webhook_secret="short")
    assert len(bad.webhook_problems()) == 2
    good = make_settings(
        telegram_mode="webhook",
        webhook_url="https://bot.example/telegram/webhook",
        webhook_secret="s" * 32,
    )
    assert good.webhook_problems() == []


def test_secrets_are_listed_for_redaction() -> None:
    settings = make_settings(bot_token=TOKEN, database_url="psql 'postgresql://u:pw@h/db'")
    assert settings.database_url.get_secret_value() == "postgresql://u:pw@h/db"  # type: ignore[union-attr]
    assert set(settings.secrets()) == {TOKEN, "postgresql://u:pw@h/db"}


# ---------------------------------------------------------------- commands


def test_parse_command() -> None:
    assert parse_command("/Start") == ("start", "")
    assert parse_command("/sourcesettings@RapNewsBot  @rap mode copy ") == (
        "sourcesettings",
        "@rap mode copy",
    )
    assert parse_command("سلام") is None
    assert parse_command("/" + "x" * 40) is None
    name, args = parse_command("/test " + "خ" * 900) or ("", "")
    assert name == "test" and len(args) == 500
    assert split_args("@rap cta_text اخبار رپ فارسی", 3) == ["@rap", "cta_text", "اخبار رپ فارسی"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("@Rap_Source", ChatRef(username="rap_source")),
        ("https://t.me/rap_source", ChatRef(username="rap_source")),
        ("t.me/s/rap_source/", ChatRef(username="rap_source")),
        ("-1001234567890", ChatRef(chat_id=-1001234567890)),
    ],
)
def test_chat_refs(raw: str, expected: ChatRef) -> None:
    assert chat_ref(raw) == expected


@pytest.mark.parametrize("raw", ["", "@ab", "https://example.com/x", "<b>x</b>", "@" + "a" * 40])
def test_bad_chat_refs_get_a_persian_answer(raw: str) -> None:
    answer = chat_ref(raw)
    assert isinstance(answer, str) and "کانال" in answer


def test_post_url_from_a_target_key() -> None:
    assert post_url("@rap_dest", 7) == "https://t.me/rap_dest/7"
    assert post_url("-1001234567890", 7) == "https://t.me/c/1234567890/7"
    assert post_url("-12345", 7) is None and post_url("@rap_dest", None) is None


# ---------------------------------------------------------------- channel settings


def test_source_settings_are_validated() -> None:
    settings = SourceSettings.defaults(SourceDefaults())
    changed = settings.with_value("mode", "rewrite").with_value("require_review", "روشن")
    assert changed.mode is Mode.REWRITE and changed.require_review is True
    assert changed.with_value("mode", "default").mode is None
    assert changed.with_value("edit_behavior", "ignore").edit_behavior is EditBehavior.IGNORE
    for key, raw in [
        ("mode", "magic"),
        ("priority", "101"),
        ("priority", "x"),
        ("require_review", "maybe"),
        ("unknown", "1"),
    ]:
        with pytest.raises(SettingError):
            settings.with_value(key, raw)


def test_destination_settings_are_validated() -> None:
    config = DestinationConfig.defaults(DestinationDefaults())
    assert config.with_value("cta_text", "  📢   اخبار  رپ ").cta_text == "📢 اخبار رپ"
    assert config.with_value("default_language", "EN").default_language == "en"
    for key, raw in [
        ("cta_text", "x" * 201),
        ("default_language", "de"),
        ("minimum_confidence", "-1"),
        ("edit_fallback", "explode"),
    ]:
        with pytest.raises(SettingError):
            config.with_value(key, raw)


def test_the_source_mode_wins_over_the_destination_default() -> None:
    source = SourceSettings.defaults(SourceDefaults())
    destination = DestinationConfig.defaults(DestinationDefaults())
    assert effective_mode(source, destination) is destination.default_mode
    assert effective_mode(source.with_value("mode", "copy"), destination) is Mode.COPY


# ---------------------------------------------------------------- backoff and cooldown


def test_backoff_grows_is_capped_and_jittered() -> None:
    cfg = PublishConfig()
    low = [backoff(n, cfg, 0.5) for n in range(1, 30)]
    assert low[0] == cfg.backoff_base_seconds and low[1] == 2 * cfg.backoff_base_seconds
    assert max(low) == cfg.backoff_max_seconds
    assert backoff(1, cfg, 0.0) == cfg.backoff_base_seconds * 0.5
    assert backoff(1, cfg, 1.0) == cfg.backoff_base_seconds * 1.5


async def _handler(event: Event) -> str:
    return "handled"


async def test_strangers_get_one_polite_answer_per_cooldown() -> None:
    api = FakeTelegram()
    now = [1000.0]
    admin_only = AdminOnly([OWNER], api, cooldown_seconds=60, clock=lambda: now[0])
    chain = [PrivateChatOnly(), admin_only]

    def private(user: int) -> Event:
        return Event(update_id=1, user_id=user, chat_id=user, chat_type="private")

    assert await run_chain(chain, private(OWNER), _handler) == "handled"
    for _ in range(3):
        assert await run_chain(chain, private(STRANGER), _handler) == "denied"
    now[0] += 61
    assert await run_chain(chain, private(STRANGER), _handler) == "denied"
    answers = [p["text"] for m, p in api.calls if m == "sendMessage"]
    assert answers == [ACCESS_DENIED, ACCESS_DENIED]  # once, then once again after the cooldown
    group = Event(update_id=2, user_id=OWNER, chat_id=-100, chat_type="supergroup")
    assert await run_chain(chain, group, _handler) == "ignored_not_private"
