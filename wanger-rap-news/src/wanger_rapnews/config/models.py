"""Typed configuration. Every threshold and limit lives here (defaults) and in ``config/*.yaml``
(the values in use) — no magic numbers in the code (core rule)."""

from __future__ import annotations

import re
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from wanger_rapnews.enums import (
    SENSITIVE_CATEGORIES,
    CaptionOverflow,
    Category,
    EditBehavior,
    EditFallback,
    Mode,
    Reliability,
    ReviewLevel,
    SourceScope,
    Verification,
)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


#: a time of day, 24 hours (Phase 5: the daily brief, the weekly report)
TIME_OF_DAY = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def time_of_day(value: str, what: str) -> str:
    if not TIME_OF_DAY.match(value):
        raise ValueError(f"{what}: a time is HH:MM (24 hours), not {value!r}")
    return value


def time_zone(value: str, what: str) -> str:
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"{what}: unknown time zone {value!r}") from None
    return value


class TelegramConfig(_Strict):
    #: long polling: Telegram keeps the request open until an update arrives or this many seconds
    long_poll_seconds: int = Field(25, ge=0, le=50)
    #: HTTP timeout of Bot API calls; must be longer than the long poll
    request_timeout_seconds: float = Field(40, gt=0)
    allowed_updates: list[str] = Field(
        default_factory=lambda: [
            "message",
            "channel_post",
            "edited_channel_post",
            "callback_query",
        ]
    )
    #: run-once (GitHub Actions fallback) reads at most this many getUpdates pages of 100
    poll_max_pages: int = Field(10, ge=1, le=100)
    #: a 429 asking to wait longer than this is not waited for in place (the job is rescheduled)
    rate_limit_max_wait_seconds: float = Field(30, ge=0)
    webhook_path: str = "/telegram/webhook"
    webhook_max_connections: int = Field(10, ge=1, le=100)
    #: webhook mode: how often the app checks getWebhookInfo and registers the webhook again
    webhook_check_minutes: float = Field(5, gt=0)
    #: D-51: a channel post whose language has no destination channel yet waits this long
    #: before it is looked at again — like an article (D-26), nothing is written and no AI is
    #: asked for a channel that does not exist; /setdestination wakes it at once
    no_destination_retry_minutes: float = Field(10, gt=0)
    #: D-51: a channel post never processed this long after the bot received it (it waited for
    #: its language's channel, or the worker was down) is rejected as too old, never published:
    #: a new channel does not start with a flood of old news
    max_wait_hours: float = Field(48, gt=0)

    @model_validator(mode="after")
    def _timeout_covers_long_poll(self) -> TelegramConfig:
        if self.request_timeout_seconds <= self.long_poll_seconds:
            raise ValueError("telegram.request_timeout_seconds must exceed long_poll_seconds")
        return self

    @field_validator("webhook_path")
    @classmethod
    def _path(cls, value: str) -> str:
        if not value.startswith("/") or " " in value:
            raise ValueError("telegram.webhook_path must start with / and have no spaces")
        return value


class AlbumConfig(_Strict):
    #: an album is complete when no new item arrived for this many seconds (spec §4: 2–3 s)
    window_seconds: float = Field(2.5, gt=0, le=60)
    #: Telegram albums have 2–10 items
    max_items: int = Field(10, ge=2, le=10)
    #: tell the admins once when a part arrives after its album was already processed
    notify_late_part: bool = True


class DedupConfig(_Strict):
    #: compare with posts of the last N days
    window_days: int = Field(7, ge=1, le=90)
    near_enabled: bool = True
    #: SimHash: at most this many differing bits (of 64) is a near duplicate. Strict on purpose:
    #: a wrong "duplicate" hides news (docs/DECISIONS.md D-11)
    simhash_max_distance: int = Field(3, ge=0, le=16)
    shingle_size: int = Field(2, ge=1, le=5)
    #: shorter texts are compared exactly only (their SimHash is unreliable)
    min_tokens: int = Field(10, ge=1)
    max_candidates: int = Field(3000, ge=10)


class PublishConfig(_Strict):
    #: pacing per destination chat (Bot FAQ: about one message per second in one chat, 20 per
    #: minute in a group); 3 s = at most 20 per minute
    min_interval_seconds: float = Field(3.0, ge=0)
    max_attempts: int = Field(5, ge=1, le=20)
    backoff_base_seconds: float = Field(5, gt=0)
    backoff_max_seconds: float = Field(600, gt=0)
    text_limit: int = Field(4096, ge=100, le=4096)
    caption_limit: int = Field(1024, ge=100, le=1024)
    #: auto: a preview for the first link of the source text, none when it has no link
    link_preview: Literal["auto", "off"] = "auto"
    #: a claim older than this (a crash between "claim" and "record") becomes ``uncertain``
    stale_claim_minutes: float = Field(15, gt=0)


class ReviewConfig(_Strict):
    #: push a card with ✅ / ❌ to every admin when a post needs a human
    notify_admins: bool = True
    max_cards_per_cycle: int = Field(10, ge=0)
    preview_chars: int = Field(900, ge=100, le=3500)
    pending_list_limit: int = Field(10, ge=1, le=50)
    # ---- Phase 5 (D-42): the review level of each category
    #: automatic: published at once when nothing else needs a human; semi: the admins get the
    #: card and it is published after ``semi_delay_minutes`` unless one rejects it; manual:
    #: waits for an admin's ✅. An item of several categories gets the strictest level, and
    #: every other reason (sensitive, low scores, the post-check …) applies at any level.
    #: /review changes a level at runtime (stored in ``settings``, which wins).
    default_level: ReviewLevel = ReviewLevel.AUTOMATIC
    levels: dict[Category, ReviewLevel] = Field(default_factory=dict)
    semi_delay_minutes: int = Field(30, ge=1, le=1440)
    #: how many due semi-automatic items one worker cycle approves
    semi_per_cycle: int = Field(20, ge=1, le=200)
    #: the AI's categories (its classify answer) count too: they can only make review stricter
    ai_categories: bool = True

    @field_validator("levels")
    @classmethod
    def _sensitive_stay_manual(
        cls, value: dict[Category, ReviewLevel]
    ) -> dict[Category, ReviewLevel]:
        lowered = sorted(
            c.value
            for c, level in value.items()
            if c in SENSITIVE_CATEGORIES and level is not ReviewLevel.MANUAL
        )
        if lowered:
            raise ValueError(
                f"review.levels: {', '.join(lowered)} are sensitive news (golden rule 8): "
                "always manual"
            )
        return value


