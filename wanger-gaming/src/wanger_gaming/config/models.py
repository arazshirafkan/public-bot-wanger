"""Typed, validated configuration files (config/*.yaml). Every threshold lives here, not in code."""

from __future__ import annotations

import re
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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


class ApiConfig(StrictModel):
    """A source read through its own documented API."""

    adapter: Literal["gamerpower", "igdb"]
    url: str = Field(pattern=r"^https://")
    #: Where the site itself permits programs to use this API. robots.txt speaks to crawlers of
    #: its pages; only an API with such a written permission is read although robots.txt closes
    #: its path (ADR-028). Feeds never get this.
    permission: str = Field(min_length=20)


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
    api_config: ApiConfig | None = None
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
        elif self.api_config is None or self.rss_url:
            raise ValueError(f"source {self.id}: an api source needs api_config and no rss_url")
        return self

    @property
    def fetch_url(self) -> str | None:
        """What the ingest stage reads. None: the source has its own client (the calendar)."""
        if self.api_config is None:
            return self.rss_url
        return self.api_config.url if self.api_config.adapter == "gamerpower" else None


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
# languages.yaml (one pack per language: Phase 2)
# --------------------------------------------------------------------------------------------

LABELS = frozenset({"platform", "release", "source", "status", "official", "report", "rumor"}) | {
    "calendar",
    "daily",
    "differs",
    "denies",
    "trending",
    "weekly",
}
DATE_SHAPES = frozenset({"ymd", "ym", "md", "m", "y", "yq"})


class LanguageConfig(StrictModel):
    name: str
    native: str
    enabled: bool = False
    #: the environment variable with this language's own channel
    chat_env: str = Field(pattern=r"^WANGER_GAMING_CHANNEL_[A-Z]{2}$")
    timezone: str = "UTC"
    script: Literal["latin", "cyrillic", "arabic", "han"]
    word_boundaries: bool = True
    digits: str | None = Field(default=None, min_length=10, max_length=10)
    decimal: list[str] = Field(min_length=1)
    group: list[str] = []
    scales: dict[str, int]
    number_words: dict[str, int] = {}
    percent: list[str]
    percent_before: list[str] = []
    prefixes: list[str] = []
    months: list[str] = Field(min_length=12, max_length=12)
    months_alone: list[str] | None = Field(default=None, min_length=12, max_length=12)
    month_words: list[list[str]] = Field(min_length=12, max_length=12)
    month_case: bool = False
    dates: dict[str, str]
    hedges: list[str] = Field(min_length=1)
    certain: list[str] = Field(min_length=1)
    common_words: list[str] = []
    min_share: float = Field(gt=0, le=1)
    required_any: str = ""
    forbidden_chars: str = ""
    labels: dict[str, str]
    hashtags: dict[str, str] = {}
    platform_names: dict[str, str] = {}
    notes: str = ""

    @field_validator("timezone")
    @classmethod
    def _zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone {value!r}") from exc
        return value

    @model_validator(mode="after")
    def _complete(self) -> LanguageConfig:
        if missing := LABELS - set(self.labels):
            raise ValueError(f"missing labels: {sorted(missing)}")
        if missing := DATE_SHAPES - set(self.dates):
            raise ValueError(f"missing date formats: {sorted(missing)}")
        for tag in self.hashtags.values():
            if not re.match(_HASHTAG, tag):
                raise ValueError(f"not a hashtag: {tag!r}")
        return self


class LanguagesFile(StrictModel):
    version: int = 1
    languages: dict[str, LanguageConfig]

    @model_validator(mode="after")
    def _check(self) -> LanguagesFile:
        if "en" not in self.languages:
            raise ValueError("the English pack is needed: every item has an English base text")
        envs = [p.chat_env for p in self.languages.values()]
        if len(envs) != len(set(envs)):
            raise ValueError("two languages use the same chat_env")
        return self

    @property
    def enabled(self) -> list[str]:
        return [code for code, pack in self.languages.items() if pack.enabled]


# --------------------------------------------------------------------------------------------
# glossary.yaml (official LOCAL names of games; everything else keeps its official name)
# --------------------------------------------------------------------------------------------


class GlossaryEntry(StrictModel):
    name: str = Field(min_length=2, max_length=200)
    kind: Literal["game", "series", "studio", "publisher", "platform"] = "game"
    aliases: list[str] = []
    local: dict[str, str] = Field(min_length=1)
    #: true only when a human checked it; an unverified entry is not used
    verified: bool = False


class GlossaryFile(StrictModel):
    version: int = 1
    names: list[GlossaryEntry] = []


