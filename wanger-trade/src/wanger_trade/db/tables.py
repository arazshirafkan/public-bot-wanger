"""The tables. ALL state lives here (GitHub Actions runs are stateless).

Phase 1 (migration 0001): markets, assets, sources, source_health, channels, articles,
published_posts, processing_jobs, system_logs, settings.
Phase 2 (0002): ai_runs, summaries, review_requests, name_glossary, telegram_updates and the
summary, score and review columns of ``articles``.
Phase 3 (0003): story_clusters, claims, evidence and ``articles.story_id`` / ``story_role``.
Phase 4 (0004): calendar_events; translations are rows of ``summaries``.
Phase 5 (0005): trending_topics.
Later phases add their own (PLAN.md); nothing is created before it is used.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from wanger_trade.db.base import Base, BigId, JSONType

_now = sa.text("CURRENT_TIMESTAMP")


class Market(Base):
    """The market taxonomy: a mirror of config/markets.yaml."""

    __tablename__ = "markets"
    id: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    name_en: Mapped[str] = mapped_column(sa.String(80))
    name_fa: Mapped[str] = mapped_column(sa.String(80))
    hashtag: Mapped[str] = mapped_column(sa.String(64))
    icon: Mapped[str] = mapped_column(sa.String(8))
    active: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.true())
    weight: Mapped[int] = mapped_column(sa.Integer, server_default="50")
    created_at: Mapped[datetime] = mapped_column(server_default=_now)
    updated_at: Mapped[datetime] = mapped_column(server_default=_now)


class Asset(Base):
    __tablename__ = "assets"
    symbol: Mapped[str] = mapped_column(sa.String(16), primary_key=True)
    market: Mapped[str] = mapped_column(sa.String(32), sa.ForeignKey("markets.id"), index=True)
    name_en: Mapped[str] = mapped_column(sa.String(80))
    name_fa: Mapped[str] = mapped_column(sa.String(80))
    hashtag: Mapped[str] = mapped_column(sa.String(64))
    ambiguous: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    active: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.true())
    created_at: Mapped[datetime] = mapped_column(server_default=_now)
    updated_at: Mapped[datetime] = mapped_column(server_default=_now)


class Source(Base):
    __tablename__ = "sources"
    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    name: Mapped[str] = mapped_column(sa.String(120))
    domain: Mapped[str | None] = mapped_column(sa.String(255))
    country: Mapped[str | None] = mapped_column(sa.String(3))
    language: Mapped[str] = mapped_column(sa.String(8))
    market: Mapped[str | None] = mapped_column(sa.String(32))
    owner_group: Mapped[str] = mapped_column(sa.String(48))
    source_type: Mapped[str] = mapped_column(sa.String(32))
    transport: Mapped[str] = mapped_column(sa.String(16))
    #: set by a human only (sources.yaml); never changed by the system or the AI
    reliability_score: Mapped[int] = mapped_column(sa.Integer)
    active: Mapped[bool] = mapped_column(sa.Boolean)
    inactive_reason: Mapped[str | None] = mapped_column(sa.Text)
    rss_url: Mapped[str | None] = mapped_column(sa.Text)
    rate_limit: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    priority: Mapped[int] = mapped_column(sa.Integer)
    in_config: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.true())
    config_hash: Mapped[str] = mapped_column(sa.String(64))
    created_at: Mapped[datetime] = mapped_column(server_default=_now)
    updated_at: Mapped[datetime] = mapped_column(server_default=_now)


class SourceHealth(Base):
    __tablename__ = "source_health"
    source_id: Mapped[str] = mapped_column(
        sa.String(64), sa.ForeignKey("sources.id", ondelete="CASCADE"), primary_key=True
    )
    state: Mapped[str] = mapped_column(sa.String(16), server_default="closed")
    consecutive_failures: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    total_failures: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    total_successes: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    cooldown_minutes: Mapped[int | None] = mapped_column(sa.Integer)
    opened_until: Mapped[datetime | None] = mapped_column()
    last_attempt_at: Mapped[datetime | None] = mapped_column()
    last_success_at: Mapped[datetime | None] = mapped_column()
    last_error: Mapped[str | None] = mapped_column(sa.Text)
    last_error_at: Mapped[datetime | None] = mapped_column()
    last_item_count: Mapped[int | None] = mapped_column(sa.Integer)
    last_new_count: Mapped[int | None] = mapped_column(sa.Integer)
    etag: Mapped[str | None] = mapped_column(sa.String(512))
    last_modified: Mapped[str | None] = mapped_column(sa.String(128))
    robots_allowed: Mapped[bool | None] = mapped_column(sa.Boolean)
    robots_reason: Mapped[str | None] = mapped_column(sa.String(200))
    robots_checked_at: Mapped[datetime | None] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column(server_default=_now)


class Channel(Base):
    """A target channel."""

    __tablename__ = "channels"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    #: "-100…", "@name", or "preview" for the dry-run channel
    telegram_chat_id: Mapped[str] = mapped_column(sa.String(64), unique=True)
    name: Mapped[str] = mapped_column(sa.String(120))
    role: Mapped[str] = mapped_column(sa.String(16))  # test | main | preview
    active: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.true())
    language: Mapped[str] = mapped_column(sa.String(8), server_default="fa")
    created_at: Mapped[datetime] = mapped_column(server_default=_now)
    updated_at: Mapped[datetime] = mapped_column(server_default=_now)


class Article(Base):
    __tablename__ = "articles"
    __table_args__ = (
        sa.UniqueConstraint("source_id", "external_id"),
        sa.Index("ix_articles_status_effective_at", "status", "effective_at"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    source_id: Mapped[str] = mapped_column(sa.String(64), sa.ForeignKey("sources.id"))
    transport: Mapped[str] = mapped_column(sa.String(16))
    external_id: Mapped[str] = mapped_column(sa.String(512))
    url: Mapped[str] = mapped_column(sa.Text)
    canonical_url: Mapped[str] = mapped_column(sa.Text)
    url_key: Mapped[str] = mapped_column(sa.Text, index=True)  # canonical URL without scheme
    title_original: Mapped[str] = mapped_column(sa.Text)
    description_original: Mapped[str] = mapped_column(sa.Text, server_default="")
    content_original: Mapped[str] = mapped_column(sa.Text, server_default="")
    author: Mapped[str | None] = mapped_column(sa.String(200))
    published_at: Mapped[datetime | None] = mapped_column()
    fetched_at: Mapped[datetime] = mapped_column(index=True)
    effective_at: Mapped[datetime] = mapped_column()  # published_at, else fetched_at
    language: Mapped[str] = mapped_column(sa.String(8))
    market: Mapped[str | None] = mapped_column(sa.String(32), index=True)
    assets: Mapped[list[str]] = mapped_column(JSONType, default=list)  # symbols
    event_type: Mapped[str | None] = mapped_column(sa.String(32))
    country: Mapped[str | None] = mapped_column(sa.String(3))
    tags: Mapped[list[str]] = mapped_column(JSONType, default=list)
    image_url: Mapped[str | None] = mapped_column(sa.Text)  # stored, never posted
    hash: Mapped[str | None] = mapped_column(sa.String(80), index=True)  # content hash
    simhash: Mapped[int | None] = mapped_column(sa.BigInteger)
    token_count: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    title_key: Mapped[str] = mapped_column(sa.Text, server_default="")
    classification: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    status: Mapped[str] = mapped_column(sa.String(16))
    status_reason: Mapped[str | None] = mapped_column(sa.String(300))
    duplicate_of_id: Mapped[int | None] = mapped_column(sa.BigInteger, index=True)
    dedup_level: Mapped[str | None] = mapped_column(sa.String(8))
    dedup_score: Mapped[float | None] = mapped_column(sa.Float)
    # ---- Phase 2 (Persian summary, scores, human review)
    summary_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    importance_score: Mapped[int | None] = mapped_column(sa.Integer)
    confidence_score: Mapped[int | None] = mapped_column(sa.Integer)
    scores: Mapped[dict[str, Any] | None] = mapped_column(JSONType)  # both breakdowns
    review_reason: Mapped[str | None] = mapped_column(sa.String(300))
    ai_attempts: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    approved_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    approved_at: Mapped[datetime | None] = mapped_column()
    # ---- Phase 3 (stories)
    story_id: Mapped[int | None] = mapped_column(sa.BigInteger, index=True)
    story_role: Mapped[str | None] = mapped_column(sa.String(16))
    created_at: Mapped[datetime] = mapped_column(server_default=_now)
    updated_at: Mapped[datetime] = mapped_column(server_default=_now)


class PublishedPost(Base):
    """One row per (article, channel): the unique keys make a double post impossible. The posts of
    the extra channels and the daily calendar have no ``article_id``, only their own key."""

    __tablename__ = "published_posts"
    __table_args__ = (
        sa.UniqueConstraint("article_id", "channel_id"),
        sa.Index("ix_published_posts_status_claimed_at", "status", "claimed_at"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    idempotency_key: Mapped[str] = mapped_column(sa.String(200), unique=True)
    article_id: Mapped[int | None] = mapped_column(sa.BigInteger, sa.ForeignKey("articles.id"))
    channel_id: Mapped[int] = mapped_column(sa.BigInteger, sa.ForeignKey("channels.id"))
    status: Mapped[str] = mapped_column(sa.String(16))
    message_ids: Mapped[list[int]] = mapped_column(JSONType, default=list)
    text: Mapped[str | None] = mapped_column(sa.Text)
    attempts: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    error: Mapped[str | None] = mapped_column(sa.Text)
    claimed_by: Mapped[str | None] = mapped_column(sa.String(64))
    claimed_at: Mapped[datetime | None] = mapped_column()
    sent_at: Mapped[datetime | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(server_default=_now)
    updated_at: Mapped[datetime] = mapped_column(server_default=_now)


class ProcessingJob(Base):
    """The job queue (PostgreSQL, ``FOR UPDATE SKIP LOCKED``) and per-stage history.

    One row per (article, stage). ``pending`` jobs are claimed by setting ``running`` with a
    lease (``locked_until``); a crashed worker's lease expires and the job is claimable again.
    """

    __tablename__ = "processing_jobs"
    __table_args__ = (
        sa.UniqueConstraint("article_id", "stage"),
        sa.Index("ix_processing_jobs_stage_status_available_at", "stage", "status", "available_at"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    article_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("articles.id", ondelete="CASCADE")
    )
    stage: Mapped[str] = mapped_column(sa.String(16))
    status: Mapped[str] = mapped_column(sa.String(16))
    priority: Mapped[int] = mapped_column(sa.Integer, server_default="50")
    attempts: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    available_at: Mapped[datetime] = mapped_column()
    locked_by: Mapped[str | None] = mapped_column(sa.String(64))
    locked_until: Mapped[datetime | None] = mapped_column()
    run_id: Mapped[str | None] = mapped_column(sa.String(64))
    error: Mapped[str | None] = mapped_column(sa.Text)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    created_at: Mapped[datetime] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column()
    finished_at: Mapped[datetime | None] = mapped_column()


class SystemLog(Base):
    """Warnings, errors and one summary row per run (the JSON log goes to stderr as well)."""

    __tablename__ = "system_logs"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(index=True)
    level: Mapped[str] = mapped_column(sa.String(10))
    event: Mapped[str] = mapped_column(sa.String(100))
    run_id: Mapped[str | None] = mapped_column(sa.String(64))
    context: Mapped[dict[str, Any] | None] = mapped_column(JSONType)


class Setting(Base):
    """Key/value state: the run lease (``lock:<name>``), later the admin's settings."""

    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(sa.String(100), primary_key=True)
    value: Mapped[Any] = mapped_column(JSONType)
    updated_at: Mapped[datetime] = mapped_column(server_default=_now)