class WorkerConfig(_Strict):
    #: wake up at least this often even without new updates (retries, timers)
    idle_seconds: float = Field(30, gt=0)
    #: split processes without Redis: the worker looks for new updates this often
    poll_seconds: float = Field(2.0, gt=0)
    heartbeat_seconds: float = Field(60, gt=0)
    #: the scheduler role (stale claims, stuck jobs, webhook check, purge) runs this often
    scheduler_seconds: float = Field(60, gt=0)
    #: GitHub Actions takes over when the server's heartbeat is older than this
    fallback_after_minutes: float = Field(5, gt=0)
    jobs_per_cycle: int = Field(20, ge=1)
    updates_per_cycle: int = Field(200, ge=1)


class LocksConfig(_Strict):
    run_ttl_minutes: float = Field(10, gt=0)
    #: the single reader of Telegram (getUpdates) and the single update processor
    poll_ttl_seconds: float = Field(120, gt=0)
    process_ttl_seconds: float = Field(120, gt=0)


class RetentionConfig(_Strict):
    updates_days: int = Field(14, ge=1)
    logs_days: int = Field(30, ge=1)
    jobs_days: int = Field(30, ge=1)
    batch_size: int = Field(1000, ge=10)


class NoticesConfig(_Strict):
    #: owner notices (unknown channel, uncertain post …) per cycle; more are counted, not sent
    max_per_cycle: int = Field(5, ge=0)
    #: a stranger gets «دسترسی ندارید» at most once per this many minutes
    access_denied_cooldown_minutes: float = Field(10, ge=0)
    notify: Literal["owner", "admins"] = "owner"
    notify_duplicates: bool = False


class AIConfig(_Strict):
    """The AI layer (spec §9). ``none`` (Phase 1 default, D-07): AI modes go to a human.
    ``gemini`` (Phase 2, D-21): Google Gemini over REST with the bot's own key
    (``WANGER_RAPNEWS_GEMINI_API_KEY``). Without the key the bot runs as ``none`` and says so in
    ``/status`` and ``doctor``. Tests inject ``FakeAIProvider``."""

    provider: Literal["none", "gemini"] = "none"
    timeout_seconds: float = Field(30, gt=0)
    max_attempts: int = Field(2, ge=1, le=5)
    max_input_chars: int = Field(6000, ge=500)
    #: SUMMARIZE / SMART: the summary may be at most this share of the source length
    max_summary_ratio: float = Field(0.8, gt=0, le=1)
    #: SMART: a source longer than this is summarized, a shorter one rewritten
    smart_summary_chars: int = Field(700, ge=100)
    # ---- Phase 2: the provider (Gemini values follow Wanger News, which runs the same models)
    model: str = Field("gemini-3.5-flash-lite", min_length=1, max_length=64)
    #: tried in order when the model answers "overloaded" (HTTP 500 / 503 / 504)
    fallback_models: list[str] = Field(default_factory=lambda: ["gemini-3.6-flash"])
    api_base: str = "https://generativelanguage.googleapis.com/v1beta"
    #: json_schema: the answer's JSON schema is sent as responseJsonSchema (and is always in the
    #: prompt too); prompt_only: only in the prompt (for a model that refuses the field)
    schema_mode: Literal["json_schema", "prompt_only"] = "json_schema"
    thinking_level: str | None = "minimal"
    temperature: float = Field(0.2, ge=0, le=2)
    max_output_tokens: int = Field(4096, ge=256)
    #: free-tier friendly budget: at most this many calls a day (the day of the provider's
    #: quota, see quota_reset_timezone) and per minute; over budget, articles wait and channel
    #: posts go to a human (D-21)
    max_calls_per_day: int = Field(150, ge=0)
    requests_per_minute: int = Field(8, ge=1, le=600)
    quota_reset_timezone: str = "America/Los_Angeles"
    #: an article that met an exhausted budget is looked at again after this long
    budget_retry_minutes: float = Field(30, gt=0)
    #: AI check for sensitive topics (golden rule 8) besides the keyword rules: for sources that
    #: are not in Persian (the keyword lists are mostly Persian), always, or never — site
    #: articles (D-25), channel posts and their edits (D-54)
    sensitive_check: Literal["non_persian", "always", "off"] = "non_persian"
    #: planning only (the free tier costs nothing): USD per million tokens
    price_input_per_million: float = Field(0.30, ge=0)
    price_output_per_million: float = Field(2.50, ge=0)
    #: the embedding model (Phase 3 uses embeddings; Phase 2 only implements the call)
    embedding_model: str = Field("gemini-embedding-001", min_length=1, max_length=64)

    @field_validator("quota_reset_timezone")
    @classmethod
    def _zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"ai.quota_reset_timezone: unknown time zone {value!r}") from None
        return value

    @field_validator("api_base")
    @classmethod
    def _https(cls, value: str) -> str:
        if not value.startswith("https://"):
            raise ValueError("ai.api_base must be an https:// URL")
        return value.rstrip("/")


class SourceDefaults(_Strict):
    """``source_channel_settings`` of a newly added source. ``mode: null`` = the destination's
    ``default_mode``."""

    mode: Mode | None = None
    preserve_media: bool = True
    add_source_link: bool = True
    add_destination_link: bool = True
    require_review: bool = False
    edit_behavior: EditBehavior = EditBehavior.UPDATE_DESTINATION
    priority: int = Field(50, ge=0, le=100)
    #: Phase 2 (D-20): caps the «📌 وضعیت» line of AI modes; ``official`` allows «رسمی»
    reliability: Reliability = Reliability.MEDIUM


class DestinationDefaults(_Strict):
    default_mode: Mode = Mode.COPY
    default_language: str = "fa"
    auto_publish: bool = True
    minimum_confidence: int = Field(0, ge=0, le=100)
    minimum_importance: int = Field(0, ge=0, le=100)
    cta_text: str = Field("📢 اخبار رپ فارسی", min_length=1, max_length=200)
    caption_overflow: CaptionOverflow = CaptionOverflow.SEPARATE_TEXT
    edit_fallback: EditFallback = EditFallback.LOG
    #: /markdeleted also deletes the copy in the destination (spec §5: off by default)
    mirror_deletes: bool = False