# --------------------------------------------------------------------------------------------
# editorial.yaml (where a prepared item goes; the owner edits it)
# --------------------------------------------------------------------------------------------

#: confidence below this never goes out without a human
NEVER_AUTO_BELOW = 50
Mode = Literal["auto", "semi", "manual"]


class AutoPublishConfig(StrictModel):
    min_confidence: int = Field(default=50, ge=NEVER_AUTO_BELOW, le=100)
    min_importance: int = Field(default=0, ge=0, le=100)


class ReviewConfig(StrictModel):
    max_cards_per_run: int = Field(default=5, ge=0, le=50)
    send_to: Literal["owner", "all_admins"] = "all_admins"
    preview_chars: int = Field(default=2200, ge=300, le=3000)


class RuleWhen(StrictModel):
    """Every condition given must hold; within one, any value is enough."""

    events: list[EventType] = []
    sources: list[str] = []
    series: list[str] = []  # ids of gaming.yaml
    publishers: list[str] = []
    words: list[str] = []  # whole words or phrases of the title


class EditorialRule(StrictModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{1,40}$")
    when: RuleWhen
    #: skip = left out | hold = waits in /pending | review = a card. No action publishes anything.
    action: Literal["skip", "hold", "review"] | None = None
    importance: int = Field(default=0, ge=-50, le=50)
    note: str = ""

    @model_validator(mode="after")
    def _useful(self) -> EditorialRule:
        if not any(self.when.model_dump().values()):
            raise ValueError(f"rule {self.id}: at least one condition is needed")
        if self.action is None and self.importance == 0:
            raise ValueError(f"rule {self.id}: it does nothing")
        return self


class EditorialFile(StrictModel):
    version: int = 1
    #: auto = published when every check passes | semi = a human approves | manual = held
    default_mode: Mode = "auto"
    modes: dict[EventType, Mode] = {}
    auto_publish: AutoPublishConfig = AutoPublishConfig()
    #: always reviewed: these besides ``ALWAYS_SENSITIVE`` (which cannot be switched off)
    extra_sensitive: list[EventType] = []
    review: ReviewConfig = ReviewConfig()
    #: how much an event type matters (0-100), for the order of the queues
    event_weights: dict[EventType, int] = {}
    default_event_weight: int = Field(default=50, ge=0, le=100)
    rules: list[EditorialRule] = []
    #: at most this many items of a kind in 24 hours, unless one is important
    daily_limits: dict[EventType, int] = {}

    def mode_for(self, event: EventType) -> Mode:
        return self.modes.get(event, self.default_mode)

    def weight(self, event: EventType) -> int:
        return self.event_weights.get(event, self.default_event_weight)


# --------------------------------------------------------------------------------------------
# pipeline.yaml
# --------------------------------------------------------------------------------------------


class AIConfig(StrictModel):
    """Gemini free tier. The real quota is per Google project (AI Studio → Rate limits)."""

    enabled: bool = True
    provider: Literal["gemini"] = "gemini"
    model: str = "gemini-3.5-flash-lite"
    verify_model: str | None = None  # None → same as model
    fallback_models: list[str] = ["gemini-3.6-flash"]  # tried when the model is overloaded
    api_base: str = "https://generativelanguage.googleapis.com/v1beta"
    schema_mode: Literal["json_schema", "prompt_only"] = "json_schema"
    thinking_level: str | None = "minimal"
    temperature: float = Field(default=0.2, ge=0, le=2)
    max_output_tokens: int = Field(default=16384, ge=256)
    timeout_seconds: float = Field(default=120, gt=0)
    articles_per_call: int = Field(default=4, ge=1, le=10)
    #: one translation request holds (items x languages) up to this many texts
    texts_per_call: int = Field(default=12, ge=1, le=40)
    requests_per_minute: float = Field(default=10, gt=0)
    max_input_chars_per_article: int = Field(default=4000, ge=500)
    max_calls_per_run: int = Field(default=12, ge=0)
    max_calls_per_day: int = Field(default=200, ge=0)
    pace_daily_quota: bool = True
    run_interval_minutes: float = Field(default=15, gt=0)
    dry_run_max_calls: int = Field(default=4, ge=0)
    quota_reset_timezone: str = "America/Los_Angeles"
    max_attempts: int = Field(default=3, ge=1)
    verify: bool = True  # an AI check of every claim of the English base text
    verify_translations: bool = True  # an AI check of every translation (one request for all)
    rewrite_on_failure: bool = True
    price_input_per_million: float = Field(default=0.10, ge=0)  # planning only (free tier = 0)
    price_output_per_million: float = Field(default=0.40, ge=0)

    @property
    def verifier(self) -> str:
        return self.verify_model or self.model


class GuardConfig(StrictModel):
    quote_min_similarity: float = Field(default=0.85, gt=0, le=1)
    evidence_min_similarity: float = Field(default=0.85, gt=0, le=1)
    max_title_chars: int = Field(default=140, ge=20)
    max_summary_chars: int = Field(default=800, ge=200)
    #: a translation may be longer than its base text
    translation_growth: float = Field(default=1.6, ge=1, le=3)
    #: from this value on, a number of the base text must also be in the translation
    keep_numbers_from: int = Field(default=13, ge=0)
    #: Latin abbreviations any language may use although the base text spells them out
    allowed_latin: list[str] = []


class ScoringConfig(StrictModel):
    """Explainable importance and confidence (0-100). Weights are relative."""

    importance_weights: dict[str, float] = {
        "source_priority": 1.0,
        "event_weight": 1.5,
        "significance": 1.5,
        "audience": 1.0,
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
    primary_source_score: int = Field(default=100, ge=0, le=100)
    secondary_source_score: int = Field(default=60, ge=0, le=100)
    guard_scores: dict[str, int] = {"passed": 100, "after_rewrite": 80, "human": 90, "failed": 0}
    #: one source that is not the company itself is never "confirmed"
    single_source_cap: int = Field(default=69, ge=0, le=100)
    two_source_cap: int = Field(default=89, ge=0, le=100)
    bonus_per_source: int = Field(default=8, ge=0, le=50)  # per further independent source
    max_source_bonus: int = Field(default=24, ge=0, le=100)
    confirmed_floor: int = Field(default=90, ge=0, le=100)  # an official source says it too
    contradicted_cap: int = Field(default=49, ge=0, le=NEVER_AUTO_BELOW - 1)
    rumor_cap: int = Field(default=49, ge=0, le=NEVER_AUTO_BELOW - 1)
    guard_failed_cap: int = Field(default=49, ge=0, le=NEVER_AUTO_BELOW - 1)


class GiveawayConfig(StrictModel):
    """Which free games of the giveaways API are news (adapters/feeds/gamerpower.py)."""

    min_hours_left: float = Field(default=8, ge=1)
    #: the API's name of a store → how the text calls it. Any other shop is left out.
    stores: dict[str, str] = {}
    devices: dict[str, str] = {}


class CalendarConfig(StrictModel):
    """Upcoming releases (IGDB) and the weekly post (services/calendar.py)."""

    enabled: bool = True
    refresh_hours: float = Field(default=20, ge=1)
    horizon_days: int = Field(default=180, ge=7, le=730)
    min_hypes: int = Field(default=5, ge=0)  # people who follow the game on IGDB
    max_games: int = Field(default=200, ge=1, le=500)
    platforms: dict[str, str] = {}  # IGDB's name → ours. Any other platform is left out.
    weekly_post: bool = True
    weekly_weekday: int = Field(default=0, ge=0, le=6)  # 0 = Monday
    weekly_hour_utc: int = Field(default=8, ge=0, le=23)
    weekly_days: int = Field(default=7, ge=1, le=14)
    weekly_max_games: int = Field(default=12, ge=1, le=30)
    weekly_min_games: int = Field(default=3, ge=1)
    weekly_priority: int = Field(default=60, ge=0, le=100)


class StoriesConfig(StrictModel):
    """When reports of several outlets are one story (domain/stories.py)."""

    enabled: bool = True
    window_hours: float = Field(default=48, gt=0, le=240)
    #: share of the shorter text's words that the other text has too
    min_text_overlap: float = Field(default=0.5, gt=0, le=1)
    #: both report the same kind of one-time event (date, cancellation, shutdown, layoffs)
    min_text_overlap_same_event: float = Field(default=0.3, gt=0, le=1)
    min_title_jaccard: float = Field(default=0.45, gt=0, le=1)
    #: a plain repeat is merged without an AI request (sources in English only)
    merge_before_ai: bool = True
    min_text_overlap_before_ai: float = Field(default=0.6, gt=0, le=1)
    copied_text_jaccard: float = Field(default=0.8, gt=0, le=1)
    #: "800" and "about 830" are not a contradiction
    figure_tolerance: float = Field(default=0.15, ge=0, lt=1)
    max_open: int = Field(default=1000, ge=10)
    #: how many sources one post names (the first is the one it was written from)
    max_sources_shown: int = Field(default=3, ge=1, le=5)
    #: outlets that others often repeat, besides the names in sources.yaml
    cited_outlets: list[str] = []
    #: short forms of game names, in lower case
    game_aliases: dict[str, str] = {}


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
    #: posts between these hours of the channel's own time zone make no sound; breaking news does
    quiet_from: int | None = Field(default=23, ge=0, le=23)
    quiet_to: int = Field(default=8, ge=0, le=23)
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
    dashboard: bool = True  # served only when WANGER_GAMING_DASHBOARD_TOKEN is set
    #: inside the container; deploy/ publishes the port on 127.0.0.1 only
    dashboard_host: str = "0.0.0.0"  # noqa: S104
    dashboard_port: int = Field(default=8080, ge=1024, le=65535)


class BreakingConfig(StrictModel):
    """🚨: rare on purpose (domain/breaking.py)."""

    enabled: bool = True
    min_importance: int = Field(default=82, ge=50, le=100)
    event_thresholds: dict[EventType, int] = {}
    max_age_hours: float = Field(default=3, gt=0)
    max_per_hour: int = Field(default=2, ge=0)
    max_per_day: int = Field(default=6, ge=0)


class TrendsConfig(StrictModel):
    enabled: bool = True
    baseline_days: int = Field(default=14, ge=2, le=60)
    #: no trend before this many windows of history exist
    min_history_windows: float = Field(default=2, ge=1)
    min_stories: int = Field(default=4, ge=2)
    min_ratio: float = Field(default=3, gt=1)
    usual_floor: float = Field(default=0.5, gt=0)
    max_shown: int = Field(default=5, ge=1, le=20)


class DigestConfig(StrictModel):
    """Hours of each language's own time zone (services/digest.py)."""

    daily: bool = True
    daily_hour: int = Field(default=21, ge=0, le=23)
    daily_items: int = Field(default=7, ge=1, le=20)
    daily_min_items: int = Field(default=4, ge=1)
    weekly: bool = True
    weekly_weekday: int = Field(default=7, ge=1, le=7)  # 7 = Sunday
    weekly_hour: int = Field(default=19, ge=0, le=23)
    weekly_items: int = Field(default=10, ge=1, le=20)
    weekly_min_items: int = Field(default=6, ge=1)
    min_importance: int = Field(default=0, ge=0, le=100)


class PipelineConfig(StrictModel):
    timezone: str = "Asia/Tehran"
    http: HttpConfig = HttpConfig()
    circuit_breaker: CircuitBreakerConfig = CircuitBreakerConfig()
    ingest: IngestConfig = IngestConfig()
    dedup: DedupConfig = DedupConfig()
    classification: ClassificationConfig = ClassificationConfig()
    ai: AIConfig = AIConfig()
    guard: GuardConfig = GuardConfig()
    scoring: ScoringConfig = ScoringConfig()
    stories: StoriesConfig = StoriesConfig()
    giveaways: GiveawayConfig = GiveawayConfig()
    calendar: CalendarConfig = CalendarConfig()
    breaking: BreakingConfig = BreakingConfig()
    trends: TrendsConfig = TrendsConfig()
    digest: DigestConfig = DigestConfig()
    publish: PublishConfig = PublishConfig()
    locks: LockConfig = LockConfig()
    telegram: TelegramConfig = TelegramConfig()
    worker: WorkerConfig = WorkerConfig()
    retention: RetentionConfig = RetentionConfig()


class AppConfig(StrictModel):
    sources: SourcesFile
    gaming: GamingFile
    languages: LanguagesFile
    glossary: GlossaryFile
    editorial: EditorialFile
    pipeline: PipelineConfig

    @model_validator(mode="after")
    def _references(self) -> AppConfig:
        for source in self.active_sources:
            if source.language not in self.gaming.languages:
                raise ValueError(
                    f"source {source.id}: language {source.language!r} has no keywords in "
                    "gaming.yaml, so sensitive news could not be recognised"
                )
            if source.language not in self.languages.languages:
                raise ValueError(
                    f"source {source.id}: language {source.language!r} has no pack in "
                    "languages.yaml, so its numbers and dates could not be checked"
                )
        for entry in self.glossary.names:
            if unknown := set(entry.local) - set(self.languages.languages):
                raise ValueError(f"glossary {entry.name}: unknown languages {sorted(unknown)}")
        known = {
            "sources": {s.id for s in self.sources.sources},
            "series": {f.id for f in self.gaming.franchises},
            "publishers": {p.id for p in self.gaming.publishers},
        }
        for rule in self.editorial.rules:
            for name, ids in known.items():
                if unknown := set(getattr(rule.when, name)) - ids:
                    raise ValueError(f"rule {rule.id}: unknown {name} {sorted(unknown)}")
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
