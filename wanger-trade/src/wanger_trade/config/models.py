"""Typed, validated configuration files (config/*.yaml). Every threshold lives here, not in code."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from wanger_trade.domain import rules as rule_engine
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
    weight: int = Field(default=50, ge=0, le=100)  # base importance (scoring input)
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


#: confidence below this never goes out without a human
NEVER_AUTO_BELOW = 50


class AutoPublishConfig(StrictModel):
    min_confidence: int = Field(default=50, ge=NEVER_AUTO_BELOW, le=100)
    min_importance: int = Field(default=0, ge=0, le=100)


class ReviewConfig(StrictModel):
    max_cards_per_run: int = Field(default=5, ge=0, le=50)
    send_to: Literal["owner", "all_admins"] = "all_admins"
    preview_chars: int = Field(default=2500, ge=300, le=3500)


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
    #: auto = published when every check passes | semi = the owner approves every item. The
    #: safety reasons (review_events, guard, low confidence …) always come before the mode.
    default_mode: Literal["auto", "semi"] = "semi"
    modes: dict[EventType, Literal["auto", "semi"]] = {}
    auto_publish: AutoPublishConfig = AutoPublishConfig()
    review: ReviewConfig = ReviewConfig()

    def mode_for(self, event: EventType) -> str:
        return self.modes.get(event, self.default_mode)

    @field_validator("review_events")
    @classmethod
    def _mandatory(cls, events: list[EventType]) -> list[EventType]:
        missing = MANDATORY_REVIEW - set(events)
        if missing:
            raise ValueError(f"review_events must include {sorted(missing)}")
        return events


# --------------------------------------------------------------------------------------------
# guard.yaml (words of the financial guard) and glossary.yaml (Persian names and terms)
# --------------------------------------------------------------------------------------------


class Directions(StrictModel):
    up: KeywordSet
    down: KeywordSet
    #: comparisons ("above forecasts"): only their presence in the source is checked
    above: KeywordSet
    below: KeywordSet


class OppositePair(StrictModel):
    a: KeywordSet
    b: KeywordSet


class GuardFile(StrictModel):
    version: int = 1
    directions: Directions
    opposites: list[OppositePair] = []
    causes: KeywordSet
    weak_causes: KeywordSet
    hedges: KeywordSet
    forecast_before: KeywordSet
    forecast_after: KeywordSet
    previous_before: KeywordSet
    previous_after: KeywordSet
    not_previous: KeywordSet


class Subject(StrictModel):
    """One thing a report can be about, under one id in every language (stories.yaml)."""

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")
    en: list[str] = []
    fa: list[str] = []
    codes: list[str] = []  # case-sensitive: "US" is not "us"
    economy: str | None = None  # an institution stands for its economy
    owner_groups: list[str] = []  # its own feeds (sources.yaml)


class Decisions(StrictModel):
    cut: KeywordSet
    raise_: KeywordSet = Field(alias="raise")
    hold: KeywordSet


class StoriesFile(StrictModel):
    version: int = 1
    economies: list[Subject]
    institutions: list[Subject]
    indicators: list[Subject]
    decisions: Decisions
    denial: KeywordSet
    quoted_outlets: list[Subject] = []

    @model_validator(mode="after")
    def _known(self) -> StoriesFile:
        economies = {e.id for e in self.economies}
        for subject in self.institutions:
            if subject.economy is not None and subject.economy not in economies:
                raise ValueError(f"institution {subject.id}: unknown economy {subject.economy!r}")
        for group in (self.economies, self.institutions, self.indicators, self.quoted_outlets):
            ids = [s.id for s in group]
            if len(ids) != len(set(ids)):
                raise ValueError(f"stories.yaml: repeated ids in {sorted(ids)}")
        return self


class GlossaryEntry(StrictModel):
    original: str = Field(min_length=2)
    fa: str = Field(min_length=1)
    kind: Literal["person", "organization", "company", "asset", "indicator", "place", "term"]
    aliases: list[str] = []
    #: True only when a human checked the Persian spelling (never set by the AI)
    verified: bool = False


class GlossaryFile(StrictModel):
    version: int = 1
    names: list[GlossaryEntry] = []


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
    #: the read-only dashboard: served only when WANGER_TRADE_DASHBOARD_TOKEN is set
    dashboard: bool = True
    #: inside the container; compose publishes it on 127.0.0.1 of the server only
    dashboard_host: str = "0.0.0.0"  # noqa: S104
    dashboard_port: int = Field(default=8080, ge=1024, le=65535)


class AIConfig(StrictModel):
    """The AI stage (Phase 2, Gemini free tier). Quota numbers are conservative: free-tier limits
    are per Google project (AI Studio → rate limits) and can be raised here."""

    enabled: bool = True
    provider: Literal["gemini"] = "gemini"
    model: str = "gemini-3.5-flash-lite"
    verify_model: str | None = None  # None → same as model
    fallback_models: list[str] = ["gemini-3.6-flash"]  # tried when the model is overloaded
    api_base: str = "https://generativelanguage.googleapis.com/v1beta"
    schema_mode: Literal["json_schema", "prompt_only"] = "json_schema"
    thinking_level: str | None = "minimal"
    temperature: float = Field(default=0.2, ge=0, le=2)
    max_output_tokens: int = Field(default=8192, ge=256)
    timeout_seconds: float = Field(default=90, gt=0)
    articles_per_call: int = Field(default=4, ge=1, le=10)
    requests_per_minute: float = Field(default=10, gt=0)  # spacing between calls of one run
    max_input_chars_per_article: int = Field(default=4000, ge=500)
    max_calls_per_run: int = Field(default=12, ge=0)
    max_calls_per_day: int = Field(default=200, ge=0)  # assumed daily quota of the project
    pace_daily_quota: bool = True  # spread the daily quota over the runs left today
    run_interval_minutes: float = Field(default=15, gt=0)
    dry_run_max_calls: int = Field(default=2, ge=0)
    quota_reset_timezone: str = "America/Los_Angeles"  # Gemini's daily reset
    max_attempts: int = Field(default=3, ge=1)
    verify: bool = True  # guard layer 2: an AI check of each claim
    rewrite_on_failure: bool = True
    output_language: Literal["fa"] = "fa"
    price_input_per_million: float = Field(default=0.10, ge=0)  # planning only (free tier = 0)
    price_output_per_million: float = Field(default=0.40, ge=0)

    @property
    def verifier(self) -> str:
        return self.verify_model or self.model


class GuardConfig(StrictModel):
    """Hallucination guard, layer 1 (deterministic)."""

    quote_min_similarity: float = Field(default=0.85, gt=0, le=1)
    evidence_min_similarity: float = Field(default=0.85, gt=0, le=1)
    max_title_chars: int = Field(default=140, ge=20)
    max_summary_chars: int = Field(default=900, ge=200)


class ScoringConfig(StrictModel):
    """Explainable importance and confidence (0–100). Weights are relative."""

    importance_weights: dict[str, float] = {
        "source_priority": 1.0,
        "market_weight": 1.0,
        "significance": 1.5,
        "market_impact": 1.5,
        "international_scope": 1.0,
        "surprise": 0.5,
        "recency": 0.5,
    }
    recency_full_hours: float = Field(default=1, ge=0)
    recency_zero_hours: float = Field(default=6, gt=0)
    confidence_weights: dict[str, float] = {
        "reliability": 0.55,
        "primary_source": 0.15,
        "guard": 0.3,
    }
    primary_source_score: int = Field(default=100, ge=0, le=100)
    secondary_source_score: int = Field(default=60, ge=0, le=100)
    guard_scores: dict[str, int] = {"passed": 100, "after_rewrite": 80, "human": 90, "failed": 0}
    #: one outlet is never "confirmed", two are at most "likely"; an official institution
    #: speaking for itself is not capped
    single_source_cap: int = Field(default=69, ge=0, le=100)
    two_sources_cap: int = Field(default=89, ge=0, le=100)
    extra_source_bonus: int = Field(default=8, ge=0, le=50)  # per independent source after the 1st
    max_source_bonus: int = Field(default=24, ge=0, le=100)
    official_confirmation_floor: int = Field(default=95, ge=0, le=100)
    contradiction_cap: int = Field(default=59, ge=0, le=100)
    guard_failed_cap: int = Field(default=49, ge=0, le=100)
    label_thresholds: dict[str, int] = {"confirmed": 90, "likely": 70, "preliminary": 50}


class StoriesConfig(StrictModel):
    """Story clustering and the comparison of figures between sources (domain/stories.py)."""

    enabled: bool = True
    window_hours: float = Field(default=12, gt=0)
    #: two reports of a price move further apart than this are two moves
    price_move_window_hours: float = Field(default=2, gt=0)
    min_title_jaccard: float = Field(default=0.5, gt=0, le=1)
    min_title_jaccard_with_subject: float = Field(default=0.3, gt=0, le=1)
    #: nearly the same text on two sites = one agency copy = one source
    syndication_min_jaccard: float = Field(default=0.8, gt=0, le=1)
    #: a plain repeat of a prepared story is merged without an AI call
    attach_before_ai: bool = True
    max_open_stories: int = Field(default=300, ge=10)
    #: figures of a moving price are compared only when the reports are this close in time …
    price_compare_minutes: float = Field(default=30, ge=0)
    #: … and differ by more than this: a level in %, a move in percentage points
    price_level_tolerance_percent: dict[str, float] = {}
    price_change_tolerance_points: dict[str, float] = {}
    default_tolerance: float = Field(default=1, ge=0)


class EditionsConfig(StrictModel):
    """Extra channels and languages (channels.yaml, services/editions.py)."""

    enabled: bool = True
    lookback_hours: float = Field(default=3, gt=0, le=24)
    max_posts_per_run: int = Field(default=20, ge=0, le=200)
    texts_per_call: int = Field(default=8, ge=1, le=20)
    max_calls_per_run: int = Field(default=6, ge=0, le=50)
    max_growth: float = Field(default=1.8, ge=1, le=4)


class BreakingConfig(StrictModel):
    """🚨 (domain/breaking.py). A flag only: it never skips a check."""

    enabled: bool = True
    importance_at_least: int = Field(default=85, ge=0, le=100)
    #: lower thresholds for the kinds that move markets at once
    event_thresholds: dict[EventType, int] = {}
    #: never breaking, whatever their score or a rule says
    never: list[EventType] = [EventType.RUMOR, EventType.ANALYST_OPINION]
    max_age_minutes: float = Field(default=30, gt=0, le=180)
    max_per_hour: int = Field(default=3, ge=0)

    @field_validator("never")
    @classmethod
    def _never(cls, events: list[EventType]) -> list[EventType]:
        if missing := {EventType.RUMOR, EventType.ANALYST_OPINION} - set(events):
            raise ValueError(f"breaking.never must include {sorted(missing)}")
        return events


class TrendingConfig(StrictModel):
    """How often an asset or institution is in the news, against its usual rate."""

    enabled: bool = True
    windows_minutes: list[int] = Field(default=[60, 240], min_length=1)
    baseline_hours: float = Field(default=72, gt=0)
    min_count: int = Field(default=3, ge=2)
    min_ratio: float = Field(default=3, gt=1)
    every_minutes: float = Field(default=15, ge=1)
    #: one private message per subject in this many hours
    alert_every_hours: float = Field(default=12, gt=0)
    max_alerts_per_run: int = Field(default=3, ge=0)


class DigestConfig(StrictModel):
    """The daily and weekly digests: headlines of posts already sent (domain/digest.py)."""

    enabled: bool = True
    daily_hour: int | None = Field(default=22, ge=0, le=23)  # Tehran; null = none
    weekly_weekday: int | None = Field(default=6, ge=1, le=7)  # ISO, 6 = Saturday; null = none
    weekly_hour: int = Field(default=11, ge=0, le=23)
    grace_hours: float = Field(default=2, gt=0, le=12)  # later than this: not sent at all
    min_importance: int = Field(default=45, ge=0, le=100)
    min_items: int = Field(default=3, ge=1)
    per_market: int = Field(default=4, ge=1, le=10)
    weekly_items: int = Field(default=10, ge=1, le=25)


class RetentionConfig(StrictModel):
    """What the daily clean-up removes: free databases are small (services/maintenance.py)."""

    logs_days: int = Field(default=14, ge=2)  # run logs, read Telegram updates
    texts_days: int = Field(default=30, ge=7)  # feed bodies and raw AI answers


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
    ai: AIConfig = AIConfig()
    guard: GuardConfig = GuardConfig()
    scoring: ScoringConfig = ScoringConfig()
    stories: StoriesConfig = StoriesConfig()
    editions: EditionsConfig = EditionsConfig()
    breaking: BreakingConfig = BreakingConfig()
    trending: TrendingConfig = TrendingConfig()
    digest: DigestConfig = DigestConfig()
    retention: RetentionConfig = RetentionConfig()


# --------------------------------------------------------------------------------------------
# calendar.yaml, market_data.yaml, channels.yaml, languages.yaml (Phase 4)
# --------------------------------------------------------------------------------------------

_CLOCK = r"^([01]\d|2[0-3]):[0-5]\d$"


def _known_zone(value: str) -> str:
    ZoneInfo(value)  # raises for an unknown zone
    return value


class CalendarSource(StrictModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{1,31}$")
    name: str
    kind: Literal["ics", "bea_json", "fed_json", "ons_json"]
    url: str = Field(pattern=r"^https://")
    page: str = Field(pattern=r"^https://")
    timezone: str
    active: bool = True
    terms: str = Field(min_length=1)

    _zone = field_validator("timezone")(_known_zone)


class CalendarRule(StrictModel):
    source: str
    match: str
    country: str = Field(pattern=r"^[A-Z]{2}$")
    fa: str = Field(min_length=1)
    important: bool = False

    @field_validator("match")
    @classmethod
    def _regex(cls, value: str) -> str:
        re.compile(value)
        return value


class FixedSchedule(StrictModel):
    """Dates copied by hand from an institution's page (no machine-readable schedule)."""

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{1,31}$")
    name: str
    page: str = Field(pattern=r"^https://")
    checked: date
    until: date
    country: str = Field(pattern=r"^[A-Z]{2}$")
    timezone: str
    time: str = Field(pattern=_CLOCK)
    fa: str
    important: bool = False
    dates: list[date] = []
    weekday: int | None = Field(default=None, ge=0, le=6)  # Monday = 0: every week
    moved: dict[date, datetime] = {}  # the usual day → the announced local time

    _zone = field_validator("timezone")(_known_zone)

    @model_validator(mode="after")
    def _some_dates(self) -> Self:
        if bool(self.dates) == (self.weekday is not None):
            raise ValueError(f"{self.id}: needs either dates or a weekday")
        if self.weekday is not None and any(d.weekday() != self.weekday for d in self.moved):
            raise ValueError(f"{self.id}: a moved day is not on the usual weekday")
        return self