class DefaultsConfig(_Strict):
    source: SourceDefaults = Field(default_factory=SourceDefaults)
    destination: DestinationDefaults = Field(default_factory=DestinationDefaults)


class TemplatesConfig(_Strict):
    #: the news part (🎤 headline, text, 📌 status) and the attribution + CTA part (spec §5)
    post: str = "post.fa.html.j2"
    attribution: str = "attribution.fa.html.j2"
    #: the attribution + CTA block must never be cut: it may use at most this much of a caption
    attribution_max_chars: int = Field(400, ge=50, le=900)
    #: Phase 2: a public-source item (🎤 headline, summary, excerpt, 📌 status) and its
    #: attribution (📰 source, 🔗 link to the article, CTA)
    article: str = "article.fa.html.j2"
    article_attribution: str = "article_attribution.fa.html.j2"
    #: Phase 5 (D-44): the daily brief
    daily: str = "daily.fa.html.j2"


# ------------------------------------------------------------------ Phase 2: public sources


class HttpConfig(_Strict):
    """Outbound HTTP for public sources (copied from Wanger News' core; D-17). Every hop of every
    request goes through the SSRF guard; the connection goes to the address the guard checked."""

    #: no personal data, no repository link: a plain product name (robots.txt groups match it)
    user_agent: str = Field("WangerRapNewsBot/0.2 (RSS reader)", min_length=3, max_length=200)
    robots_user_agent: str = Field("WangerRapNewsBot", min_length=3, max_length=64)
    timeout_seconds: float = Field(15, gt=0, le=120)
    connect_timeout_seconds: float = Field(10, gt=0, le=60)
    max_response_bytes: int = Field(3_000_000, ge=10_000, le=50_000_000)
    max_redirects: int = Field(5, ge=0, le=10)
    retries: int = Field(1, ge=0, le=5)
    backoff_base_seconds: float = Field(1, ge=0)
    backoff_max_seconds: float = Field(10, ge=0)
    #: a 429 / 503 asking to wait longer than this is not waited for (the next fetch is later)
    retry_after_max_seconds: float = Field(30, ge=0)
    allowed_ports: list[int] = Field(default_factory=lambda: [80, 443])
    #: robots.txt is fetched again after this long (per source; RFC 9309 allows a day)
    robots_cache_hours: float = Field(24, gt=0, le=168)
    #: a robots.txt Crawl-delay longer than this is capped (a page fetch never waits longer)
    max_crawl_delay_seconds: float = Field(10, ge=0, le=120)


class UrlPolicyConfig(_Strict):
    """Which query parameters are tracking noise (removed for duplicate detection)."""

    tracking_params: list[str] = Field(
        default_factory=lambda: [
            "fbclid", "gclid", "dclid", "msclkid", "yclid", "mc_cid", "mc_eid", "igshid",
            "ref", "ref_src", "spm", "cmpid", "ocid",
        ]
    )  # fmt: skip
    tracking_prefixes: list[str] = Field(
        default_factory=lambda: ["utm_", "at_", "ns_", "pk_", "mtm_", "hsa_", "oly_"]
    )
    strip_host_prefixes: list[str] = Field(default_factory=lambda: ["www.", "m.", "amp."])


class WebSourcesConfig(_Strict):
    """Web sources (a page that lists articles; D-15): only with robots.txt allowing it and the
    admin's confirmation that the site's terms allow it."""

    max_links_per_fetch: int = Field(10, ge=1, le=50)
    #: pause between two pages of one site (robots.txt Crawl-delay wins when it is longer)
    per_host_delay_seconds: float = Field(2, ge=0, le=60)
    #: how much of an article page's body may be used as AI input (never published, D-18)
    body_paragraphs: int = Field(8, ge=0, le=50)


class SourceRowDefaults(_Strict):
    """A newly added public source (``/addsource``), changeable with ``/source <id> …``."""

    reliability: Reliability = Reliability.MEDIUM
    priority: int = Field(50, ge=0, le=100)
    scope: SourceScope = SourceScope.MIXED
    #: SMART: a short Persian summary (spec §11); None = the destination's default_mode
    mode: Mode | None = Mode.SMART
    require_review: bool = False
    fetch_interval_minutes: int = Field(30, ge=5, le=1440)


class SourcesConfig(_Strict):
    """Public sources (spec §11, Phase 2): RSS / Atom feeds and web pages (D-15 … D-19)."""

    #: the collector (scheduler role) looks for due sources and articles this often
    tick_seconds: float = Field(30, gt=0)
    #: per collector cycle: at most this many sources fetched / articles processed, and the cycle
    #: stops starting new work after this many seconds (a slow AI never blocks the scheduler)
    sources_per_tick: int = Field(5, ge=1, le=100)
    articles_per_tick: int = Field(10, ge=1, le=200)
    tick_budget_seconds: float = Field(50, gt=0)
    min_interval_minutes: int = Field(10, ge=1)
    #: a failing source is tried after interval × 2^failures, at most this long
    max_backoff_minutes: int = Field(720, ge=10)
    #: the admins are told once when a source failed this many times in a row
    notify_after_failures: int = Field(3, ge=1)
    max_entries_per_fetch: int = Field(50, ge=1, le=500)
    #: older items are stored as ``ignored_old`` and never published
    max_age_hours: float = Field(48, gt=0)
    #: a publication date further in the future than this is clamped to the fetch time
    max_future_skew_minutes: float = Field(30, ge=0)
    #: what to do with the items already in a source on its first fetch (D-16): ``baseline``
    #: marks them seen (nothing old floods the channel), ``recent`` processes those younger
    #: than max_age_hours
    first_fetch: Literal["baseline", "recent"] = "baseline"
    health_days: int = Field(30, ge=1)
    http: HttpConfig = Field(default_factory=HttpConfig)
    url_policy: UrlPolicyConfig = Field(default_factory=UrlPolicyConfig)
    web: WebSourcesConfig = Field(default_factory=WebSourcesConfig)
    defaults: SourceRowDefaults = Field(default_factory=SourceRowDefaults)


