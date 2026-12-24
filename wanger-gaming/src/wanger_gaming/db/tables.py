"""All tables. ALL state lives here (GitHub Actions runs are stateless).

Phase 1: sources, source_health, channels, articles, published_posts, processing_jobs,
system_logs, settings. Phase 2: base_texts, translations, deliveries, name_glossary, ai_runs,
review_requests, telegram_updates. The taxonomy (platforms, publishers, series) is config, not a
table (ADR-003). Phase 3: stories, claims, claim_evidence, release_statements.
Phase 4: offers (free games), calendar_entries (upcoming releases).
Phase 5: articles.breaking_at.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from wanger_gaming.db.base import Base, BigId, JSONType

_now = sa.text("CURRENT_TIMESTAMP")


class Source(Base):
    __tablename__ = "sources"
    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    name: Mapped[str] = mapped_column(sa.String(120))
    domain: Mapped[str | None] = mapped_column(sa.String(255))
    country: Mapped[str | None] = mapped_column(sa.String(3))
    language: Mapped[str] = mapped_column(sa.String(8))
    scope: Mapped[str] = mapped_column(sa.String(16))
    owner_group: Mapped[str | None] = mapped_column(sa.String(48))
    source_type: Mapped[str] = mapped_column(sa.String(32))
    transport: Mapped[str] = mapped_column(sa.String(16))
    #: set by a human only (sources.yaml); never changed by the system or the AI
    reliability_score: Mapped[int] = mapped_column(sa.Integer)
    active: Mapped[bool] = mapped_column(sa.Boolean)
    inactive_reason: Mapped[str | None] = mapped_column(sa.Text)
    rss_url: Mapped[str | None] = mapped_column(sa.Text)
    api_config: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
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
    """A target channel: one per language (Phase 2), all equal. Phase 1: the test channel only."""

    __tablename__ = "channels"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    #: "-100…", "@name", or "preview" for the dry-run channel
    telegram_chat_id: Mapped[str] = mapped_column(sa.String(64), unique=True)
    name: Mapped[str] = mapped_column(sa.String(120))
    role: Mapped[str] = mapped_column(sa.String(16))  # test | language | preview
    active: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.true())
    #: the language of a language channel; NULL for the test and preview channels (all languages)
    language: Mapped[str | None] = mapped_column(sa.String(8))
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
    country: Mapped[str | None] = mapped_column(sa.String(3))
    # ids of config/gaming.yaml found by the rules
    platforms: Mapped[list[str]] = mapped_column(JSONType, default=list)
    publishers: Mapped[list[str]] = mapped_column(JSONType, default=list)
    franchises: Mapped[list[str]] = mapped_column(JSONType, default=list)
    event_type: Mapped[str] = mapped_column(sa.String(32), index=True, server_default="other")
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
    # Phase 2: the current English base text, scores, review
    base_text_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    #: official | report | rumor: the status line, the same in every language
    certainty: Mapped[str | None] = mapped_column(sa.String(16))
    importance_score: Mapped[int | None] = mapped_column(sa.Integer)
    confidence_score: Mapped[int | None] = mapped_column(sa.Integer)
    scores: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    review_reason: Mapped[str | None] = mapped_column(sa.String(300))
    approved_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    approved_at: Mapped[datetime | None] = mapped_column()
    # Phase 3
    story_id: Mapped[int | None] = mapped_column(sa.BigInteger, index=True)
    #: lead | support | update | contradiction
    story_role: Mapped[str | None] = mapped_column(sa.String(16))
    #: Phase 5: when it was marked as breaking news
    breaking_at: Mapped[datetime | None] = mapped_column(index=True)
    created_at: Mapped[datetime] = mapped_column(server_default=_now)
    updated_at: Mapped[datetime] = mapped_column(server_default=_now)


class PublishedPost(Base):
    """One row per (article, channel, language): the unique keys make a double post impossible.

    The language is part of the key because in ``test`` mode every language of one item goes to
    the same test channel (ADR-005).
    """

    __tablename__ = "published_posts"
    __table_args__ = (
        sa.UniqueConstraint("article_id", "channel_id", "language"),
        sa.Index("ix_published_posts_status_claimed_at", "status", "claimed_at"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    idempotency_key: Mapped[str] = mapped_column(sa.String(200), unique=True)
    article_id: Mapped[int | None] = mapped_column(sa.BigInteger, sa.ForeignKey("articles.id"))
    channel_id: Mapped[int] = mapped_column(sa.BigInteger, sa.ForeignKey("channels.id"))
    #: the language of the text that was sent; "orig" = the source's own title (Phase 1)
    language: Mapped[str] = mapped_column(sa.String(8))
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


class BaseTextRow(Base):
    """The English base text every language is made from. An edit is a new row, never an update:
    its translations belong to it, so an edited text can never go out with old translations."""

    __tablename__ = "base_texts"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    article_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("articles.id", ondelete="CASCADE"), index=True
    )
    origin: Mapped[str] = mapped_column(sa.String(16))  # ai | rewrite | human
    prompt_version: Mapped[str] = mapped_column(sa.String(64))
    model: Mapped[str | None] = mapped_column(sa.String(64))
    title: Mapped[str] = mapped_column(sa.Text)
    summary: Mapped[str] = mapped_column(sa.Text)
    platforms: Mapped[list[str]] = mapped_column(JSONType, default=list)
    release: Mapped[dict[str, Any] | None] = mapped_column(JSONType)  # year, month, day, quarter
    game: Mapped[str | None] = mapped_column(sa.String(200), index=True)
    names: Mapped[list[str]] = mapped_column(JSONType, default=list)  # kept in every language
    draft: Mapped[dict[str, Any] | None] = mapped_column(JSONType)  # claims, quotes, evidence
    guard: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    created_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    created_at: Mapped[datetime] = mapped_column()


class Translation(Base):
    """One text per (base text, language, prompt version): made once, then only read."""

    __tablename__ = "translations"
    __table_args__ = (sa.UniqueConstraint("base_text_id", "language", "prompt_version"),)
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    base_text_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("base_texts.id", ondelete="CASCADE")
    )
    language: Mapped[str] = mapped_column(sa.String(8))
    prompt_version: Mapped[str] = mapped_column(sa.String(64))
    model: Mapped[str | None] = mapped_column(sa.String(64))
    title: Mapped[str] = mapped_column(sa.Text)
    summary: Mapped[str] = mapped_column(sa.Text)
    status: Mapped[str] = mapped_column(sa.String(16))  # unchecked | ok | rejected
    reason: Mapped[str | None] = mapped_column(sa.String(300))
    created_at: Mapped[datetime] = mapped_column()


class Delivery(Base):
    """The queue of one language: one row per (article, language). No language waits for another."""

    __tablename__ = "deliveries"
    __table_args__ = (
        sa.UniqueConstraint("article_id", "language"),
        sa.Index("ix_deliveries_status_language_priority", "status", "language", "priority"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    article_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("articles.id", ondelete="CASCADE")
    )
    language: Mapped[str] = mapped_column(sa.String(8))
    base_text_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("base_texts.id", ondelete="CASCADE")
    )
    status: Mapped[str] = mapped_column(sa.String(16))
    priority: Mapped[int] = mapped_column(sa.Integer, server_default="50")
    attempts: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    available_at: Mapped[datetime] = mapped_column()
    reason: Mapped[str | None] = mapped_column(sa.String(300))
    created_at: Mapped[datetime] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column()


class NameGlossary(Base):
    """Official local names. Only a human verifies one; an unverified name is never used."""

    __tablename__ = "name_glossary"
    __table_args__ = (sa.UniqueConstraint("key", "language"),)
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(sa.String(200))  # the normalized official name
    name: Mapped[str] = mapped_column(sa.String(200))
    kind: Mapped[str] = mapped_column(sa.String(16))
    aliases: Mapped[list[str]] = mapped_column(JSONType, default=list)
    language: Mapped[str] = mapped_column(sa.String(8))
    local_name: Mapped[str] = mapped_column(sa.String(200))
    verified: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    verified_by: Mapped[int | None] = mapped_column(sa.BigInteger)  # set: the file cannot undo it
    created_at: Mapped[datetime] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column()


class AIRun(Base):
    """Every AI request: items, model, prompt version, tokens, estimated cost, result."""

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


class ReviewRequest(Base):
    """A review card (or an edit prompt) sent to an admin's private chat."""

    __tablename__ = "review_requests"
    __table_args__ = (sa.Index("ix_review_requests_status_kind", "status", "kind"),)
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    article_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("articles.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(sa.String(16))  # card | edit_prompt
    chat_id: Mapped[int] = mapped_column(sa.BigInteger)  # the admin
    message_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    status: Mapped[str] = mapped_column(sa.String(16))  # open | closed
    outcome: Mapped[str | None] = mapped_column(sa.String(32))
    closed_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    created_at: Mapped[datetime] = mapped_column()
    closed_at: Mapped[datetime | None] = mapped_column()


class TelegramUpdate(Base):
    """Inbox of getUpdates; stored before the offset is confirmed to Telegram. The content of a
    message is kept only when an admin sent it."""

    __tablename__ = "telegram_updates"
    update_id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True, autoincrement=False)
    kind: Mapped[str] = mapped_column(sa.String(24))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONType)
    received_at: Mapped[datetime] = mapped_column()
    processed_at: Mapped[datetime | None] = mapped_column(index=True)
    outcome: Mapped[str | None] = mapped_column(sa.String(64))