class CalendarFile(StrictModel):
    version: Literal[1] = 1
    enabled: bool = True
    post_at: str = Field(default="07:30", pattern=_CLOCK)
    post_until: str = Field(default="11:00", pattern=_CLOCK)
    post_when_empty: bool = False
    refresh_hours: float = Field(default=12, gt=0)
    retry_minutes: float = Field(default=60, gt=0)
    stale_after_days: float = Field(default=7, gt=0)
    keep_days: int = Field(default=60, ge=1, le=400)
    sources: list[CalendarSource] = []
    events: list[CalendarRule] = []
    fixed: list[FixedSchedule] = []

    @model_validator(mode="after")
    def _references(self) -> Self:
        ids = [s.id for s in self.sources] + [f.id for f in self.fixed]
        if len(ids) != len(set(ids)):
            raise ValueError("calendar: duplicate source id")
        if unknown := {r.source for r in self.events} - {s.id for s in self.sources}:
            raise ValueError(f"calendar: unknown source {sorted(unknown)}")
        if self.post_until <= self.post_at:
            raise ValueError("calendar: post_until must be after post_at")
        return self


class CoinGeckoConfig(StrictModel):
    enabled: bool = False
    api_base: str = Field(default="https://api.coingecko.com/api/v3", pattern=r"^https://")
    max_age_minutes: float = Field(default=10, gt=0, le=60)
    max_calls_per_day: int = Field(default=300, ge=0, le=320)  # the free plan: 10,000 a month
    max_assets_per_post: int = Field(default=2, ge=1, le=5)
    attribution: str = Field(default="Price data by CoinGecko", min_length=1)
    link: str = Field(default="https://www.coingecko.com", pattern=r"^https://")
    ids: dict[str, str] = {}