# ------------------------------------------------------------------------------ Phase 2


class AIRun(Base):
    """Every AI call: items, model, prompt version, tokens, cost, result, error."""

    __tablename__ = "ai_runs"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    run_id: Mapped[str | None] = mapped_column(sa.String(64), index=True)
    provider: Mapped[str] = mapped_column(sa.String(32))
    model: Mapped[str] = mapped_column(sa.String(64))
    operation: Mapped[str] = mapped_column(sa.String(32))
    prompt_version: Mapped[str] = mapped_column(sa.String(64))
    article_ids: Mapped[list[int]] = mapped_column(JSONType, default=list)
    status: Mapped[str] = mapped_column(sa.String(24))
    started_at: Mapped[datetime] = mapped_column(index=True)
    finished_at: Mapped[datetime | None] = mapped_column()
    input_tokens: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    output_tokens: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    thinking_tokens: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    cost_usd: Mapped[float] = mapped_column(sa.Float, server_default="0")
    error: Mapped[str | None] = mapped_column(sa.Text)
    response_excerpt: Mapped[str | None] = mapped_column(sa.Text)


class Summary(Base):
    """A Persian rendering of an article (AI, rewrite or a human edit) and its guard report.
    This is also the translation: full articles are never translated."""

    __tablename__ = "summaries"
    __table_args__ = (
        sa.Index("ix_summaries_source_hash_prompt_version", "source_hash", "prompt_version"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    article_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("articles.id", ondelete="CASCADE"), index=True
    )
    language: Mapped[str] = mapped_column(sa.String(8))
    origin: Mapped[str] = mapped_column(sa.String(16))  # ai | rewrite | human | translation
    prompt_version: Mapped[str] = mapped_column(sa.String(64))
    model: Mapped[str | None] = mapped_column(sa.String(64))
    source_hash: Mapped[str] = mapped_column(sa.String(80))
    title: Mapped[str] = mapped_column(sa.Text)
    summary: Mapped[str] = mapped_column(sa.Text)
    event_type: Mapped[str | None] = mapped_column(sa.String(32))
    #: the whole validated draft (entities, quotes, claims, causes, figures, importance)
    draft: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    insufficient: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    guard: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    valid: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    created_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    created_at: Mapped[datetime] = mapped_column(server_default=_now)


class ReviewRequest(Base):
    """A review card (or an edit prompt) sent to an admin's private chat."""

    __tablename__ = "review_requests"
    __table_args__ = (sa.Index("ix_review_requests_status_kind", "status", "kind"),)
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    article_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("articles.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(sa.String(16))  # card | edit_prompt
    admin_id: Mapped[int] = mapped_column(sa.BigInteger)
    chat_id: Mapped[int] = mapped_column(sa.BigInteger)
    message_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    status: Mapped[str] = mapped_column(sa.String(16))  # open | closed
    outcome: Mapped[str | None] = mapped_column(sa.String(32))
    closed_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    created_at: Mapped[datetime] = mapped_column()
    closed_at: Mapped[datetime | None] = mapped_column()


class NameGlossary(Base):
    """Persian names and terms. ``verified_by_human`` is set only by an admin; the AI's
    proposals stay unverified. The original spelling is always kept."""

    __tablename__ = "name_glossary"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(sa.String(200), unique=True)  # normalized original
    original_name: Mapped[str] = mapped_column(sa.String(200))
    name_fa: Mapped[str] = mapped_column(sa.String(200))
    kind: Mapped[str] = mapped_column(sa.String(16))
    aliases: Mapped[list[str]] = mapped_column(JSONType, default=list)
    verified_by_human: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    origin: Mapped[str] = mapped_column(sa.String(16))  # config | ai | admin
    verified_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    seen_count: Mapped[int] = mapped_column(sa.Integer, server_default="1")
    first_article_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    created_at: Mapped[datetime] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column()


class TelegramUpdate(Base):
    """Inbox of getUpdates results; stored before the offset is confirmed to Telegram."""

    __tablename__ = "telegram_updates"
    update_id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True, autoincrement=False)
    kind: Mapped[str] = mapped_column(sa.String(24))
    chat_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONType)
    received_at: Mapped[datetime] = mapped_column()
    processed_at: Mapped[datetime | None] = mapped_column(index=True)
    outcome: Mapped[str | None] = mapped_column(sa.String(64))


