"""Typed, validated configuration files (config/*.yaml). Every threshold lives here, not in code."""

from __future__ import annotations

from string import Formatter
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AfterValidator, Field, field_validator, model_validator

from wanger_study.core.config import AIConfig, HttpConfig, StrictModel
from wanger_study.domain.enums import VISA_CATEGORY, SourceType, Transport

# --------------------------------------------------------------------------------------------
# sources.yaml (the seed file of sources)
# --------------------------------------------------------------------------------------------


#: the "country" of an institution that serves several countries (Erasmus Mundus, a test)
INTERNATIONAL = "INT"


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
    #: category of a single-purpose feed; decides when the headline does not
    default_category: str | None = None
    #: the licence allows quoting the feed's own summary (otherwise: headline, facts and link)
    excerpt: bool = False
    #: an institution that also relays other institutions' calls: an item that names none of these
    #: is not clearly its own, so it waits for the owner
    own_names: list[str] = []
    #: a blog about many things: the headline must name one of these (its own test)
    title_names: list[str] = []
    source_type: SourceType
    transport: Transport = Transport.RSS
    #: set by a human (the owner); the system and the AI never change it
    reliability_score: int = Field(ge=0, le=100)
    active: bool = True
    inactive_reason: str | None = None
    rss_url: str | None = None
    #: this site's own sections that are never study news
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
# taxonomy: countries.yaml, levels.yaml, fields.yaml, categories.yaml
# --------------------------------------------------------------------------------------------

#: keywords per language ("en", "fa" …). A trailing ``*`` matches any ending (``scholarship*``).
HASHTAG = r"^[^\s#\u200c-]+$"
ID = r"^[a-z][a-z0-9_]{1,31}$"


def words(groups: dict[str, list[str]]) -> list[str]:
    return [word for group in groups.values() for word in group]


def _keyword_shape(groups: dict[str, list[str]]) -> dict[str, list[str]]:
    for word in words(groups):
        if not word.strip("* ") or "*" in word[:-1]:
            raise ValueError(f"keyword {word!r}: only a trailing * is understood")
    return groups


Words = Annotated[dict[str, list[str]], AfterValidator(_keyword_shape)]


def _unique(ids: list[str], what: str) -> None:
    if len(ids) != len(set(ids)):
        raise ValueError(f"duplicate {what} id")


class CountryConfig(StrictModel):
    id: str = Field(pattern=r"^[A-Z]{2}$")
    name_en: str
    name_fa: str
    flag: str = Field(min_length=1, max_length=4)
    hashtag: str = Field(pattern=HASHTAG)
    active: bool = True
    names: Words
    codes: list[str] = []  # matched case-sensitively: US is a country, "us" is not


class CountriesFile(StrictModel):
    version: int = 1
    origin_prefixes: Words
    countries: list[CountryConfig]

    @model_validator(mode="after")
    def _check(self) -> CountriesFile:
        _unique([c.id for c in self.countries], "country")
        return self

    @property
    def active(self) -> list[CountryConfig]:
        return [c for c in self.countries if c.active]

    def get(self, country_id: str) -> CountryConfig | None:
        return next((c for c in self.countries if c.id == country_id), None)


class TermConfig(StrictModel):
    """A study level or a field of study."""

    id: str = Field(pattern=ID)
    name_fa: str
    active: bool = True
    keywords: Words
    #: more words for a user's search only; in news they would mean other things as well
    search: list[str] = []


class LevelsFile(StrictModel):
    version: int = 1
    levels: list[TermConfig]

    @model_validator(mode="after")
    def _check(self) -> LevelsFile:
        _unique([t.id for t in self.levels], "level")
        return self

    def names(self, ids: list[str]) -> list[str]:
        return [t.name_fa for t in self.levels if t.id in ids]


class FieldsFile(StrictModel):
    version: int = 1
    fields: list[TermConfig]

    @model_validator(mode="after")
    def _check(self) -> FieldsFile:
        _unique([t.id for t in self.fields], "field")
        return self


class CategoryConfig(StrictModel):
    id: str = Field(pattern=ID)
    name_fa: str
    icon: str = Field(min_length=1, max_length=4)
    hashtag: str = Field(pattern=HASHTAG)
    active: bool = True
    owner_approval: bool = False
    official_only: bool = False
    opportunity: bool = False
    keywords: Words
    signals: Words = {}


class CategoriesFile(StrictModel):
    version: int = 1
    #: the first category with a hit wins, so the order is the precedence
    categories: list[CategoryConfig]

    @model_validator(mode="after")
    def _check(self) -> CategoriesFile:
        _unique([c.id for c in self.categories], "category")
        visa = self.get(VISA_CATEGORY)
        if visa is None or not visa.owner_approval or not visa.active:
            raise ValueError("category 'visa' must exist, be active and keep owner_approval: true")
        if self.categories[0].id != VISA_CATEGORY:
            raise ValueError("category 'visa' must come first (it has precedence)")
        return self

    def get(self, category_id: str | None) -> CategoryConfig | None:
        return next((c for c in self.categories if c.id == category_id), None)