class EcbReferenceConfig(StrictModel):
    enabled: bool = True
    url: str = Field(pattern=r"^https://")
    link: str = Field(pattern=r"^https://")
    max_age_days: int = Field(default=5, ge=1, le=10)


class MarketDataFile(StrictModel):
    version: Literal[1] = 1
    coingecko: CoinGeckoConfig = CoinGeckoConfig()
    ecb_reference: EcbReferenceConfig


class ChannelConfig(StrictModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{1,31}$")
    name: str
    enabled: bool = False
    language: str = Field(pattern=r"^[a-z]{2}$")
    markets: list[str] = []  # empty = all
    min_importance: int = Field(default=0, ge=0, le=100)
    min_confidence: int = Field(default=0, ge=0, le=100)
    chat_env: str = Field(pattern=r"^WANGER_TRADE_CHANNEL_[A-Z_]+$")


class ChannelsFile(StrictModel):
    version: Literal[1] = 1
    channels: list[ChannelConfig] = []

    @model_validator(mode="after")
    def _unique(self) -> Self:
        for key in ("id", "chat_env"):
            values = [getattr(c, key) for c in self.channels]
            if len(values) != len(set(values)):
                raise ValueError(f"channels: duplicate {key}")
        return self


class PostLabels(StrictModel):
    asset: str
    actual: str
    forecast: str
    previous: str
    time: str
    status: str
    source: str
    official: str
    confirmed: str  # with {n}
    confirmed_one: str
    early: str
    update: str
    update_official: str
    breaking: str

    @field_validator("confirmed")
    @classmethod
    def _count(cls, value: str) -> str:
        if "{n}" not in value:
            raise ValueError("labels.confirmed needs {n}")
        return value


class LanguagePack(StrictModel):
    name: str
    script: Literal["latin", "cyrillic", "arabic", "han"]
    words: bool = True  # False: no spaces between words
    common: list[str] = []
    letters: str = ""  # at least one of these must appear
    not_letters: str = ""  # none of these may appear
    up: list[str] = Field(min_length=1)
    down: list[str] = Field(min_length=1)
    hedges: list[str] = Field(min_length=1)
    forbidden: list[str] = Field(min_length=1)
    labels: PostLabels
    disclaimer: str = Field(min_length=1)
    notes: str = ""

    @model_validator(mode="after")
    def _recognizable(self) -> Self:
        if self.script == "latin" and not self.common:
            raise ValueError(f"{self.name}: a Latin language needs its common words")
        return self


class LanguagesFile(StrictModel):
    version: Literal[1] = 1
    doubt_fa: list[str] = Field(min_length=1)
    languages: dict[str, LanguagePack]


class RuleConfig(StrictModel):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,39}$")
    when: str = Field(min_length=1, max_length=500)
    then: dict[str, bool | str]
    enabled: bool = True

    def compiled(self) -> rule_engine.Rule:
        return rule_engine.compile_rule(self.name, self.when, self.then)

    @model_validator(mode="after")
    def _compiles(self) -> Self:
        self.compiled()
        return self


