"""Typed configuration. Every threshold and limit lives here (defaults) and in ``config/*.yaml``
(the values in use) — no magic numbers in the code (core rule)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from wanger_rapnews.enums import CaptionOverflow, Category, EditBehavior, EditFallback, Mode


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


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
    """Phase 1: no real provider (``none``): REWRITE / SUMMARIZE / SMART go to a human.
    Tests inject ``FakeAIProvider``. Phase 2 adds providers (docs/DECISIONS.md D-07)."""

    provider: Literal["none"] = "none"
    timeout_seconds: float = Field(30, gt=0)
    max_attempts: int = Field(2, ge=1, le=5)
    max_input_chars: int = Field(6000, ge=500)
    #: SUMMARIZE / SMART: the summary may be at most this share of the source length
    max_summary_ratio: float = Field(0.8, gt=0, le=1)
    #: SMART: a source longer than this is summarized, a shorter one rewritten
    smart_summary_chars: int = Field(700, ge=100)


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


class SensitiveTopic(_Strict):
    """A topic that always needs a human (golden rule 8). ``keywords``: a word, a word prefix
    (``دستگیر*``) or a phrase (``ضرب و شتم``), matched on normalized text."""

    label_fa: str
    keywords: list[str] = Field(min_length=1)


class ClassificationConfig(_Strict):
    sensitive: dict[str, SensitiveTopic] = Field(default_factory=dict)
    rumor: list[str] = Field(default_factory=list)
    hedge: list[str] = Field(default_factory=list)
    categories: dict[Category, list[str]] = Field(default_factory=dict)
    relevance: list[str] = Field(default_factory=list)


class AppConfig(_Strict):
    pipeline: PipelineConfig = Field(default_factory=PipelineConfig)
    classification: ClassificationConfig = Field(default_factory=ClassificationConfig)
