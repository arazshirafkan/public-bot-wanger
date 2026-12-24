"""Settings models the core itself needs (the bot's config files embed them)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class HttpConfig(StrictModel):
    user_agent: str = "WangerStudyBot/0.1 (RSS reader)"
    robots_user_agent: str = "WangerStudyBot"
    timeout_seconds: float = Field(default=15, gt=0, le=120)
    connect_timeout_seconds: float = Field(default=5, gt=0, le=60)
    max_response_bytes: int = Field(default=5_000_000, ge=10_000)
    max_redirects: int = Field(default=5, ge=0, le=10)
    retries: int = Field(default=2, ge=0, le=5)
    backoff_base_seconds: float = Field(default=0.5, ge=0)
    backoff_max_seconds: float = Field(default=8, ge=0)
    retry_after_max_seconds: float = Field(default=20, ge=0)
    concurrency: int = Field(default=6, ge=1, le=32)
    allowed_ports: list[int] = [80, 443]
    respect_robots_txt: bool = True
    robots_cache_hours: int = Field(default=24, ge=1)


class AIConfig(StrictModel):
    """Gemini's free tier. The quota numbers are ours and conservative: Google's limits are per
    project (AI Studio, rate limits) and may be lower or higher."""

    enabled: bool = True
    model: str = "gemini-3.5-flash-lite"
    verify_model: str | None = None  # None: the same model
    fallback_models: tuple[str, ...] = ("gemini-3.6-flash",)  # when a model is overloaded
    api_base: str = "https://generativelanguage.googleapis.com/v1beta"
    schema_mode: Literal["json_schema", "prompt_only"] = "json_schema"
    thinking_level: str | None = "minimal"
    temperature: float = Field(default=0.2, ge=0, le=2)
    max_output_tokens: int = Field(default=8192, ge=256)
    timeout_seconds: float = Field(default=90, gt=0)
    articles_per_call: int = Field(default=3, ge=1, le=10)
    requests_per_minute: float = Field(default=10, gt=0)
    max_input_chars_per_article: int = Field(default=6000, ge=500)
    max_calls_per_run: int = Field(default=8, ge=0)
    max_calls_per_day: int = Field(default=200, ge=0)
    pace_daily_quota: bool = True  # spread the day's calls over the day
    run_interval_minutes: float = Field(default=30, gt=0)
    dry_run_max_calls: int = Field(default=2, ge=0)
    quota_reset_timezone: str = "America/Los_Angeles"
    max_attempts: int = Field(default=3, ge=1)  # per item, then a human
    output_language: Literal["fa"] = "fa"

    @property
    def verifier(self) -> str:
        return self.verify_model or self.model