class ArticlesConfig(_Strict):
    """How a public-source item is stored and published (D-18): only a headline, a short
    summary, a limited excerpt and the link — never the article itself."""

    min_title_chars: int = Field(8, ge=1)
    title_max_chars: int = Field(300, ge=20, le=1000)
    description_max_chars: int = Field(4000, ge=100)
    #: body text kept as AI input only (never published, never for paywalled pages)
    content_max_chars: int = Field(6000, ge=0)
    #: the verbatim excerpt from the source's own description, cut at a word boundary
    excerpt_max_chars: int = Field(280, ge=0, le=1000)
    #: the AI's summary of an article: at most this long (a summary, never the article)
    summary_max_chars: int = Field(600, ge=100, le=2000)
    #: an excerpt in another language than the destination's (an English quote in a Persian
    #: channel) only when this is on
    excerpt_other_languages: bool = False
    #: article: Telegram shows the article page's own preview; off: no preview
    link_preview: Literal["article", "off"] = "article"
    #: the mode of an admin's /publish <url> (null = the destination's default_mode)
    manual_mode: Mode | None = Mode.SMART
    #: an article whose AI call failed is tried again after this long (publish.max_attempts
    #: times in all, then it is a dead letter in /failed); the per-call retries come first
    ai_retry_minutes: float = Field(15, gt=0)
    #: D-26: an article whose language has no channel (it was removed) waits this long before
    #: it is looked at again — nothing is written, and no AI is asked, for a missing channel
    no_destination_retry_minutes: float = Field(10, gt=0)


class RelevanceConfig(_Strict):
    """The relevance filter for ``mixed`` sources (D-19): is this item about the rap scene of
    its channel? The topic words are in ``classification.yaml`` (``relevance``), each scene's
    context words and artists in ``languages.yaml`` (D-26)."""

    #: an AI answer "this is Persian rap" counts only with at least this confidence
    ai_min_confidence: int = Field(60, ge=0, le=100)
    #: an item the rules cannot decide, when no AI can: left out (default) or sent to a human
    unsure_without_ai: Literal["ignore", "review"] = "ignore"


class IntelligenceConfig(_Strict):
    """Phase 3 (spec §11; docs/DECISIONS.md D-29 … D-35): events (= story clusters), semantic
    duplicates, entities, claims and the six-state status line. Conservative by design: a
    wrong merge hides news, so a match needs meaning AND names or time AND (when both items
    have rule categories) a shared category."""

    enabled: bool = True
    # ---- embeddings (the AI provider's embedding model, ``ai.embedding_model``)
    embed: bool = True
    #: smaller vectors keep a free-tier database small (Gemini supports 768 / 1536 / 3072)
    embedding_dimensions: int = Field(768, ge=16, le=3072)
    embedding_task: Literal["CLUSTERING", "SEMANTIC_SIMILARITY"] = "CLUSTERING"
    #: the start of the item (headline + text) that is embedded, in its own language
    embed_text_chars: int = Field(1500, ge=100)
    #: the embedding model has its own quota: counted apart from ``ai.max_calls_per_day``
    max_embeddings_per_day: int = Field(1000, ge=0)
    # ---- same event (D-29): recent events of the item's scene are compared with it
    window_hours: float = Field(72, gt=0)
    max_candidates: int = Field(300, ge=10)
    #: same event when cosine >= min_cosine AND (cosine >= strong_cosine OR shared names)
    min_cosine: float = Field(0.86, gt=0, le=1)
    strong_cosine: float = Field(0.93, gt=0, le=1)
    min_name_overlap: float = Field(0.25, ge=0, le=1)
    #: closer than this in time counts fully; farther, less, until window_hours
    time_full_hours: float = Field(12, gt=0)
    #: two items with rule categories but none in common are never one event
    require_shared_category: bool = True
    score_weights: dict[str, float] = Field(
        default_factory=lambda: {"cosine": 0.7, "names": 0.2, "time": 0.1}
    )
    # ---- entities and claims (D-32, D-34): one AI call per item that joined an event
    facts: bool = True
    #: also for semantic duplicates (their claims confirm or contradict the lead's)
    facts_for_duplicates: bool = True
    facts_text_chars: int = Field(4000, ge=500)
    max_claims: int = Field(12, ge=1, le=40)
    max_entities: int = Field(15, ge=1, le=50)
    facts_retry_minutes: float = Field(30, gt=0)
    facts_max_attempts: int = Field(4, ge=1, le=20)
    #: D-56: a source edits a post after its facts were stored — the evidence whose quote the
    #: edited text no longer has goes (no AI), and the AI reads the edited text again
    facts_after_edits: bool = True
    #: wait this long after an edit, so a burst of edits is read once (the last one)
    facts_edit_delay_seconds: float = Field(120, ge=0, le=3600)
    #: edits of one item read again at most this many times (later ones keep the last read)
    facts_max_edits: int = Field(5, ge=0, le=50)
    #: intel jobs (facts, status edits) the collector runs per cycle (scheduler role, D-22)
    intel_jobs_per_tick: int = Field(10, ge=1, le=200)
    #: AI-found names that are not in the registry become candidate artists / labels (shown in
    #: /artists as «پیشنهادی»; never facts about a person, golden rule 9)
    auto_candidates: bool = True
    #: D-63: when the AI could not read an item, a verified artist whose spelling its text
    #: carries word for word (capitalised Latin / Cyrillic, or every spelling after
    #: ``/artists match <id> on``) is linked to its event as «mentioned»: trends and timelines
    registry_mentions: bool = True
    # ---- verification (D-33)
    #: «تأییدشده»: this many independent origins of at least this reliability
    confirm_min_origins: int = Field(2, ge=2, le=10)
    confirm_min_reliability: Reliability = Reliability.MEDIUM
    #: two texts this close (SimHash bits) are one origin (a copied / syndicated text)
    syndication_max_distance: int = Field(3, ge=0, le=32)
    #: a published line that became stronger (e.g. «گزارش» → «تأییدشده») is edited in place
    edit_status_on_upgrade: bool = True
    #: the six states' marks after the label (🟢 🔵 🟡 🟠 🔴 ⚠️)
    status_icons: bool = True
    # ---- admin views
    events_list_limit: int = Field(15, ge=1, le=50)
    artists_list_limit: int = Field(25, ge=1, le=100)

    @model_validator(mode="after")
    def _cosines(self) -> IntelligenceConfig:
        if self.strong_cosine < self.min_cosine:
            raise ValueError("intelligence.strong_cosine must be >= min_cosine")
        if self.time_full_hours >= self.window_hours:
            raise ValueError("intelligence.time_full_hours must be < window_hours")
        return self