# ------------------------------------------------------------------------------ Phase 3


class StoryCluster(Base):
    """The reports of one event. ``topic`` is what matching compares (domain.stories.Topic);
    ``reports`` holds one entry per report: source, owner group, role, time and the start of its
    source text, from which figures are read again whenever two reports are compared."""

    __tablename__ = "story_clusters"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(sa.Text)  # Persian, of the lead
    market: Mapped[str | None] = mapped_column(sa.String(32))
    event_type: Mapped[str] = mapped_column(sa.String(32))
    topic: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    reports: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    lead_article_id: Mapped[int] = mapped_column(sa.BigInteger)
    independent_sources: Mapped[int] = mapped_column(sa.Integer, server_default="1")
    official_confirmation: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    contradictions: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    #: why a report of it was held: a later lead of the story is held for the same reasons
    sensitive: Mapped[list[str]] = mapped_column(JSONType, default=list)
    status: Mapped[str] = mapped_column(sa.String(16))  # open | published
    first_seen: Mapped[datetime] = mapped_column()
    last_updated: Mapped[datetime] = mapped_column(index=True)
    published_at: Mapped[datetime | None] = mapped_column()


class Claim(Base):
    """One statement of a story's post: reported / confirmed / denied / unverified."""

    __tablename__ = "claims"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    story_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("story_clusters.id", ondelete="CASCADE"), index=True
    )
    article_id: Mapped[int] = mapped_column(sa.BigInteger)  # the report that made the claim
    text: Mapped[str] = mapped_column(sa.Text)  # Persian, from the checked summary
    evidence: Mapped[str] = mapped_column(sa.Text)  # verbatim source excerpt
    status: Mapped[str] = mapped_column(sa.String(16))
    origins: Mapped[int] = mapped_column(sa.Integer, server_default="1")  # independent sources
    created_at: Mapped[datetime] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column()


