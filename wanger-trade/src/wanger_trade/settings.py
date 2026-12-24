"""Environment settings (secrets and per-deployment values). Never hard-code any of these.

Every name carries the bot's own prefix ``WANGER_TRADE_`` (repository rule), so the bot token is
``WANGER_TRADE_BOT_TOKEN`` and can never collide with the owner's other bots.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from wanger_trade.domain.chatref import ChatRef
from wanger_trade.domain.enums import PublishMode

ENV_PREFIX = "WANGER_TRADE_"
_BOT_PREFIX = re.compile(r"^bot\d+:", re.IGNORECASE)
#: the shape of a Bot API token: digits, one colon, ~35 URL-safe characters
TOKEN_SHAPE = re.compile(r"\d{5,}:[A-Za-z0-9_-]{30,}")


def describe_db_error(exc: BaseException) -> str:
    """A database connection error in one line, without the URL or the password."""
    text = str(exc)
    if "password authentication failed" in text:
        return "the database rejected the password — check WANGER_TRADE_DATABASE_URL"
    if "could not translate host name" in text or "Name or service not known" in text:
        return "the database host name is wrong — check WANGER_TRADE_DATABASE_URL"
    if "does not exist" in text and "database" in text:
        return "the database name in WANGER_TRADE_DATABASE_URL does not exist"
    if "timeout" in text.lower():
        return "the database did not answer in time (is the project suspended or deleted?)"
    return f"cannot connect to the database ({type(exc).__name__})"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix=ENV_PREFIX, env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    bot_token: SecretStr | None = None
    database_url: SecretStr | None = None
    gemini_api_key: SecretStr | None = None  # Persian summaries (Gemini free tier)
    #: optional free Demo key, used only with config/market_data.yaml → coingecko.enabled
    coingecko_api_key: SecretStr | None = None
    #: the read-only dashboard of `serve` (≥ 16 characters); empty = no dashboard
    dashboard_token: SecretStr | None = None
    #: the mother bot's webhook (https) and the HMAC secret; one of them empty = off
    mother_url: SecretStr | None = None
    mother_secret: SecretStr | None = None
    #: the owner's numeric Telegram id. Read from the environment, never hard-coded.
    owner_id: int | None = None
    admin_ids: str = ""  # comma-separated numeric ids, besides the owner
    #: the main channel (numeric -100…). only PUBLISH_MODE=main with the AI active
    telegram_channel_id: str = ""
    #: the test channel (numeric -100…): PUBLISH_MODE=test
    telegram_test_channel_id: str = ""
    publish_mode: PublishMode = PublishMode.DRY_RUN
    #: overrides of config/pipeline.yaml → publish (empty = the file's value)
    max_article_age_hours: float | None = Field(default=None, gt=0)
    max_posts_per_run: int | None = Field(default=None, ge=0, le=100)
    config_dir: Path = Path("config")
    prompts_dir: Path = Path("prompts")
    log_level: str = "INFO"
    log_format: Literal["json", "text"] = "json"
    telegram_api_base: str = "https://api.telegram.org"

    @field_validator(
        "bot_token",
        "database_url",
        "gemini_api_key",
        "coingecko_api_key",
        "dashboard_token",
        "mother_url",
        "mother_secret",
        mode="before",
    )
    @classmethod
    def _empty_is_none(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip().strip("\"'")
            return value or None
        return value

    @field_validator("owner_id", "max_article_age_hours", "max_posts_per_run", mode="before")
    @classmethod
    def _empty_number_is_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("dashboard_token", mode="after")
    @classmethod
    def _long_token(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and len(value.get_secret_value()) < 16:
            raise ValueError("WANGER_TRADE_DASHBOARD_TOKEN needs at least 16 characters")
        return value

    @field_validator("mother_url", mode="after")
    @classmethod
    def _https(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not value.get_secret_value().lower().startswith("https://"):
            raise ValueError("WANGER_TRADE_MOTHER_URL must be an https:// address")
        return value

    @field_validator("bot_token", mode="after")
    @classmethod
    def _bare_token(cls, value: SecretStr | None) -> SecretStr | None:
        # tolerate "bot123:ABC" (the form inside API URLs) and BotFather's whole message
        if value is not None:
            raw = value.get_secret_value()
            if _BOT_PREFIX.match(raw):
                raw = raw[3:]
            if not TOKEN_SHAPE.fullmatch(raw):
                found = set(TOKEN_SHAPE.findall(raw))
                if len(found) == 1:
                    raw = found.pop()
            return SecretStr(raw)
        return value

    @property
    def admin_id_set(self) -> frozenset[int]:
        ids: set[int] = set() if self.owner_id is None else {self.owner_id}
        for part in self.admin_ids.replace(";", ",").split(","):
            part = part.strip()
            if part:
                ids.add(int(part))
        return frozenset(ids)

    @property
    def test_channel_ref(self) -> ChatRef | None:
        raw = self.telegram_test_channel_id.strip()
        return ChatRef.parse(raw) if raw else None

    @property
    def main_channel_ref(self) -> ChatRef | None:
        raw = self.telegram_channel_id.strip()
        return ChatRef.parse(raw) if raw else None

    def secrets(self) -> list[str]:
        """Secret values, for log redaction."""
        return [
            s.get_secret_value()
            for s in (
                self.bot_token,
                self.database_url,
                self.gemini_api_key,
                self.coingecko_api_key,
                self.dashboard_token,
                self.mother_url,
                self.mother_secret,
            )
            if s is not None and s.get_secret_value()
        ]