def _category_keys(values: dict[str, Any], what: str) -> None:
    known = {c.value for c in Category}
    unknown = sorted(set(values) - known)
    if unknown:
        raise ValueError(f"{what}: unknown categories {', '.join(unknown)}")


_LINES = {v.value for v in Verification}


class ImportanceConfig(_Strict):
    """Phase 4 (spec §11; docs/DECISIONS.md D-37): an event's importance, 0–100, as the
    weighted mean of its signals (each 0–100). It orders news and gates breaking news; the
    artist's ``news_priority_score`` is a news priority only, never a measure of artistic
    worth. A signal that is missing (no AI score) leaves the mean instead of counting as 0."""

    enabled: bool = True
    weights: dict[str, float] = Field(
        default_factory=lambda: {
            "category": 30.0,
            "artist": 25.0,
            "sources": 15.0,
            "verification": 15.0,
            "source_priority": 5.0,
            "ai": 10.0,
        }
    )
    #: per rule category (0–100); an event takes its highest
    category_scores: dict[str, int] = Field(default_factory=dict)
    default_category_score: int = Field(20, ge=0, le=100)
    #: when no verified, active artist is linked (a candidate never raises importance)
    default_artist_priority: int = Field(30, ge=0, le=100)
    #: this many independent origins give the full "sources" signal
    sources_full: int = Field(4, ge=1, le=50)
    verification_scores: dict[str, int] = Field(
        default_factory=lambda: {
            "official": 100,
            "confirmed": 90,
            "reported": 60,
            "conflicting": 40,
            "rumor": 20,
            "unverified": 10,
        }
    )

    @model_validator(mode="after")
    def _check(self) -> ImportanceConfig:
        allowed = {"category", "artist", "sources", "verification", "source_priority", "ai"}
        unknown = sorted(set(self.weights) - allowed)
        if unknown:
            raise ValueError(f"importance.weights: unknown signals {', '.join(unknown)}")
        if any(w < 0 for w in self.weights.values()) or not any(self.weights.values()):
            raise ValueError("importance.weights: non-negative, and at least one above 0")
        _category_keys(self.category_scores, "importance.category_scores")
        if any(not 0 <= v <= 100 for v in self.category_scores.values()):
            raise ValueError("importance.category_scores: 0–100")
        if set(self.verification_scores) - _LINES or any(
            not 0 <= v <= 100 for v in self.verification_scores.values()
        ):
            raise ValueError("importance.verification_scores: the six states, 0–100")
        return self


class BreakingConfig(_Strict):
    """Phase 4 (D-38): «🚨 خبر فوری». Only an important, fresh event whose line is strong
    enough (never a rumour or a single unconfirmed report: golden rule 1), at most so many an
    hour and a day per channel language."""

    enabled: bool = True
    min_importance: int = Field(75, ge=0, le=100)
    lines: list[Verification] = Field(
        default_factory=lambda: [Verification.OFFICIAL, Verification.CONFIRMED]
    )
    #: empty: any category
    categories: list[str] = Field(default_factory=list)
    max_age_minutes: float = Field(180, gt=0)
    max_per_hour: int = Field(2, ge=0)
    max_per_day: int = Field(6, ge=0)
    #: an event that becomes breaking after its post went out gets «🚨» in place (an edit)
    edit_published: bool = True

    @model_validator(mode="after")
    def _check(self) -> BreakingConfig:
        _category_keys(dict.fromkeys(self.categories, 0), "breaking.categories")
        bad = {Verification.RUMOR, Verification.UNVERIFIED, Verification.CONFLICTING}
        if bad & set(self.lines):
            raise ValueError("breaking.lines: a rumour or an unverified / conflicting event")
        return self


class TrendingConfig(_Strict):
    """Phase 4 (D-39): names (artists, works, labels) talked about much more in the window than
    in the baseline before it. Counted in independent origins of the events naming them."""

    enabled: bool = True
    window_hours: float = Field(6, gt=0, le=168)
    baseline_days: float = Field(7, gt=0, le=60)
    min_mentions: int = Field(3, ge=1)
    min_ratio: float = Field(2.0, ge=1)
    max_topics: int = Field(10, ge=1, le=50)
    #: the collector stores a snapshot (``trending_topics``) this often
    snapshot_minutes: float = Field(60, ge=5)
    keep_days: int = Field(30, ge=1)

    @model_validator(mode="after")
    def _check(self) -> TrendingConfig:
        if self.window_hours >= self.baseline_days * 24:
            raise ValueError("trending.window_hours must be shorter than baseline_days")
        return self


class ReleasesConfig(_Strict):
    """Phase 4 (D-40): release intelligence. A field (date, featured artists, producers, label,
    platforms) is taken only from a sentence of the source that names the work; its status
    follows the same rules as a claim's. A link's host names a platform."""

    enabled: bool = True
    #: host (or its parent domain) of a link → platform
    platform_hosts: dict[str, str] = Field(
        default_factory=lambda: {
            "spotify.com": "Spotify",
            "music.apple.com": "Apple Music",
            "itunes.apple.com": "Apple Music",
            "youtube.com": "YouTube",
            "youtu.be": "YouTube",
            "music.youtube.com": "YouTube Music",
            "soundcloud.com": "SoundCloud",
            "radiojavan.com": "Radio Javan",
            "rj.app": "Radio Javan",
            "deezer.com": "Deezer",
            "tidal.com": "Tidal",
            "music.yandex.ru": "Yandex Music",
            "music.yandex.com": "Yandex Music",
            "vk.com": "VK",
            "zvuk.com": "Zvuk",
            "bandcamp.com": "Bandcamp",
        }
    )
    #: a platform as written in a text (lower case) → its name
    platform_names: dict[str, str] = Field(
        default_factory=lambda: {
            "spotify": "Spotify",
            "اسپاتیفای": "Spotify",
            "спотифай": "Spotify",
            "apple music": "Apple Music",
            "اپل موزیک": "Apple Music",
            "youtube": "YouTube",
            "یوتیوب": "YouTube",
            "ютуб": "YouTube",
            "soundcloud": "SoundCloud",
            "ساندکلاد": "SoundCloud",
            "radio javan": "Radio Javan",
            "رادیو جوان": "Radio Javan",
            "رادیوجوان": "Radio Javan",
            "deezer": "Deezer",
            "tidal": "Tidal",
            "яндекс музыка": "Yandex Music",
            "yandex music": "Yandex Music",
            "вк": "VK",
            "звук": "Zvuk",
            "bandcamp": "Bandcamp",
        }
    )
    releases_list_limit: int = Field(15, ge=1, le=50)


