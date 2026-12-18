"""Typed, validated configuration files (config/*.yaml). Every threshold lives here, not in code."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from wanger_sports.domain.enums import SourceType, Transport


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --------------------------------------------------------------------------------------------
# sources.yaml (the seed file of sources; spec A5)
# --------------------------------------------------------------------------------------------


class RateLimitConfig(StrictModel):
    min_fetch_interval_minutes: int = Field(default=10, ge=0, le=1440)
    max_new_items_per_hour: int = Field(default=30, ge=1, le=1000)


class SourceConfig(StrictModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{1,63}$")
    name: str = Field(min_length=1, max_length=120)
    domain: str | None = None
    country: str | None = Field(default=None, pattern=r"^([A-Z]{2}|INT)$")
    language: str = Field(pattern=r"^[a-z]{2}$")
    #: default sport of a single-sport feed; None for a multi-sport feed (keywords decide)
    sport: str | None = None
    league: str | None = None  # a competition id from sports.yaml, for a single-league feed
    source_type: SourceType
    transport: Transport = Transport.RSS
    #: set by a human (the owner); the system and the AI never change it (spec B1.3)
    reliability_score: int = Field(ge=0, le=100)
    active: bool = True
    inactive_reason: str | None = None
    rss_url: str | None = None
    api_config: dict[str, Any] | None = None  # interface only (later phase)
    scraping_config: dict[str, Any] | None = None  # interface only (later phase)
    rate_limit: RateLimitConfig = RateLimitConfig()
    priority: int = Field(default=50, ge=0, le=100)
    notes: str | None = None

    @model_validator(mode="after")
    def _check_transport(self) -> SourceConfig:
        if self.transport is Transport.RSS:
            if self.active and not self.rss_url:
                raise ValueError(f"source {self.id}: an active rss source needs rss_url")
            if self.rss_url and not self.rss_url.startswith(("https://", "http://")):
                raise ValueError(f"source {self.id}: rss_url must be http(s)")
        elif self.active:
            raise ValueError(f"source {self.id}: transport {self.transport} is not implemented yet")
        return self


class SourcesFile(StrictModel):
    version: int = 1
    sources: list[SourceConfig]

    @field_validator("sources")
    @classmethod
    def _unique_ids(cls, sources: list[SourceConfig]) -> list[SourceConfig]:
        seen: set[str] = set()
        for source in sources:
            if source.id in seen:
                raise ValueError(f"duplicate source id: {source.id}")
            seen.add(source.id)
        return sources


# --------------------------------------------------------------------------------------------
# sports.yaml (taxonomy + rule-based classification keywords; spec C1, B1.6)
# --------------------------------------------------------------------------------------------


class KeywordSet(StrictModel):
    """Keywords per language. A trailing ``*`` matches any word ending (``footballer*``).

    Multi-word keywords match as phrases. Matching is case-insensitive on normalized text.
    """

    en: list[str] = []
    fa: list[str] = []

    def all(self) -> list[str]:
        return [*self.en, *self.fa]


class CompetitionConfig(StrictModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{1,47}$")
    name_en: str
    name_fa: str
    hashtag: str = Field(pattern=r"^[^\s#]+$")
    country: str | None = None  # a country code, or a confederation (UEFA, FIFA …)
    keywords: KeywordSet = KeywordSet()


class SportConfig(StrictModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{1,31}$")
    name_en: str
    name_fa: str
    hashtag: str = Field(pattern=r"^[^\s#]+$")
    active: bool = True
    weight: int = Field(default=50, ge=0, le=100)  # base importance (Phase 2 scoring input)
    keywords: KeywordSet = KeywordSet()
    competitions: list[CompetitionConfig] = []


class SportsFile(StrictModel):
    version: int = 1
    sports: list[SportConfig]

    @field_validator("sports")
    @classmethod
    def _unique(cls, sports: list[SportConfig]) -> list[SportConfig]:
        ids = [s.id for s in sports]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate sport id")
        comps = [c.id for s in sports for c in s.competitions]
        if len(comps) != len(set(comps)):
            raise ValueError("duplicate competition id")
        return sports

    def get(self, sport_id: str | None) -> SportConfig | None:
        return next((s for s in self.sports if s.id == sport_id), None)

    def competition(self, competition_id: str | None) -> CompetitionConfig | None:
        for sport in self.sports:
            for comp in sport.competitions:
                if comp.id == competition_id:
                    return comp
        return None


# --------------------------------------------------------------------------------------------
# pipeline.yaml
# --------------------------------------------------------------------------------------------


class HttpConfig(StrictModel):
    user_agent: str = "WangerSportsBot/0.1 (RSS reader)"
    robots_user_agent: str = "WangerSportsBot"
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


class CircuitBreakerConfig(StrictModel):
    failure_threshold: int = Field(default=4, ge=1)
    cooldown_minutes: int = Field(default=30, ge=1)
    max_cooldown_minutes: int = Field(default=1440, ge=1)


class IngestConfig(StrictModel):
    max_entries_per_feed: int = Field(default=50, ge=1, le=500)
    max_future_skew_minutes: int = Field(default=30, ge=0)
    min_title_chars: int = Field(default=8, ge=1)
    max_title_chars: int = Field(default=400, ge=20)
    max_description_chars: int = Field(default=4000, ge=100)
    max_content_chars: int = Field(default=20000, ge=100)


class DedupConfig(StrictModel):
    tracking_params: list[str] = []
    tracking_param_prefixes: list[str] = ["utm_"]
    strip_host_prefixes: list[str] = ["www.", "m."]
    # level 2a: SimHash prefilter + token Jaccard confirmation (text)
    near_duplicate_max_hamming: int = Field(default=12, ge=0, le=32)
    near_duplicate_min_jaccard: float = Field(default=0.8, gt=0, le=1)
    near_duplicate_same_numbers: bool = True
    near_duplicate_min_tokens: int = Field(default=8, ge=1)
    # level 2b: rapidfuzz title similarity (``ratio``, 0–100), plus the same numbers in both
    title_min_ratio: float = Field(default=92, gt=0, le=100)
    title_min_tokens: int = Field(default=4, ge=1)
    window_hours: int = Field(default=72, ge=1)
    max_candidates: int = Field(default=5000, ge=10)
    shingle_size: int = Field(default=2, ge=1, le=8)


class ClassificationConfig(StrictModel):
    title_weight: int = Field(default=3, ge=0)
    body_weight: int = Field(default=1, ge=0)
    tag_weight: int = Field(default=2, ge=0)
    min_sport_score: int = Field(default=2, ge=1)
    #: a single-sport source keeps its sport unless another sport scores this much more
    source_default_margin: int = Field(default=6, ge=0)
    min_competition_score: int = Field(default=2, ge=1)
    max_hashtags: int = Field(default=3, ge=0, le=3)
    generic_hashtag: str = "ورزش"
    unknown_sport: str = "other"


class PublishConfig(StrictModel):
    max_posts_per_run: int = Field(default=5, ge=0, le=100)
    max_article_age_hours: float = Field(default=6, gt=0)
    min_interval_seconds: float = Field(default=3, ge=0)
    max_attempts: int = Field(default=3, ge=1, le=10)
    message_limit: int = Field(default=4096, ge=200, le=4096)
    link_preview: bool = False
    #: a claim older than this is a crashed send: marked uncertain, never re-sent
    claim_ttl_minutes: int = Field(default=15, ge=1)


class LockConfig(StrictModel):
    run_ttl_minutes: int = Field(default=20, ge=1)


class TelegramConfig(StrictModel):
    request_timeout_seconds: float = Field(default=20, gt=0)
    rate_limit_max_wait_seconds: float = Field(default=30, ge=0)


class PipelineConfig(StrictModel):
    timezone: str = "Asia/Tehran"
    http: HttpConfig = HttpConfig()
    circuit_breaker: CircuitBreakerConfig = CircuitBreakerConfig()
    ingest: IngestConfig = IngestConfig()
    dedup: DedupConfig = DedupConfig()
    classification: ClassificationConfig = ClassificationConfig()
    publish: PublishConfig = PublishConfig()
    locks: LockConfig = LockConfig()
    telegram: TelegramConfig = TelegramConfig()


class AppConfig(StrictModel):
    sources: SourcesFile
    sports: SportsFile
    pipeline: PipelineConfig

    @model_validator(mode="after")
    def _references(self) -> AppConfig:
        unknown = self.pipeline.classification.unknown_sport
        if self.sports.get(unknown) is None:
            raise ValueError(f"classification.unknown_sport {unknown!r} is not in sports.yaml")
        for source in self.sources.sources:
            if source.sport is not None and self.sports.get(source.sport) is None:
                raise ValueError(f"source {source.id}: unknown sport {source.sport!r}")
            if source.league is not None and self.sports.competition(source.league) is None:
                raise ValueError(f"source {source.id}: unknown league {source.league!r}")
        return self

    @property
    def active_sources(self) -> list[SourceConfig]:
        return [s for s in self.sources.sources if s.active]

    def source(self, source_id: str) -> SourceConfig | None:
        return next((s for s in self.sources.sources if s.id == source_id), None)

    def with_publish(self, **changes: Any) -> AppConfig:
        """A copy with publish settings replaced (env overrides: MAX_POSTS_PER_RUN …)."""
        publish = self.pipeline.publish.model_copy(update=changes)
        pipeline = self.pipeline.model_copy(update={"publish": publish})
        return self.model_copy(update={"pipeline": pipeline})