class RulesFile(StrictModel):
    """rules.yaml (Phase 5)."""

    version: Literal[1] = 1
    rules: list[RuleConfig] = []

    @field_validator("rules")
    @classmethod
    def _unique(cls, rules: list[RuleConfig]) -> list[RuleConfig]:
        names = [r.name for r in rules]
        if len(names) != len(set(names)):
            raise ValueError("rules.yaml: two rules with one name")
        return rules

    def compiled(self) -> list[rule_engine.Rule]:
        return [r.compiled() for r in self.rules if r.enabled]


class AppConfig(StrictModel):
    sources: SourcesFile
    markets: MarketsFile
    events: EventsFile
    editorial: EditorialFile
    guard: GuardFile
    glossary: GlossaryFile
    stories: StoriesFile
    pipeline: PipelineConfig
    calendar: CalendarFile
    market_data: MarketDataFile
    channels: ChannelsFile
    languages: LanguagesFile
    rules: RulesFile

    @model_validator(mode="after")
    def _references(self) -> AppConfig:
        for channel in self.channels.channels:
            if channel.language != "fa" and channel.language not in self.languages.languages:
                raise ValueError(f"channel {channel.id}: no language pack {channel.language!r}")
            for market in channel.markets:
                if self.markets.get(market) is None:
                    raise ValueError(f"channel {channel.id}: unknown market {market!r}")
        symbols = {a.symbol for a in self.markets.assets}
        if unknown := set(self.market_data.coingecko.ids) - symbols:
            raise ValueError(f"market_data: unknown assets {sorted(unknown)}")
        known: dict[str, set[Any]] = {
            "event_type": set(EventType),
            "market": {m.id for m in self.markets.markets},
            "assets": symbols,
            "source": {s.id for s in self.sources.sources},
            "source_type": set(SourceType),
        }
        for rule in self.rules.rules:  # a misspelled value would silently never match
            node = rule.compiled().node
            for field, values in known.items():
                if wrong := {v for v in rule_engine.literals(node, field) if v} - values:
                    raise ValueError(f"rule {rule.name}: unknown {field} {sorted(map(str, wrong))}")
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

    def with_ai(self, **changes: Any) -> AppConfig:
        ai = self.pipeline.ai.model_copy(update=changes)
        pipeline = self.pipeline.model_copy(update={"ai": ai})
        return self.model_copy(update={"pipeline": pipeline})

    def with_editorial(self, **changes: Any) -> AppConfig:
        return self.model_copy(update={"editorial": self.editorial.model_copy(update=changes)})