class DissesConfig(_Strict):
    """Phase 4 (D-41): a diss or a beef exists only where a source SAYS so (a claim of kind
    diss / beef with its verbatim quote) — never from similar texts or a guess. It is «تأییدشده»
    only when that claim's line is in ``confirm_lines``; otherwise «تأییدنشده» (Unconfirmed)."""

    enabled: bool = True
    confirm_lines: list[Verification] = Field(
        default_factory=lambda: [Verification.OFFICIAL, Verification.CONFIRMED]
    )
    list_limit: int = Field(15, ge=1, le=50)

    @model_validator(mode="after")
    def _check(self) -> DissesConfig:
        bad = {Verification.RUMOR, Verification.UNVERIFIED, Verification.CONFLICTING}
        if bad & set(self.confirm_lines):
            raise ValueError("disses.confirm_lines: only official / confirmed / reported")
        return self


# ------------------------------------------------------------------ Phase 5 (D-43 … D-46)


class CorrectionsConfig(_Strict):
    """``/correct`` (D-43): edit, delete or a «⚠️ اصلاح خبر» note."""

    #: Telegram deletes a message only within 48 hours of sending it (Bot API deleteMessage):
    #: an older one gets a withdrawal note instead — never more than 48
    delete_max_hours: float = Field(48, gt=0, le=48)
    #: the admin's text (an edit or a note)
    max_text_chars: int = Field(3000, ge=50, le=3500)
    list_limit: int = Field(10, ge=1, le=50)


class DailyConfig(_Strict):
    """The daily brief «🎤 Wanger Persian Rap Daily» (D-44): one message a day in every
    channel, at ``time`` in the channel's time zone (languages.yaml ``timezone``). Only news
    the channel already published, with its status and source; no AI."""

    enabled: bool = True
    time: str = "21:00"
    #: fewer news than this since the last brief: no brief that day
    min_items: int = Field(3, ge=1, le=20)
    max_items: int = Field(10, ge=1, le=20)
    #: the brief lists what the channel published since its last brief, at most this far back
    window_hours: float = Field(24, gt=0, le=48)
    headline_chars: int = Field(90, ge=30, le=200)
    #: D-60: a routed channel (D-47) gets its own brief of the copies it showed, in its language
    routed: bool = True

    @field_validator("time")
    @classmethod
    def _time(cls, value: str) -> str:
        return time_of_day(value, "daily.time")

    @model_validator(mode="after")
    def _items(self) -> DailyConfig:
        if self.min_items > self.max_items:
            raise ValueError("daily.min_items must not exceed daily.max_items")
        return self


class WeeklyConfig(_Strict):
    """The weekly report (D-45): to the admins only, never to a channel. Its day and time are in
    the admins' time zone: the default language's ``timezone`` (languages.yaml)."""

    enabled: bool = True
    #: ISO weekday: 1 = Monday … 5 = Friday … 7 = Sunday
    weekday: int = Field(5, ge=1, le=7)
    time: str = "20:00"
    #: how many events, artists and sources each list shows
    top: int = Field(5, ge=1, le=20)
    #: D-59: a part Telegram refused is tried again this much later, until the week ends and
    #: at most ``publish.max_attempts`` times; one whose outcome is unknown never is
    retry_minutes: float = Field(30, ge=1, le=1440)

    @field_validator("time")
    @classmethod
    def _time(cls, value: str) -> str:
        return time_of_day(value, "weekly.time")


class AnalyticsConfig(_Strict):
    """``/analytics [days]`` (D-46)."""

    default_days: int = Field(7, ge=1, le=365)
    max_days: int = Field(90, ge=1, le=365)
    top: int = Field(10, ge=1, le=30)


class SourceHealthConfig(_Strict):
    """``/sourcehealth`` (D-46): every source channel and site."""

    window_days: int = Field(7, ge=1, le=90)
    #: this many failed reads of a site in a row: «⚠️»
    failure_streak: int = Field(3, ge=1, le=50)
    #: nothing new for this many days: «💤»
    silent_days: float = Field(7, gt=0, le=90)
    list_limit: int = Field(30, ge=5, le=200)


class RoutingConfig(_Strict):
    """Phase 6 (D-47, D-48): copies of published news in routed channels — the ``routes``
    scheduler step."""

    enabled: bool = True
    #: only news published in the last this many hours gets a copy (a new rule or a rule change
    #: never floods a channel with old news); an item that becomes breaking later in this
    #: window gets its copy then
    window_hours: float = Field(24, gt=0, le=168)
    #: candidates read per route and tick, copies made or sent per tick (each translation is
    #: a few AI calls)
    candidates_per_route: int = Field(200, ge=10, le=2000)
    per_tick: int = Field(5, ge=1, le=100)
    #: a copy that cannot be made (no AI, Telegram refused) is tried this many times, this
    #: many minutes apart, then skipped / failed (the admins are told)
    max_attempts: int = Field(5, ge=1, le=50)
    retry_minutes: float = Field(10, gt=0, le=1440)
    #: sent copies follow their news this long: withdrawals, edits, «📌», «🚨», notes
    #: (deleting is possible for 48 hours only — after that a withdrawal note)
    sync_hours: float = Field(48, gt=0, le=168)
    sync_per_tick: int = Field(50, ge=1, le=1000)
    list_limit: int = Field(30, ge=5, le=200)