# ------------------------------------------------------------------------------ Phase 3


class Story(Base):
    """One event, reported by one or more outlets."""

    __tablename__ = "stories"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(sa.Text)
    game: Mapped[str | None] = mapped_column(sa.String(200))
    game_key: Mapped[str] = mapped_column(sa.String(200), index=True, server_default="")
    lead_article_id: Mapped[int] = mapped_column(sa.BigInteger)
    independent_sources: Mapped[int] = mapped_column(sa.Integer, server_default="1")
    #: an official source reports it, and not as a rumour
    confirmed: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    #: one entry per report: source, role, what it states, its English text
    reports: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    contradictions: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    first_at: Mapped[datetime] = mapped_column()
    last_at: Mapped[datetime] = mapped_column(index=True)
    #: the retention emptied its texts: no report can join any more
    archived: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())


class StoryClaim(Base):
    """A checked statement of a report, and how many independent origins support it."""

    __tablename__ = "claims"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    story_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("stories.id", ondelete="CASCADE"), index=True
    )
    article_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("articles.id", ondelete="CASCADE"), index=True
    )
    text: Mapped[str] = mapped_column(sa.Text)
    status: Mapped[str] = mapped_column(sa.String(16))  # reported | confirmed | denied | unverified
    origins: Mapped[int] = mapped_column(sa.Integer, server_default="1")
    created_at: Mapped[datetime] = mapped_column(index=True)
    updated_at: Mapped[datetime] = mapped_column()


