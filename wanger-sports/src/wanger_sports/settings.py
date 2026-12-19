"""Environment settings (secrets and per-deployment values). Never hard-code any of these.

Every name carries the bot's own prefix ``WANGER_SPORTS_`` (repository rule), so the bot token is
``WANGER_SPORTS_BOT_TOKEN`` and can never collide with the owner's other bots.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from wanger_sports.domain.chatref import ChatRef
from wanger_sports.domain.enums import PublishMode

ENV_PREFIX = "WANGER_SPORTS_"
_BOT_PREFIX = re.compile(r"^bot\d+:", re.IGNORECASE)
#: the shape of a Bot API token: digits, one colon, ~35 URL-safe characters
TOKEN_SHAPE = re.compile(r"\d{5,}:[A-Za-z0-9_-]{30,}")


def describe_db_error(exc: BaseException) -> str:
    """A database connection error in one line, without the URL or the password."""
    text = str(exc)
    if "password authentication failed" in text:
        return "the database rejected the password — check WANGER_SPORTS_DATABASE_URL"
    if "could not translate host name" in text or "Name or service not known" in text:
        return "the database host name is wrong — check WANGER_SPORTS_DATABASE_URL"
    if "does not exist" in text and "database" in text:
        return "the database name in WANGER_SPORTS_DATABASE_URL does not exist"
    if "timeout" in text.lower():
        return "the database did not answer in time (is the project suspended or deleted?)"
    return f"cannot connect to the database ({type(exc).__name__})"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix=ENV_PREFIX, env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    bot_token: SecretStr | None = None
    database_url: SecretStr | None = None
    gemini_api_key: SecretStr | None = None  # Phase 2: Persian summaries (Gemini free tier)
    #: Phase 4: football-data.org free plan (fixtures, results, standings); empty = no data
    football_data_key: SecretStr | None = None
    #: Phase 6: the mother bot's webhook (https) and the HMAC secret; both empty = off
    mother_url: SecretStr | None = None
    mother_secret: SecretStr | None = None
    #: Phase 7: the read-only dashboard/API token (empty = the dashboard refuses every request)
    dashboard_token: SecretStr | None = None
    #: the owner's numeric Telegram id. Read from the environment, never hard-coded.
    owner_id: int | None = None
    admin_ids: str = ""  # comma-separated numeric ids, besides the owner
    #: the main channel (numeric -100…): only PUBLISH_MODE=main with the AI active (spec B2)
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
        "football_data_key",
        "mother_url",
        "mother_secret",
        "dashboard_token",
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
                self.football_data_key,
                self.mother_url,
                self.mother_secret,
                self.dashboard_token,
            )
            if s is not None and s.get_secret_value()
        ]