class Evidence(Base):
    """A report that supports or denies a claim."""

    __tablename__ = "evidence"
    __table_args__ = (sa.UniqueConstraint("claim_id", "article_id"),)
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    claim_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("claims.id", ondelete="CASCADE"), index=True
    )
    article_id: Mapped[int] = mapped_column(sa.BigInteger)
    source_id: Mapped[str] = mapped_column(sa.String(64))
    owner_group: Mapped[str] = mapped_column(sa.String(48))
    stance: Mapped[str] = mapped_column(sa.String(16))  # supports | denies
    excerpt: Mapped[str] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column()


class CalendarEventRow(Base):
    """An event of an official release schedule (services/calendar.py)."""

    __tablename__ = "calendar_events"
    __table_args__ = (sa.UniqueConstraint("source_id", "name_fa", "day"),)
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    source_id: Mapped[str] = mapped_column(sa.String(32))
    title: Mapped[str] = mapped_column(sa.Text)  # the official name
    name_fa: Mapped[str] = mapped_column(sa.String(200))
    country: Mapped[str] = mapped_column(sa.String(2))
    day: Mapped[date] = mapped_column(sa.Date, index=True)  # in the institution's own zone
    starts_at: Mapped[datetime | None] = mapped_column()  # None: no time announced
    important: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    read_at: Mapped[datetime] = mapped_column()


class TrendingTopic(Base):
    """A detected trend: one row per subject and ``trending.alert_every_hours``."""

    __tablename__ = "trending_topics"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(sa.String(64))  # asset:BTC, institution:fed
    name: Mapped[str] = mapped_column(sa.String(120))
    kind: Mapped[str] = mapped_column(sa.String(16))
    window_minutes: Mapped[int] = mapped_column(sa.Integer)
    count: Mapped[int] = mapped_column(sa.Integer)
    baseline: Mapped[float] = mapped_column(sa.Float)
    ratio: Mapped[float] = mapped_column(sa.Float)
    detected_at: Mapped[datetime] = mapped_column(index=True)