class ClaimEvidence(Base):
    __tablename__ = "claim_evidence"
    __table_args__ = (sa.UniqueConstraint("claim_id", "article_id"),)
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    claim_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("claims.id", ondelete="CASCADE")
    )
    article_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("articles.id", ondelete="CASCADE"), index=True
    )
    stance: Mapped[str] = mapped_column(sa.String(16))  # supports | denies
    excerpt: Mapped[str] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column()


class ReleaseStatement(Base):
    """What one approved item says about a game's release. The history is computed from these."""

    __tablename__ = "release_statements"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    article_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("articles.id", ondelete="CASCADE"), unique=True
    )
    game: Mapped[str] = mapped_column(sa.String(200))
    game_key: Mapped[str] = mapped_column(sa.String(200), index=True)
    event: Mapped[str] = mapped_column(sa.String(32))
    release: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    platforms: Mapped[list[str]] = mapped_column(JSONType, default=list)
    source_name: Mapped[str] = mapped_column(sa.String(120))
    disputed: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    stated_at: Mapped[datetime] = mapped_column(index=True)


# ------------------------------------------------------------------------------ Phase 4


class OfferRow(Base):
    """A free game of the giveaways API, for /free. Its news is an article like any other."""

    __tablename__ = "offers"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    external_id: Mapped[str] = mapped_column(sa.String(64), unique=True)
    game: Mapped[str] = mapped_column(sa.String(300))
    store: Mapped[str] = mapped_column(sa.String(64))
    worth: Mapped[str] = mapped_column(sa.String(32), server_default="")
    url: Mapped[str] = mapped_column(sa.Text)
    starts_at: Mapped[datetime] = mapped_column()
    ends_at: Mapped[datetime] = mapped_column(index=True)
    seen_at: Mapped[datetime] = mapped_column()


class CalendarRow(Base):
    """An upcoming release as IGDB states it; replaced as a whole at every refresh."""

    __tablename__ = "calendar_entries"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    game: Mapped[str] = mapped_column(sa.String(200))
    game_key: Mapped[str] = mapped_column(sa.String(200), index=True)
    platforms: Mapped[list[str]] = mapped_column(JSONType, default=list)
    release: Mapped[dict[str, Any]] = mapped_column(JSONType)
    #: "2027-02-18" when the exact day is known
    day: Mapped[str | None] = mapped_column(sa.String(10), index=True)
    hypes: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    url: Mapped[str] = mapped_column(sa.Text)
    updated_at: Mapped[datetime] = mapped_column()