# --------------------------------------------------------------------------------------------
# deadlines.yaml, facts.yaml, editorial.yaml
# --------------------------------------------------------------------------------------------


class DeadlinesFile(StrictModel):
    version: int = 1
    months: list[list[str]] = Field(min_length=12, max_length=12)
    deadline_cues: Words
    weak_cues: Words
    application_words: Words
    opening_cues: Words
    event_cues: Words
    rolling_phrases: Words
    relative_words: Words
    timezones: dict[str, int | str]
    unclear_timezones: list[str]

    @field_validator("timezones")
    @classmethod
    def _zones_exist(cls, zones: dict[str, int | str]) -> dict[str, int | str]:
        for name, value in zones.items():
            if isinstance(value, str):
                try:
                    ZoneInfo(value)
                except (ZoneInfoNotFoundError, ValueError) as exc:
                    raise ValueError(f"timezone {name}: unknown zone {value!r}") from exc
            elif abs(value) > 14 * 60:
                raise ValueError(f"timezone {name}: {value} minutes is not an offset")
        return zones


class FactsFile(StrictModel):
    version: int = 1
    max_quote_chars: int = Field(ge=60, le=600)
    max_conditions: int = Field(ge=1, le=5)
    funding: Words
    conditions: Words
    priority_conditions: Words


class EditorialFile(StrictModel):
    version: int = 1
    immigration_words: Words
    promo_phrases: Words
    promo_tags: list[str]
    promo_url_parts: list[str]
    upfront_fee_phrases: Words
    upfront_fee_exceptions: Words
    roundup_phrases: Words

    @model_validator(mode="after")
    def _not_empty(self) -> EditorialFile:
        for name in ("immigration_words", "promo_phrases", "upfront_fee_phrases"):
            if not words(getattr(self, name)):
                raise ValueError(f"{name} cannot be empty: it is a safety rule")
        return self


# --------------------------------------------------------------------------------------------
# guard.yaml
# --------------------------------------------------------------------------------------------


class WordPair(StrictModel):
    """The source's words and the Persian ones that mean the same."""

    source: list[str] = Field(min_length=1)
    fa: list[str] = Field(min_length=1)


class KeptRule(WordPair):
    label: str
    title: bool = False
    with_number: bool = False
    ignore: list[str] = []


class GuardFile(StrictModel):
    version: int = 1
    units: dict[str, WordPair]
    money: list[str]
    scales: dict[int, list[str]]
    number_words: dict[int, list[str]]
    not_numbers: list[str]
    scores: dict[str, WordPair]
    grounded: list[WordPair]
    kept: list[KeptRule]
    forbidden: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> GuardFile:
        if unknown := set(self.money) - set(self.units):
            raise ValueError(f"money: unknown units {sorted(unknown)}")
        texts = " ".join(word for pair in self.grounded for word in pair.fa)
        if not self.kept or "ایران" not in texts or "افغان" not in texts:
            raise ValueError("the checks of negations, Iranians and Afghans cannot be removed")
        return self


# --------------------------------------------------------------------------------------------
# opportunities.yaml
# --------------------------------------------------------------------------------------------


class OpportunitiesFile(StrictModel):
    version: int = 1
    kinds: dict[str, list[str]]
    generic: Words
    window_days: int = Field(default=200, ge=1)
    max_candidates: int = Field(default=5000, ge=10)
    max_round_gap_days: int = Field(default=150, ge=1)


# --------------------------------------------------------------------------------------------
# locales.yaml
# --------------------------------------------------------------------------------------------


class LanguageConfig(StrictModel):
    name: str  # in the language itself
    digits: Literal["fa", "latin"] = "latin"
    jalali: bool = False
    months: list[str] = Field(min_length=12, max_length=12)
    countries: dict[str, str] = {}
    levels: dict[str, str] = {}
    fields: dict[str, str] = {}
    texts: dict[str, str]


class LocalesFile(StrictModel):
    version: int = 1
    default: str
    languages: dict[Annotated[str, Field(pattern=r"^[a-z]{2}$")], LanguageConfig]

    @model_validator(mode="after")
    def _same_texts(self) -> LocalesFile:
        if self.default not in self.languages:
            raise ValueError(f"default language {self.default!r} is missing")

        def shape(texts: dict[str, str]) -> dict[str, set[str]]:
            return {
                key: {name for _, name, _, _ in Formatter().parse(text) if name is not None}
                for key, text in texts.items()
            }

        wanted = shape(self.languages[self.default].texts)
        for code, language in self.languages.items():
            found = shape(language.texts)
            wrong = [k for k in wanted.keys() | found.keys() if wanted.get(k) != found.get(k)]
            if wrong:
                raise ValueError(f"language {code}: missing or different texts: {sorted(wrong)}")
        return self


# --------------------------------------------------------------------------------------------
# pipeline.yaml
# --------------------------------------------------------------------------------------------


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
    window_hours: int = Field(default=720, ge=1)
    max_candidates: int = Field(default=5000, ge=10)
    shingle_size: int = Field(default=2, ge=1, le=8)