class DashboardConfig(_Strict):
    """Phase 6 (D-49): the read-only web dashboard (needs WANGER_RAPNEWS_DASHBOARD_TOKEN)."""

    enabled: bool = True
    session_hours: float = Field(12, gt=0, le=168)
    #: this many failed logins from one address in ``lockout_minutes``: 429 until it ends
    max_failures: int = Field(5, ge=1, le=100)
    lockout_minutes: float = Field(15, gt=0, le=1440)
    #: the session cookie is Secure (HTTPS, or http://localhost through an SSH tunnel)
    secure_cookie: bool = True
    page_size: int = Field(50, ge=10, le=500)


class MotherConfig(_Strict):
    """Phase 6 (D-50): events for the Wanger ecosystem's mother bot (needs
    WANGER_RAPNEWS_MOTHER_URL and WANGER_RAPNEWS_MOTHER_SECRET)."""

    batch_size: int = Field(50, ge=1, le=500)
    #: rows younger than this wait (a send may still be in flight)
    settle_seconds: float = Field(120, ge=0, le=3600)
    timeout_seconds: float = Field(10, gt=0, le=60)
    #: after a failed delivery: wait this long, doubled each time up to the maximum
    backoff_seconds: float = Field(60, gt=0, le=3600)
    max_backoff_seconds: float = Field(3600, gt=0, le=86400)


class PipelineConfig(_Strict):
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    albums: AlbumConfig = Field(default_factory=AlbumConfig)
    dedup: DedupConfig = Field(default_factory=DedupConfig)
    publish: PublishConfig = Field(default_factory=PublishConfig)
    review: ReviewConfig = Field(default_factory=ReviewConfig)
    worker: WorkerConfig = Field(default_factory=WorkerConfig)
    locks: LocksConfig = Field(default_factory=LocksConfig)
    retention: RetentionConfig = Field(default_factory=RetentionConfig)
    notices: NoticesConfig = Field(default_factory=NoticesConfig)
    ai: AIConfig = Field(default_factory=AIConfig)
    defaults: DefaultsConfig = Field(default_factory=DefaultsConfig)
    templates: TemplatesConfig = Field(default_factory=TemplatesConfig)
    sources: SourcesConfig = Field(default_factory=SourcesConfig)
    articles: ArticlesConfig = Field(default_factory=ArticlesConfig)
    relevance: RelevanceConfig = Field(default_factory=RelevanceConfig)
    intelligence: IntelligenceConfig = Field(default_factory=IntelligenceConfig)
    # ---- Phase 4 (spec §11): rap-specific
    importance: ImportanceConfig = Field(default_factory=ImportanceConfig)
    breaking: BreakingConfig = Field(default_factory=BreakingConfig)
    trending: TrendingConfig = Field(default_factory=TrendingConfig)
    releases: ReleasesConfig = Field(default_factory=ReleasesConfig)
    disses: DissesConfig = Field(default_factory=DissesConfig)
    # ---- Phase 5 (spec §11): review, corrections, reports
    corrections: CorrectionsConfig = Field(default_factory=CorrectionsConfig)
    daily: DailyConfig = Field(default_factory=DailyConfig)
    weekly: WeeklyConfig = Field(default_factory=WeeklyConfig)
    analytics: AnalyticsConfig = Field(default_factory=AnalyticsConfig)
    source_health: SourceHealthConfig = Field(default_factory=SourceHealthConfig)
    # ---- Phase 6 (spec §11): routed channels, the dashboard, the mother bot
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    dashboard: DashboardConfig = Field(default_factory=DashboardConfig)
    mother: MotherConfig = Field(default_factory=MotherConfig)


class SensitiveTopic(_Strict):
    """A topic that always needs a human (golden rule 8). ``keywords``: a word, a word prefix
    (``دستگیر*``) or a phrase (``ضرب و شتم``), matched on normalized text."""

    label_fa: str
    keywords: list[str] = Field(min_length=1)


class ClassificationConfig(_Strict):
    sensitive: dict[str, SensitiveTopic] = Field(default_factory=dict)
    rumor: list[str] = Field(default_factory=list)
    hedge: list[str] = Field(default_factory=list)
    #: D-57: a work still to come («به‌زودی», soon, скоро): a release quote with one of these
    #: never makes the work «released» (nor a release claim «happened»)
    upcoming: list[str] = Field(default_factory=list)
    categories: dict[Category, list[str]] = Field(default_factory=dict)
    #: rap / hip-hop words in every language (the TOPIC signal of the relevance filter,
    #: D-19); the scene words (context, artists) are in config/languages.yaml (D-26)
    relevance: list[str] = Field(default_factory=list)


# ------------------------------------------------------------------ Phase 2: languages (D-26)

#: a language code (ISO 639-1, or 639-2 when there is none)
LANGUAGE_CODE = re.compile(r"^[a-z]{2,3}$")
#: the Persian pack when ``config/languages.yaml`` is missing (Phase 1 behaviour)
PERSIAN_CONTEXT = ["ایران*", "فارسی", "پارسی", "تهران*", "iran*", "persian*", "farsi", "tehran*"]


