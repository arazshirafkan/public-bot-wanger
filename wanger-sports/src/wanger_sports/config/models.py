"""Typed, validated configuration files (config/*.yaml). Every threshold lives here, not in code."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from wanger_sports.domain.enums import EventType, SourceType, Transport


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
    #: Phase 3: sources with the same owner (one group, one newsroom) count as ONE independent
    #: source; None = the source is its own group
    owner_group: str | None = None
    notes: str | None = None

    @property
    def group(self) -> str:
        return self.owner_group or self.id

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
    weight: int = Field(default=50, ge=0, le=100)  # importance input (Phase 2)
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
    """Hallucination guard, layer 1 (deterministic, spec A6)."""

    quote_min_similarity: float = Field(default=0.85, gt=0, le=1)
    evidence_min_similarity: float = Field(default=0.85, gt=0, le=1)
    max_title_chars: int = Field(default=140, ge=20)
    max_summary_chars: int = Field(default=900, ge=200)
    max_key_points: int = Field(default=3, ge=0)


class ScoringConfig(StrictModel):
    """Explainable importance and confidence (0–100). Weights are relative."""

    importance_weights: dict[str, float] = {
        "source_priority": 1.0,
        "sport_weight": 1.0,
        "competition_weight": 1.0,
        "significance": 1.5,
        "stage": 1.0,
        "international_scope": 1.0,
        "rarity": 0.5,
        "recency": 0.5,
    }
    recency_full_hours: float = Field(default=1, ge=0)
    recency_zero_hours: float = Field(default=6, gt=0)
    confidence_weights: dict[str, float] = {
        "reliability": 0.55,
        "primary_source": 0.15,
        "guard": 0.3,
    }
    primary_source_types: list[SourceType] = [
        SourceType.OFFICIAL_LEAGUE,
        SourceType.OFFICIAL_CLUB,
        SourceType.OFFICIAL_FEDERATION,
        SourceType.OFFICIAL_PLAYER_ACCOUNT,
    ]
    primary_source_score: int = Field(default=100, ge=0, le=100)
    secondary_source_score: int = Field(default=60, ge=0, le=100)
    guard_scores: dict[str, int] = {"passed": 100, "after_rewrite": 80, "human": 90, "failed": 0}
    #: one source is never "confirmed"; two independent sources at most "likely" (Phase 3)
    single_source_cap: int = Field(default=69, ge=0, le=100)
    two_sources_cap: int = Field(default=89, ge=0, le=100)
    #: each independent source after the first adds this much (spec C6: agreement of sources)
    extra_source_bonus: int = Field(default=8, ge=0, le=50)
    max_source_bonus: int = Field(default=24, ge=0, le=100)
    #: an official source confirming it (club/league/federation/player): at least this (C11)
    official_confirmation_floor: int = Field(default=95, ge=0, le=100)
    contradiction_cap: int = Field(default=59, ge=0, le=100)
    guard_failed_cap: int = Field(default=49, ge=0, le=100)
    label_thresholds: dict[str, int] = {"confirmed": 90, "likely": 70, "preliminary": 50}


class StoriesConfig(StrictModel):
    """Phase 3: deterministic story clustering (domain/stories.py)."""

    enabled: bool = True
    window_hours: float = Field(default=36, gt=0)
    min_shared_names: int = Field(default=2, ge=1)
    min_title_jaccard: float = Field(default=0.5, gt=0, le=1)
    min_title_jaccard_with_one_name: float = Field(default=0.3, gt=0, le=1)
    #: nearly the same text from two sites = one agency copy = one origin
    syndication_min_jaccard: float = Field(default=0.8, gt=0, le=1)
    #: a report that joins a story with a summary and brings nothing new skips the AI
    attach_before_ai: bool = True
    #: before the AI (event family unknown) the titles must also be this similar
    min_title_jaccard_before_ai: float = Field(default=0.3, ge=0, le=1)
    max_open_stories: int = Field(default=500, ge=10)


class SportsDataConfig(StrictModel):
    """Phase 4 (spec C7): football-data.org free plan. Separate from the news pipeline: without a
    key (or on any error) the news pipeline runs exactly as before and no result is guessed."""

    enabled: bool = True
    base_url: str = "https://api.football-data.org/v4"
    timeout_seconds: float = Field(default=15, gt=0)
    #: free plan: 10 requests/minute; we stay well below
    requests_per_minute: int = Field(default=8, ge=1, le=10)
    max_requests_per_run: int = Field(default=4, ge=1, le=20)
    matches_interval_minutes: int = Field(default=30, ge=5)
    standings_interval_hours: float = Field(default=12, gt=0)
    days_back: int = Field(default=1, ge=0, le=3)
    days_ahead: int = Field(default=1, ge=0, le=3)
    #: provider competition code → our competition id (config/sports.yaml)
    competitions: dict[str, str] = {
        "PL": "premier_league",
        "ELC": "efl_championship",
        "PD": "la_liga",
        "SA": "serie_a",
        "BL1": "bundesliga",
        "FL1": "ligue_1",
        "CL": "champions_league",
        "WC": "world_cup",
    }
    #: result posts only for these (the others are stored and cross-checked)
    result_post_competitions: list[str] = ["PL", "PD", "SA", "BL1", "FL1", "CL", "WC"]
    result_posts: bool = True
    #: a match finished longer ago than this gets no result post (never old news)
    result_post_max_age_hours: float = Field(default=6, gt=0)
    standings_competitions: list[str] = ["PL", "PD", "SA", "BL1", "FL1"]
    #: the daily fixtures post, at this hour (Asia/Tehran); None = off
    fixtures_post_hour: int | None = Field(default=10, ge=0, le=23)
    fixtures_competitions: list[str] = ["PL", "PD", "SA", "BL1", "FL1", "CL", "WC"]
    #: a news score that differs from the data goes to a human
    cross_check: bool = True


class BreakingConfig(StrictModel):
    """Phase 5 (spec C6): the 🚨 flag. A flag only: it never skips a safety check."""

    enabled: bool = True
    #: the general threshold; editorial.yaml → breaking_importance_at_least is used when None
    importance_at_least: int | None = Field(default=None, ge=0, le=100)
    max_age_hours: float = Field(default=1, gt=0)
    #: the C6 kinds, with their own (lower) importance thresholds
    event_thresholds: dict[str, int] = {
        "transfer": 75,  # an official transfer
        "death_obituary": 50,
        "coaching_change": 70,
        "injury": 80,
        "match_result": 85,
        "record": 75,
        "official_statement": 80,  # e.g. a federation decision
        "legal_disciplinary": 80,
    }
    max_per_hour: int = Field(default=3, ge=0)


class TrendingConfig(StrictModel):
    """Phase 5 (spec C6): entity counts per window vs their usual rate (domain/trending.py)."""

    enabled: bool = True
    windows_minutes: list[int] = [30, 120]
    baseline_hours: float = Field(default=72, gt=0)
    min_count: int = Field(default=3, ge=2)
    min_ratio: float = Field(default=3.0, gt=1)
    #: alert the admins about a new trend at most once per entity in this many hours
    alert_every_hours: float = Field(default=12, gt=0)
    alerts: bool = True
    max_alerts_per_run: int = Field(default=3, ge=0)


class DigestConfig(StrictModel):
    """Phase 6 (spec C10): "Wanger Sports Daily" and the weekly report, from stored posts only
    (no AI call, nothing new is claimed: titles and links of what was already published)."""

    enabled: bool = True
    daily_hour: int | None = Field(default=22, ge=0, le=23)  # Tehran; None = no daily
    weekly_weekday: int | None = Field(default=5, ge=1, le=7)  # ISO (5 = Friday); None = none
    weekly_hour: int = Field(default=21, ge=0, le=23)
    min_importance: int = Field(default=50, ge=0, le=100)
    per_sport: int = Field(default=4, ge=1, le=10)
    max_sports: int = Field(default=6, ge=1, le=20)
    weekly_items: int = Field(default=10, ge=1, le=30)
    min_items: int = Field(default=3, ge=1)  # fewer → no digest that day


class WorkerConfig(StrictModel):
    """Phase 7: the always-on server (``serve``, deploy/)."""

    interval_seconds: float = Field(default=60, ge=15)  # a full run (commands answered within it)
    heartbeat_seconds: float = Field(default=60, ge=10)
    #: scheduled Actions runs stand by while the heartbeat is younger than this
    fallback_after_minutes: float = Field(default=5, gt=0)
    dashboard: bool = True  # served only when WANGER_SPORTS_DASHBOARD_TOKEN is set
    #: inside the container; compose publishes it on the host's 127.0.0.1 only (deploy/)
    dashboard_host: str = "0.0.0.0"  # noqa: S104
    dashboard_port: int = Field(default=8080, ge=1024, le=65535)


class EditionsConfig(StrictModel):
    """Phase 7: other channels (config/channels.yaml) and other languages."""

    enabled: bool = True
    max_posts_per_run: int = Field(default=6, ge=0, le=50)  # all extra channels together
    lookback_hours: float = Field(default=3, gt=0)  # posts of the main edition to consider
    localize_calls_per_run: int = Field(default=1, ge=0, le=10)
    localize_items_per_call: int = Field(default=4, ge=1, le=10)
    max_title_chars: int = Field(default=140, ge=20)
    max_summary_chars: int = Field(default=700, ge=100)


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
    ai: AIConfig = AIConfig()
    guard: GuardConfig = GuardConfig()
    scoring: ScoringConfig = ScoringConfig()
    stories: StoriesConfig = StoriesConfig()
    sports_data: SportsDataConfig = SportsDataConfig()
    breaking: BreakingConfig = BreakingConfig()
    trending: TrendingConfig = TrendingConfig()
    digest: DigestConfig = DigestConfig()
    worker: WorkerConfig = WorkerConfig()
    editions: EditionsConfig = EditionsConfig()


# --------------------------------------------------------------------------------------------
# editorial.yaml (Phase 2: where a prepared item goes — spec C9; owner-edited)
# --------------------------------------------------------------------------------------------

#: spec C9: never published automatically before human review exists for them
C9_SENSITIVE_EVENTS: tuple[EventType, ...] = (
    EventType.TRANSFER_RUMOR,
    EventType.DEATH_OBITUARY,
    EventType.SUSPENSION,
    EventType.INJURY,
    EventType.LEGAL_DISCIPLINARY,
)
#: confidence below this is "unconfirmed" and never goes out without a human
NEVER_AUTO_BELOW = 50


class AutoPublishConfig(StrictModel):
    min_confidence: int = Field(default=50, ge=NEVER_AUTO_BELOW, le=100)
    min_importance: int = Field(default=0, ge=0, le=100)


class ReviewConfig(StrictModel):
    max_cards_per_run: int = Field(default=5, ge=0, le=50)
    send_to: Literal["owner", "all_admins"] = "all_admins"
    preview_chars: int = Field(default=2500, ge=300, le=3500)


class SensitiveConfig(StrictModel):
    """Always to a human, whatever the publish mode (spec C9)."""

    event_types: list[EventType] = list(C9_SENSITIVE_EVENTS)
    #: "very important news" (C9) also waits for a human
    importance_at_least: int = Field(default=90, ge=0, le=101)
    #: words in the SOURCE text (any language) that make an item sensitive
    keywords: list[str] = []

    @model_validator(mode="after")
    def _c9_minimum(self) -> SensitiveConfig:
        missing = [e.value for e in C9_SENSITIVE_EVENTS if e not in self.event_types]
        if missing:
            raise ValueError(f"spec C9: these event types must stay sensitive: {missing}")
        return self


class EditorialFile(StrictModel):
    version: int = 1
    #: auto (published when every check passes) | semi (a human approves every item) |
    #: manual (held until an admin publishes it); per event type, else ``default_mode``
    default_mode: Literal["auto", "semi", "manual"] = "semi"
    modes: dict[EventType, Literal["auto", "semi", "manual"]] = {}
    auto_publish: AutoPublishConfig = AutoPublishConfig()
    sensitive: SensitiveConfig = SensitiveConfig()
    review: ReviewConfig = ReviewConfig()
    #: Breaking is a flag (spec C4): this important AND published within
    #: ``scoring.recency_full_hours`` → 🚨 template
    breaking_importance_at_least: int = Field(default=85, ge=0, le=101)
    #: hashtag per event type (added after the sport/competition ones, within the limit)
    event_hashtags: dict[EventType, str] = {}

    def mode_for(self, event_type: str) -> str:
        try:
            return self.modes.get(EventType(event_type), self.default_mode)
        except ValueError:
            return self.default_mode


# --------------------------------------------------------------------------------------------
# glossary.yaml (spec C3: Persian names; owner-edited)
# --------------------------------------------------------------------------------------------


class GlossaryEntry(StrictModel):
    original: str = Field(min_length=2)
    fa: str = Field(min_length=1)
    kind: Literal["player", "team", "coach", "competition", "venue", "organization", "person"]
    sport: str | None = None
    aliases: list[str] = []
    #: True only when a human checked the Persian spelling (never set by the AI)
    verified: bool = False


class GlossaryFile(StrictModel):
    version: int = 1
    names: list[GlossaryEntry] = []


# --------------------------------------------------------------------------------------------
# rules.yaml (Phase 6: editorial rules engine, spec C11; owner-edited, optional)
# --------------------------------------------------------------------------------------------


class RuleConfig(StrictModel):
    name: str = Field(min_length=1, max_length=80)
    when: str = Field(min_length=1, max_length=500)
    then: dict[str, Any]
    enabled: bool = True


class RulesFile(StrictModel):
    version: int = 1
    rules: list[RuleConfig] = []

    @model_validator(mode="after")
    def _compiles(self) -> RulesFile:
        from wanger_sports.domain.rules import RuleError, compile_rule

        names = [r.name for r in self.rules]
        if len(names) != len(set(names)):
            raise ValueError("rules.yaml: rule names must be unique")
        for rule in self.rules:
            try:
                compile_rule(rule.name, rule.when, rule.then)
            except RuleError as exc:
                raise ValueError(str(exc)) from exc
        return self

    def compiled(self) -> list[Any]:
        from wanger_sports.domain.rules import compile_rule

        return [compile_rule(r.name, r.when, r.then) for r in self.rules if r.enabled]


# --------------------------------------------------------------------------------------------
# channels.yaml (Phase 7: more channels, by sport / league / event / importance / language)
# --------------------------------------------------------------------------------------------

EDITION_LANGUAGES = ("fa", "en", "ar", "tr")


class ChannelRoute(StrictModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{1,31}$")
    name: str = Field(min_length=1, max_length=80)
    enabled: bool = True
    #: the env variable that holds the chat (@name or -100…): never a chat id in git
    chat_env: str = Field(pattern=r"^WANGER_SPORTS_[A-Z0-9_]+$")
    language: Literal["fa", "en", "ar", "tr"] = "fa"
    sports: list[str] = []  # empty = every sport
    competitions: list[str] = []  # empty = every competition
    event_types: list[EventType] = []  # empty = every event type
    min_importance: int = Field(default=0, ge=0, le=100)
    min_confidence: int = Field(default=50, ge=50, le=100)  # never below the main channel's floor
    breaking_only: bool = False


class ChannelsFile(StrictModel):
    version: int = 1
    channels: list[ChannelRoute] = []

    @model_validator(mode="after")
    def _unique(self) -> ChannelsFile:
        ids = [c.id for c in self.channels]
        if len(ids) != len(set(ids)):
            raise ValueError("channels.yaml: two channels share an id")
        envs = [c.chat_env for c in self.channels]
        if len(envs) != len(set(envs)):
            raise ValueError("channels.yaml: two channels read the same chat_env")
        return self


class AppConfig(StrictModel):
    sources: SourcesFile
    sports: SportsFile
    pipeline: PipelineConfig
    editorial: EditorialFile = EditorialFile()
    glossary: GlossaryFile = GlossaryFile()
    rules: RulesFile = RulesFile()
    channels: ChannelsFile = ChannelsFile()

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
        for ch in self.channels.channels:
            for sport in ch.sports:
                if self.sports.get(sport) is None:
                    raise ValueError(f"channel {ch.id}: unknown sport {sport!r}")
            for comp in ch.competitions:
                if self.sports.competition(comp) is None:
                    raise ValueError(f"channel {ch.id}: unknown competition {comp!r}")
        return self

    @property
    def active_sources(self) -> list[SourceConfig]:
        return [s for s in self.sources.sources if s.active]

    def source(self, source_id: str) -> SourceConfig | None:
        return next((s for s in self.sources.sources if s.id == source_id), None)

    def with_ai(self, **changes: Any) -> AppConfig:
        ai = self.pipeline.ai.model_copy(update=changes)
        pipeline = self.pipeline.model_copy(update={"ai": ai})
        return self.model_copy(update={"pipeline": pipeline})

    def with_editorial(self, **changes: Any) -> AppConfig:
        return self.model_copy(update={"editorial": self.editorial.model_copy(update=changes)})

    def with_publish(self, **changes: Any) -> AppConfig:
        """A copy with publish settings replaced (env overrides: MAX_POSTS_PER_RUN …)."""
        publish = self.pipeline.publish.model_copy(update=changes)
        pipeline = self.pipeline.model_copy(update={"publish": publish})
        return self.model_copy(update={"pipeline": pipeline})
