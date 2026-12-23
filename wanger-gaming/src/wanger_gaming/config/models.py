"""Typed, validated configuration files (config/*.yaml). Every threshold lives here, not in code."""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from wanger_gaming.domain.enums import (
    ALWAYS_SENSITIVE,
    OFFICIAL_SOURCES,
    EventType,
    SourceScope,
    SourceType,
    Transport,
)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --------------------------------------------------------------------------------------------
# sources.yaml (the seed file of sources)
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
    scope: SourceScope = SourceScope.MIXED
    #: sites of one company count as one independent source (Phase 3); None = itself
    owner_group: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]{1,47}$")
    source_type: SourceType
    transport: Transport = Transport.RSS
    #: set by a human (the owner); the system and the AI never change it
    reliability_score: int = Field(ge=0, le=100)
    active: bool = True
    inactive_reason: str | None = None
    rss_url: str | None = None
    api_config: dict[str, Any] | None = None  # interface only (later phase)
    rate_limit: RateLimitConfig = RateLimitConfig()
    priority: int = Field(default=50, ge=0, le=100)
    notes: str | None = None

    @property
    def official(self) -> bool:
        return self.source_type in OFFICIAL_SOURCES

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
# gaming.yaml (taxonomy + the rules of the rule-based classification)
# --------------------------------------------------------------------------------------------


class KeywordSet(StrictModel):
    """Keywords per language. A trailing ``*`` matches any word ending (``remaster*``).

    Multi-word keywords match as phrases, case-insensitively, on normalized text.
    """

    en: list[str] = []
    fr: list[str] = []
    de: list[str] = []
    es: list[str] = []
    ru: list[str] = []
    fa: list[str] = []

    def for_language(self, language: str) -> list[str]:
        """The language's own keywords and the English ones (names and loan words)."""
        own: list[str] = getattr(self, language) if language != "en" else []
        return [*self.en, *own]


_ID = r"^[a-z0-9][a-z0-9_]{1,47}$"
_HASHTAG = r"^[^\s#\u200c]+$"  # Telegram cuts a hashtag at a space or a ZWNJ


class PlatformModel(StrictModel):
    name: str
    keywords: list[str] = Field(min_length=1)


class PlatformConfig(StrictModel):
    id: str = Field(pattern=_ID)
    name: str
    hashtag: str = Field(pattern=_HASHTAG)
    keywords: KeywordSet
    models: list[PlatformModel] = []


class NamedItem(StrictModel):
    """A publisher / studio, or a game series. Official names: the same in every language."""

    id: str = Field(pattern=_ID)
    name: str
    hashtag: str | None = Field(default=None, pattern=_HASHTAG)
    keywords: list[str] = Field(min_length=1)


class EventRule(StrictModel):
    id: EventType
    sensitive: bool = False
    lead: bool = False  # look in the first lines of the text too, not only in the title
    keywords: KeywordSet


class NoiseRule(StrictModel):
    id: str = Field(pattern=_ID)
    everywhere: bool = False
    except_events: list[EventType] = []
    keywords: KeywordSet
    patterns: list[str] = []  # regular expressions on the normalized (lower-case) title

    @field_validator("patterns")
    @classmethod
    def _compiles(cls, patterns: list[str]) -> list[str]:
        for pattern in patterns:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"invalid pattern {pattern!r}: {exc}") from exc
        return patterns


class GamingFile(StrictModel):
    version: int = 1
    #: languages with keywords: a source in another language cannot be active
    languages: list[str] = Field(min_length=1)
    game_terms: KeywordSet
    offtopic: KeywordSet
    #: title phrases that reject an item even when the title also has a game term
    offtopic_always: KeywordSet = KeywordSet()
    accusations: KeywordSet
    platforms: list[PlatformConfig]
    publishers: list[NamedItem]
    franchises: list[NamedItem]
    events: list[EventRule]
    noise: list[NoiseRule]
    generic_hashtag: str = Field(default="Gaming", pattern=_HASHTAG)

    @model_validator(mode="after")
    def _check(self) -> GamingFile:
        groups: dict[str, list[str]] = {
            "platform": [p.id for p in self.platforms],
            "publisher": [p.id for p in self.publishers],
            "franchise": [f.id for f in self.franchises],
            "event": [e.id.value for e in self.events],
            "noise": [n.id for n in self.noise],
        }
        for kind, ids in groups.items():
            if len(ids) != len(set(ids)):
                raise ValueError(f"duplicate {kind} id")
        known = set(KeywordSet.model_fields)
        if unknown := set(self.languages) - known:
            raise ValueError(f"no keyword lists for languages: {sorted(unknown)}")
        sensitive = {e.id for e in self.events if e.sensitive}
        if missing := ALWAYS_SENSITIVE - sensitive:
            names = sorted(e.value for e in missing)
            raise ValueError(f"these events must be present and sensitive: {names}")
        for event in self.events:
            for language in self.languages if event.sensitive else []:
                if not getattr(event.keywords, language):
                    raise ValueError(f"sensitive event {event.id}: no {language} keywords")
        return self


# --------------------------------------------------------------------------------------------
# pipeline.yaml
# --------------------------------------------------------------------------------------------


class HttpConfig(StrictModel):
    user_agent: str = "WangerGamingBot/0.1 (RSS reader)"
    robots_user_agent: str = "WangerGamingBot"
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
    #: how much of the text is read by the rules (some feeds carry whole articles)
    lead_chars: int = Field(default=500, ge=50, le=5000)
    #: an item of a mixed source needs at least this to count as gaming
    min_gaming_score: int = Field(default=2, ge=1)
    max_hashtags: int = Field(default=3, ge=0, le=3)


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


class RetentionConfig(StrictModel):
    """Keeps the free database small. Rows with a publish or duplicate key are never deleted."""

    log_days: int = Field(default=14, ge=1)
    #: older articles keep their title, link and keys; only the stored text is emptied
    text_days: int = Field(default=30, ge=7)


class WorkerConfig(StrictModel):
    """The always-on server (``serve``, deploy/)."""

    interval_seconds: float = Field(default=60, ge=15)
    heartbeat_seconds: float = Field(default=60, ge=10)
    #: scheduled Actions runs stand by while the heartbeat is younger than this
    fallback_after_minutes: float = Field(default=5, gt=0)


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
    worker: WorkerConfig = WorkerConfig()
    retention: RetentionConfig = RetentionConfig()


class AppConfig(StrictModel):
    sources: SourcesFile
    gaming: GamingFile
    pipeline: PipelineConfig

    @model_validator(mode="after")
    def _references(self) -> AppConfig:
        for source in self.active_sources:
            if source.language not in self.gaming.languages:
                raise ValueError(
                    f"source {source.id}: language {source.language!r} has no keywords in "
                    "gaming.yaml, so sensitive news could not be recognised"
                )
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