class LanguagePack(_Strict):
    """One destination language (docs/DECISIONS.md D-26): the rap scene a destination channel
    follows AND the language it writes in — ``fa``: Persian rap, in Persian; ``ru``: Russian
    rap, in Russian. Every source feeds the channel of its scene. The admins' texts stay
    Persian: only what reaches a channel uses its pack. Its templates are
    ``<kind>.<code>.html.j2`` (pipeline.yaml ``templates`` for the default language)."""

    #: the language's name in the admins' (Persian) texts
    name_fa: str = Field(min_length=1, max_length=40)
    #: what the AI is told to write in, for example "Russian (русский)"
    ai_name: str = Field(min_length=2, max_length=60)
    #: the AI's relevance question: which rap this channel is about (in English)
    scene: str = Field(min_length=10, max_length=400)
    #: golden rule 3 in this language: the mark right after a translated quote
    quote_mark: str = Field(min_length=3, max_length=60)
    #: the «📌» status line in this language: one label for every verification value
    status: dict[Verification, str]
    #: the CTA of a new channel of this language; None → defaults.destination.cta_text
    cta_text: str | None = Field(None, min_length=1, max_length=200)
    #: /test: the test message, and the name of the made-up source under it
    test_message: str = Field(min_length=1, max_length=300)
    test_source: str = Field(min_length=1, max_length=64)
    #: the scene's CONTEXT words for the relevance filter (D-19): a text about rap is about
    #: this scene only with one of these or an artist — or when it is written in this language
    context: list[str] = Field(default_factory=list)
    #: stage names in any script; a match counts as topic AND context. Empty until the owner
    #: fills it: a common word as a name would let unrelated news through
    artists: list[str] = Field(default_factory=list)
    # ---- Phase 5 (D-43, D-44)
    #: the daily brief's title
    daily_title: str = Field("🎤 Wanger Rap Daily", min_length=3, max_length=80)
    #: the channel's time zone: the daily brief goes out at daily.time there
    timezone: str = "UTC"
    #: the brief's date: "jalali" (the Persian calendar, Persian digits) or "gregorian"
    calendar: Literal["jalali", "gregorian"] = "gregorian"
    #: the twelve month names of a gregorian date (none: 2026-12-23)
    months: list[str] = Field(default_factory=list)
    #: /correct <id> delete, when Telegram no longer deletes the message: the note's text
    withdrawn: str | None = Field(None, min_length=3, max_length=300)

    @field_validator("timezone")
    @classmethod
    def _zone(cls, value: str) -> str:
        return time_zone(value, "languages: timezone")

    @field_validator("months")
    @classmethod
    def _twelve(cls, value: list[str]) -> list[str]:
        if value and (len(value) != 12 or any(not m.strip() or len(m) > 30 for m in value)):
            raise ValueError("languages: months needs all twelve names (1–30 characters)")
        return value

    @field_validator("status")
    @classmethod
    def _every_status(cls, value: dict[Verification, str]) -> dict[Verification, str]:
        missing = [v.value for v in Verification if v not in value]
        if missing:
            raise ValueError(f"status labels missing for: {', '.join(missing)}")
        for label in value.values():
            if not label.strip() or len(label) > 40:
                raise ValueError("a status label must be 1–40 characters")
        return value


def persian_pack() -> LanguagePack:
    return LanguagePack(
        name_fa="فارسی",
        ai_name="Persian (فارسی)",
        scene=(
            "PERSIAN rap / hip-hop: Persian-speaking (Iranian, Afghan, Tajik or diaspora) "
            "artists, their works, events, labels or scene"
        ),
        quote_mark="ترجمهٔ نقل‌قول اصلی",
        status={v: v.label_fa for v in Verification},
        test_message="🧪 پیام آزمایشی ربات اخبار رپ فارسی — این یک خبر واقعی نیست.",
        test_source="کانال منبع (آزمایشی)",
        context=list(PERSIAN_CONTEXT),
        daily_title="🎤 Wanger Persian Rap Daily",
        timezone="Asia/Tehran",
        calendar="jalali",
        withdrawn="این خبر از سوی کانال پس گرفته شد.",
    )


class LanguagesConfig(_Strict):
    """``config/languages.yaml`` (D-26): the languages a destination channel can have. One
    channel per language is active at a time (``/setdestination @channel ru``)."""

    default: str = "fa"
    languages: dict[str, LanguagePack] = Field(default_factory=lambda: {"fa": persian_pack()})

    @model_validator(mode="after")
    def _known_default(self) -> LanguagesConfig:
        for code in self.languages:
            if not LANGUAGE_CODE.match(code):
                raise ValueError(f"languages: {code!r} is not a language code like fa or ru")
        if self.default not in self.languages:
            raise ValueError(f"languages.default {self.default!r} has no entry in languages")
        return self

    @property
    def codes(self) -> list[str]:
        return list(self.languages)

    def code(self, value: str | None) -> str:
        """A configured code: an unknown or missing one is the default language."""
        return value if value in self.languages else self.default

    def pack(self, value: str | None) -> LanguagePack:
        return self.languages[self.code(value)]

    def describe(self, value: str | None) -> str:
        """«روسی (ru)» for the admins."""
        code = self.code(value)
        return f"{self.languages[code].name_fa} ({code})"


class Term(_Strict):
    """One entry of the terminology dictionary (spec §11): the source term and its Persian."""

    term: str = Field(min_length=1, max_length=100)
    fa: str = Field(min_length=1, max_length=100)
    note: str | None = Field(None, max_length=300)


class LanguageTerm(_Strict):
    """D-62: one entry of another output language's dictionary: the source term and its form
    in that language."""

    term: str = Field(min_length=1, max_length=100)
    form: str = Field(min_length=1, max_length=100)
    note: str | None = Field(None, max_length=300)


#: the language of ``TerminologyConfig.terms`` (the Persian dictionary came first, D-23)
TERMS_LANGUAGE = "fa"


class TerminologyConfig(_Strict):
    """``config/terminology.yaml``: the defaults; admins add, change or switch off terms with
    /addterm and /removeterm (stored in the ``terminology`` table, which wins; D-23)."""

    terms: list[Term] = Field(default_factory=list)
    #: D-62: the other output languages' dictionaries (language code → terms); the Persian one
    #: is ``terms``. A code must be in languages.yaml.
    languages: dict[str, list[LanguageTerm]] = Field(default_factory=dict)


class AppConfig(_Strict):
    pipeline: PipelineConfig = Field(default_factory=PipelineConfig)
    classification: ClassificationConfig = Field(default_factory=ClassificationConfig)
    terminology: TerminologyConfig = Field(default_factory=TerminologyConfig)
    languages: LanguagesConfig = Field(default_factory=LanguagesConfig)

    @model_validator(mode="after")
    def _term_languages(self) -> AppConfig:
        """D-62: a dictionary is for a configured output language; the Persian one is
        ``terminology.terms``."""
        codes = set(self.terminology.languages)
        if TERMS_LANGUAGE in codes:
            raise ValueError(
                f"terminology.languages: the {TERMS_LANGUAGE} terms belong in terminology.terms"
            )
        unknown = sorted(codes - set(self.languages.codes))
        if unknown:
            raise ValueError("terminology.languages: not in languages.yaml: " + ", ".join(unknown))
        return self
