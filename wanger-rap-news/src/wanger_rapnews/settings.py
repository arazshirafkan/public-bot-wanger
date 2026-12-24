"""Environment settings: secrets and per-deployment values, all prefixed ``WANGER_RAPNEWS_``
(spec §0.4: the token is ``WANGER_RAPNEWS_BOT_TOKEN``). Nothing secret is hard-coded."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ENV_PREFIX = "WANGER_RAPNEWS_"
_BOT_PREFIX = re.compile(r"^bot\d+:", re.IGNORECASE)
#: the shape of a Bot API token: digits, one colon, ~35 URL-safe characters (core)
TOKEN_SHAPE = re.compile(r"\d{5,}:[A-Za-z0-9_-]{30,}")
#: Telegram's rule for setWebhook's secret_token
WEBHOOK_SECRET_SHAPE = re.compile(r"[A-Za-z0-9_-]{16,256}")
#: Phase 6 (D-49): the dashboard's login token — long and random (secrets.token_urlsafe(32))
DASHBOARD_TOKEN_SHAPE = re.compile(r"[A-Za-z0-9_-]{32,256}")
#: Phase 6 (D-50): the mother bot's signing key
MOTHER_SECRET_MIN = 32
ROLES = ("app", "worker", "scheduler")


def token_problems(raw: str) -> list[str]:
    """Why a value is not a bot token — described without revealing it (core)."""
    if TOKEN_SHAPE.fullmatch(raw):
        return []
    hints = []
    if any(ch.isspace() for ch in raw):
        hints.append("it contains spaces or line breaks")
    if "http" in raw.lower() or "/" in raw:
        hints.append("it looks like a link, not a token")
    colons = raw.count(":")
    if colons != 1:
        hints.append(f"a token has exactly one ':' (this value has {colons})")
    elif not raw.split(":", 1)[0].isdigit():
        hints.append("the part before ':' must be digits only")
    if len(raw) < 40:
        hints.append(f"it is too short ({len(raw)} characters; a token has about 46)")
    return hints or ["it has characters a token never has"]


def describe_db_error(exc: BaseException) -> str:
    """A database connection error in one line, without the URL or the password (core)."""
    text = str(exc)
    if "password authentication failed" in text:
        return "the database rejected the password — check WANGER_RAPNEWS_DATABASE_URL"
    if "could not translate host name" in text or "Name or service not known" in text:
        return "the database host name is wrong — check WANGER_RAPNEWS_DATABASE_URL"
    if "does not exist" in text and "database" in text:
        return "the database name in WANGER_RAPNEWS_DATABASE_URL does not exist"
    if "timeout" in text.lower():
        return "the database did not answer in time (is the project suspended or deleted?)"
    return f"cannot connect to the database ({type(exc).__name__})"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix=ENV_PREFIX, env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    bot_token: SecretStr | None = None
    database_url: SecretStr | None = None
    #: optional: wake-ups and send pacing shared between processes (docs/DECISIONS.md D-03)
    redis_url: SecretStr | None = None
    #: comma-separated numeric Telegram ids; the FIRST one is the owner (spec §8)
    admin_ids: str = ""
    telegram_mode: Literal["polling", "webhook"] = "polling"
    #: webhook mode: the public HTTPS URL Telegram posts to (…/telegram/webhook)
    webhook_url: str = ""
    #: webhook mode: setWebhook's secret_token, checked on every request (16–256 of A-Za-z0-9_-)
    webhook_secret: SecretStr | None = None
    http_host: str = "0.0.0.0"  # noqa: S104 — inside the container; the compose file binds it
    http_port: int = 8080
    config_dir: Path = Path("config")
    templates_dir: Path = Path("templates")
    prompts_dir: Path = Path("prompts")
    log_level: str = "INFO"
    log_format: Literal["json", "text"] = "json"
    telegram_api_base: str = "https://api.telegram.org"
    #: Phase 2 (D-21): this bot's own Google AI Studio key — never another bot's
    gemini_api_key: SecretStr | None = None
    #: Phase 6 (D-49): the read-only web dashboard's login token (at least 32 characters);
    #: unset = no dashboard (/dashboard answers 404)
    dashboard_token: SecretStr | None = None
    #: Phase 6 (D-50): the mother bot's https endpoint and the key its events are signed with;
    #: unset = nothing leaves the bot
    mother_url: str = ""
    mother_secret: SecretStr | None = None

    @field_validator("dashboard_token", "mother_secret", mode="before")
    @classmethod
    def _phase6_empty_is_none(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip().strip("\"'")
            return value or None
        return value

    @field_validator("mother_url", mode="before")
    @classmethod
    def _phase6_url(cls, value: object) -> object:
        return value.strip().strip("\"'") if isinstance(value, str) else value

    @field_validator(
        "bot_token", "database_url", "redis_url", "webhook_secret", "gemini_api_key", mode="before"
    )
    @classmethod
    def _empty_is_none(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip().strip("\"'")
            return value or None
        return value

    @field_validator("bot_token", mode="after")
    @classmethod
    def _bare_token(cls, value: SecretStr | None) -> SecretStr | None:
        # core: tolerate "bot123:ABC" or a token pasted inside a longer text (one token → it)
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

    @field_validator("database_url", mode="after")
    @classmethod
    def _bare_url(cls, value: SecretStr | None) -> SecretStr | None:
        # core: tolerate Neon's "psql 'postgresql://…'" snippet pasted whole
        if value is not None:
            raw = value.get_secret_value()
            if raw.startswith("psql "):
                return SecretStr(raw[5:].strip().strip("\"'"))
        return value

    @property
    def admin_list(self) -> list[int]:
        """Admin ids in the order given (the first is the owner). Bad entries raise."""
        out: list[int] = []
        for part in self.admin_ids.replace(";", ",").split(","):
            part = part.strip()
            if not part:
                continue
            if not re.fullmatch(r"\d{3,20}", part):
                raise ValueError(f"WANGER_RAPNEWS_ADMIN_IDS: {part!r} is not a numeric id")
            if int(part) not in out:
                out.append(int(part))
        return out

    @property
    def owner_id(self) -> int | None:
        admins = self.admin_list
        return admins[0] if admins else None

    def webhook_problems(self) -> list[str]:
        problems = []
        if not self.webhook_url.startswith("https://"):
            problems.append("WANGER_RAPNEWS_WEBHOOK_URL must be an https:// URL")
        secret = self.webhook_secret.get_secret_value() if self.webhook_secret else ""
        if not WEBHOOK_SECRET_SHAPE.fullmatch(secret):
            problems.append(
                "WANGER_RAPNEWS_WEBHOOK_SECRET must be 16–256 characters of A-Z a-z 0-9 _ -"
            )
        return problems

    @property
    def dashboard_enabled(self) -> bool:
        return self.dashboard_token is not None and not self.dashboard_problems()

    def dashboard_problems(self) -> list[str]:
        """Phase 6 (D-49): an unset token is no problem (no dashboard); a short one is."""
        if self.dashboard_token is None:
            return []
        token = self.dashboard_token.get_secret_value()
        if not DASHBOARD_TOKEN_SHAPE.fullmatch(token):
            return [
                "WANGER_RAPNEWS_DASHBOARD_TOKEN must be 32–256 characters of A-Z a-z 0-9 _ - "
                '(for example: python -c "import secrets; print(secrets.token_urlsafe(32))")'
            ]
        return []

    @property
    def mother_enabled(self) -> bool:
        return bool(self.mother_url) and not self.mother_problems()

    def mother_problems(self) -> list[str]:
        """Phase 6 (D-50): both or neither; an https URL; a long key."""
        if not self.mother_url and self.mother_secret is None:
            return []
        problems = []
        if not self.mother_url.startswith("https://") or len(self.mother_url) > 2000:
            problems.append("WANGER_RAPNEWS_MOTHER_URL must be an https:// URL")
        secret = self.mother_secret.get_secret_value() if self.mother_secret else ""
        if len(secret) < MOTHER_SECRET_MIN:
            problems.append(
                f"WANGER_RAPNEWS_MOTHER_SECRET must be at least {MOTHER_SECRET_MIN} characters"
            )
        return problems

    def secrets(self) -> list[str]:
        """Secret values, for log redaction."""
        out = []
        for secret in (
            self.bot_token,
            self.database_url,
            self.redis_url,
            self.webhook_secret,
            self.gemini_api_key,
        ):
            if secret is not None and secret.get_secret_value():
                out.append(secret.get_secret_value())
        # Phase 6: the dashboard token, the mother bot's key and its URL (a path may hold a key)
        for extra in (self.dashboard_token, self.mother_secret):
            if extra is not None and extra.get_secret_value():
                out.append(extra.get_secret_value())
        if self.mother_url:
            out.append(self.mother_url)
        return out
