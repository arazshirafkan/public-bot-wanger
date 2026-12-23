"""Typed, validated configuration files (config/*.yaml). Every threshold lives here, not in code."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from wanger_trade.domain.enums import MANDATORY_REVIEW, EventType, SourceType, Transport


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
    #: sources of one newsroom/institution share a group: they count as ONE independent source
    owner_group: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{1,47}$")
    #: default market of a single-market feed; None for a multi-market feed (keywords decide)
    market: str | None = None
    #: event type of a single-purpose feed (a CPI feed is always economic_data)
    default_event: EventType | None = None
    #: False only for a feed that holds nothing but market news (e.g. the FOMC statements)
    evidence_required: bool = True
    source_type: SourceType
    transport: Transport = Transport.RSS
    #: set by a human (the owner); the system and the AI never change it
    reliability_score: int = Field(ge=0, le=100)
    active: bool = True
    inactive_reason: str | None = None
    rss_url: str | None = None
    #: this site's sponsored / press-release / technical sections (besides editorial.yaml's)
    exclude_tags: list[str] = []
    exclude_url_parts: list[str] = []
    exclude_titles: list[str] = []
    rate_limit: RateLimitConfig = RateLimitConfig()
    priority: int = Field(default=50, ge=0, le=100)
    #: what the publisher's terms say about reuse (read by a human/at setup; docs/SOURCES_CHECK.md)
    terms: str = Field(min_length=1)
    notes: str | None = None

    @property
    def is_official(self) -> bool:
        return self.source_type.is_official

    @model_validator(mode="after")
    def _check_transport(self) -> SourceConfig:
        if not self.active and not self.inactive_reason:
            raise ValueError(f"source {self.id}: an inactive source needs inactive_reason")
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
# markets.yaml (taxonomy: markets, assets, keywords)
# --------------------------------------------------------------------------------------------


class KeywordSet(StrictModel):
    """Keywords per language. A trailing ``*`` matches any word ending (``stablecoin*``).

    Multi-word keywords match as phrases. Matching is case-insensitive on normalized text.
    """

    en: list[str] = []
    fa: list[str] = []

    def all(self) -> list[str]:
        return [*self.en, *self.fa]


HASHTAG = r"^[^\s#\u200c-]+$"


class MarketConfig(StrictModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{1,31}$")
    name_en: str
    name_fa: str
    hashtag: str = Field(pattern=HASHTAG)
    icon: str = Field(min_length=1, max_length=4)
    active: bool = True
    weight: int = Field(default=50, ge=0, le=100)  # base importance (Phase 2 scoring input)
    #: a price_move below this (absolute percent) is a small move: not news
    price_move_min_percent: float = Field(gt=0, le=100)
    keywords: KeywordSet = KeywordSet()


class AssetConfig(StrictModel):
    symbol: str = Field(pattern=r"^[A-Z0-9][A-Z0-9./]{0,14}$")
    market: str
    name_en: str
    name_fa: str
    hashtag: str = Field(pattern=HASHTAG)
    #: other spellings of the symbol, matched case-sensitively like the symbol (EURUSD)
    symbols: list[str] = []
    #: an ordinary word too (ONE, GAS, LINK): the bare symbol is no evidence; it needs the
    #: asset's name, a cashtag ($LINK) or a trading pair (LINK/USDT)
    ambiguous: bool = False
    keywords: KeywordSet = KeywordSet()


class MarketsFile(StrictModel):
    version: int = 1
    markets: list[MarketConfig]
    assets: list[AssetConfig] = []

    @model_validator(mode="after")
    def _check(self) -> MarketsFile:
        ids = [m.id for m in self.markets]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate market id")
        symbols = [a.symbol for a in self.assets]
        if len(symbols) != len(set(symbols)):
            raise ValueError("duplicate asset symbol")
        for asset in self.assets:
            if asset.market not in ids:
                raise ValueError(f"asset {asset.symbol}: unknown market {asset.market!r}")
        return self

    def get(self, market_id: str | None) -> MarketConfig | None:
        return next((m for m in self.markets if m.id == market_id), None)

    def asset(self, symbol: str) -> AssetConfig | None:
        return next((a for a in self.assets if a.symbol == symbol), None)


# --------------------------------------------------------------------------------------------
# events.yaml (event types, in order of precedence) and editorial.yaml (what never goes out)
# --------------------------------------------------------------------------------------------


class EventConfig(StrictModel):
    id: EventType
    name_fa: str
    icon: str | None = None  # None: the market's icon
    keywords: KeywordSet = KeywordSet()


class EventsFile(StrictModel):
    version: int = 1
    #: the first event with a hit wins, so the order is the precedence
    events: list[EventConfig]

    @field_validator("events")
    @classmethod
    def _complete(cls, events: list[EventConfig]) -> list[EventConfig]:
        ids = [e.id for e in events]
        missing = set(EventType) - set(ids)
        if len(ids) != len(set(ids)) or missing:
            raise ValueError(f"every event type exactly once (missing: {sorted(missing)})")
        return events

    def get(self, event: str | None) -> EventConfig | None:
        return next((e for e in self.events if e.id.value == event), None)


class EditorialFile(StrictModel):
    version: int = 1
    #: event types that only a human may publish (the mandatory ones cannot be removed)
    review_events: list[EventType]
    #: accusations against people or companies → a human
    allegation_words: KeywordSet
    #: signals and promises ("buy now", «سود تضمینی») → a human, never published automatically
    forbidden_phrases: KeywordSet
    #: advertising: airdrops, presales, referral links, paid press releases → rejected
    promo_phrases: KeywordSet
    promo_tags: list[str]
    promo_url_parts: list[str]
    #: daily technical analysis, "price prediction 2030" → rejected
    technical_phrases: KeywordSet
    technical_tags: list[str]
    #: round-ups, live blogs, podcasts: not one piece of news → rejected
    roundup_phrases: KeywordSet
    #: a price move without a stated percentage is news only with one of these ("record high")
    significant_move_words: KeywordSet

    @field_validator("review_events")
    @classmethod
    def _mandatory(cls, events: list[EventType]) -> list[EventType]:
        missing = MANDATORY_REVIEW - set(events)
        if missing:
            raise ValueError(f"review_events must include {sorted(missing)}")
        return events


# --------------------------------------------------------------------------------------------
# pipeline.yaml
# --------------------------------------------------------------------------------------------


class HttpConfig(StrictModel):
    user_agent: str = "WangerTradeBot/0.1 (RSS reader)"
    robots_user_agent: str = "WangerTradeBot"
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
    #: below this an item is not market news (a source's default market does not count)
    min_market_score: int = Field(default=2, ge=1)
    #: a single-market source keeps its market unless another market scores this much more
    source_default_margin: int = Field(default=6, ge=0)
    max_assets: int = Field(default=5, ge=1, le=10)  # named in a post
    max_hashtags: int = Field(default=3, ge=0, le=3)


class PublishConfig(StrictModel):
    max_posts_per_run: int = Field(default=5, ge=0, le=100)
    max_article_age_hours: float = Field(default=3, gt=0)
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


class AppConfig(StrictModel):
    sources: SourcesFile
    markets: MarketsFile
    events: EventsFile
    editorial: EditorialFile
    pipeline: PipelineConfig

    @model_validator(mode="after")
    def _references(self) -> AppConfig:
        for source in self.sources.sources:
            if source.market is not None and self.markets.get(source.market) is None:
                raise ValueError(f"source {source.id}: unknown market {source.market!r}")
            if not source.evidence_required and source.market is None:
                raise ValueError(f"source {source.id}: evidence_required=false needs a market")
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