class ClassificationConfig(StrictModel):
    max_countries: int = Field(default=3, ge=1, le=8)  # named in a post
    max_fields: int = Field(default=5, ge=1, le=20)
    max_hashtags: int = Field(default=3, ge=0, le=3)


class PublishConfig(StrictModel):
    max_posts_per_run: int = Field(default=5, ge=0, le=100)
    max_article_age_hours: float = Field(default=72, gt=0)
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

    interval_seconds: float = Field(default=900, ge=15)
    heartbeat_seconds: float = Field(default=300, ge=10)
    #: scheduled Actions runs stand by while the heartbeat is younger than this
    fallback_after_minutes: float = Field(default=20, gt=0)
    #: answer users and the owner at once (long polling) between the runs
    listen: bool = True
    listen_timeout_seconds: int = Field(default=15, ge=0, le=50)


class GuardLimits(StrictModel):
    max_title_chars: int = Field(default=160, ge=40)
    max_statement_chars: int = Field(default=350, ge=100)


class ReviewConfig(StrictModel):
    """The owner's cards. What needs the owner is decided in the code, not here."""

    max_cards_per_run: int = Field(default=5, ge=0, le=50)
    send_to: Literal["owner", "all_admins"] = "owner"
    #: an item may wait this long for the owner (an open deadline is checked anyway)
    max_wait_hours: float = Field(default=168, gt=0)


Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
Hour = Annotated[int, Field(ge=0, le=23)]


class RemindersConfig(StrictModel):
    """Reminders of a deadline in the channel, in reply to the item's post."""

    enabled: bool = True
    days: list[Annotated[int, Field(ge=1, le=365)]] = [30, 7, 1]
    grace_days: int = Field(default=1, ge=0, le=5)
    from_hour: Hour = 9
    to_hour: int = Field(default=22, ge=1, le=24)
    quiet_days_after_post: int = Field(default=2, ge=0)
    max_per_run: int = Field(default=5, ge=0, le=50)


class WeeklyConfig(StrictModel):
    enabled: bool = True
    weekday: Weekday = "fri"
    hour: Hour = 18
    catch_up_hours: int = Field(default=12, ge=1, le=120)


class CalendarConfig(WeeklyConfig):
    weekday: Weekday = "sat"
    hour: Hour = 10
    horizon_days: int = Field(default=90, ge=1, le=400)
    max_entries: int = Field(default=30, ge=1, le=100)


class UsersConfig(StrictModel):
    """The private chat for everyone (services/users.py)."""

    enabled: bool = True
    page_size: int = Field(default=5, ge=1, le=8)
    max_saved: int = Field(default=30, ge=1, le=50)
    max_updates_per_minute: int = Field(default=20, ge=1)
    membership_cache_minutes: int = Field(default=10, ge=0)
    max_notices_per_run: int = Field(default=300, ge=1)
    #: someone who blocked the bot is forgotten after this
    delete_blocked_after_days: int = Field(default=30, ge=1)


class BroadcastConfig(StrictModel):
    per_second: float = Field(default=20, gt=0, le=25)  # Telegram allows about 30
    max_per_run: int = Field(default=1000, ge=1)


class MotherConfig(StrictModel):
    """Events to the mother bot; the address and the secret are settings."""

    enabled: bool = True
    timeout_seconds: float = Field(default=10, gt=0, le=60)
    batch_size: int = Field(default=50, ge=1, le=500)
    backoff_minutes: int = Field(default=15, ge=1)  # doubled after every failure, at most a day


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
    guard: GuardLimits = GuardLimits()
    review: ReviewConfig = ReviewConfig()
    reminders: RemindersConfig = RemindersConfig()
    calendar: CalendarConfig = CalendarConfig()
    weekly_report: WeeklyConfig = WeeklyConfig()
    users: UsersConfig = UsersConfig()
    broadcast: BroadcastConfig = BroadcastConfig()
    mother: MotherConfig = MotherConfig()


class AppConfig(StrictModel):
    sources: SourcesFile
    countries: CountriesFile
    levels: LevelsFile
    fields_of_study: FieldsFile
    categories: CategoriesFile
    deadlines: DeadlinesFile
    facts: FactsFile
    editorial: EditorialFile
    guard: GuardFile
    opportunities: OpportunitiesFile
    locales: LocalesFile
    pipeline: PipelineConfig

    @model_validator(mode="after")
    def _references(self) -> AppConfig:
        known = {c.id for c in self.countries.countries} | {INTERNATIONAL}
        for source in self.sources.sources:
            if source.default_category and self.categories.get(source.default_category) is None:
                raise ValueError(
                    f"source {source.id}: unknown category {source.default_category!r}"
                )
            if source.country is not None and source.country not in known:
                raise ValueError(f"source {source.id}: unknown country {source.country!r}")
            if source.active and source.is_official and source.country is None:
                raise ValueError(f"source {source.id}: an official source needs its country")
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
