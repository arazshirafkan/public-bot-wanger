"""The tables. ALL state lives here (GitHub Actions runs are stateless).

Phase 1 (spec B4, migration 0001):

sources, source_health, sports, channels, articles, published_posts, processing_jobs,
system_logs, settings.
Phase 2 (migration 0002): ai_runs, summaries, review_requests, name_glossary, telegram_updates,
and the summary/score/review columns of ``articles``.
Phase 3 (migration 0003): story_clusters, claims, evidence, transfers, injuries, suspensions,
and ``articles.story_id`` / ``story_role``.
Phase 4 (migration 0004): teams, matches, standings (spec C2/C7, from the data provider).
Phase 5 (migration 0005): trending_topics (spec C6/C13).
The tables of later phases are designed in ARCHITECTURE.md and get their own migrations.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from wanger_sports.db.base import Base, BigId, JSONType

_now = sa.text("CURRENT_TIMESTAMP")


class Sport(Base):
    """The sports taxonomy (spec C1): a new sport is a row (+ keywords in sports.yaml)."""

    __tablename__ = "sports"
    id: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    name_en: Mapped[str] = mapped_column(sa.String(80))
    name_fa: Mapped[str] = mapped_column(sa.String(80))
    hashtag: Mapped[str] = mapped_column(sa.String(64))
    parent_id: Mapped[str | None] = mapped_column(sa.String(32))  # e.g. a discipline group
    active: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.true())
    weight: Mapped[int] = mapped_column(sa.Integer, server_default="50")
    competitions: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    created_at: Mapped[datetime] = mapped_column(server_default=_now)
    updated_at: Mapped[datetime] = mapped_column(server_default=_now)


class Source(Base):
    __tablename__ = "sources"
    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    name: Mapped[str] = mapped_column(sa.String(120))
    domain: Mapped[str | None] = mapped_column(sa.String(255))
    country: Mapped[str | None] = mapped_column(sa.String(3))
    language: Mapped[str] = mapped_column(sa.String(8))
    sport: Mapped[str | None] = mapped_column(sa.String(32))
    league: Mapped[str | None] = mapped_column(sa.String(48))
    source_type: Mapped[str] = mapped_column(sa.String(32))
    transport: Mapped[str] = mapped_column(sa.String(16))
    #: set by a human only (sources.yaml); never changed by the system or the AI
    reliability_score: Mapped[int] = mapped_column(sa.Integer)
    active: Mapped[bool] = mapped_column(sa.Boolean)
    inactive_reason: Mapped[str | None] = mapped_column(sa.Text)
    rss_url: Mapped[str | None] = mapped_column(sa.Text)
    api_config: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    scraping_config: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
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
    """A target channel (spec C8). Multi-channel by design; Phase 1 posts to the test one only."""

    __tablename__ = "channels"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    #: "-100…", "@name", or "preview" for the dry-run channel
    telegram_chat_id: Mapped[str] = mapped_column(sa.String(64), unique=True)
    name: Mapped[str] = mapped_column(sa.String(120))
    role: Mapped[str] = mapped_column(sa.String(16))  # test | main | preview
    active: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.true())
    sports: Mapped[list[str]] = mapped_column(JSONType, default=list)  # empty = every sport
    leagues: Mapped[list[str]] = mapped_column(JSONType, default=list)
    categories: Mapped[list[str]] = mapped_column(JSONType, default=list)  # event types
    minimum_importance: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    minimum_confidence: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    auto_publish: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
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
    sport: Mapped[str | None] = mapped_column(sa.String(32), index=True)
    country: Mapped[str | None] = mapped_column(sa.String(3))
    competition: Mapped[str | None] = mapped_column(sa.String(48))
    league: Mapped[str | None] = mapped_column(sa.String(48))
    # filled from Phase 2 (entity extraction with the glossary); NULL in Phase 1
    teams: Mapped[list[Any] | None] = mapped_column(JSONType)
    players: Mapped[list[Any] | None] = mapped_column(JSONType)
    coaches: Mapped[list[Any] | None] = mapped_column(JSONType)
    entities: Mapped[list[Any] | None] = mapped_column(JSONType)
    event_type: Mapped[str | None] = mapped_column(sa.String(32))
    tags: Mapped[list[str]] = mapped_column(JSONType, default=list)
    image_url: Mapped[str | None] = mapped_column(sa.Text)  # stored, never posted in Phase 1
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
    # ---- Phase 2 (AI summary, scores, human review)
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
    story_role: Mapped[str | None] = mapped_column(sa.String(16))  # lead|support|update|…
    created_at: Mapped[datetime] = mapped_column(server_default=_now)
    updated_at: Mapped[datetime] = mapped_column(server_default=_now)


class PublishedPost(Base):
    """One row per (article, channel): the unique keys make a double post impossible."""

    __tablename__ = "published_posts"
    __table_args__ = (
        sa.UniqueConstraint("article_id", "channel_id"),
        sa.Index("ix_published_posts_status_claimed_at", "status", "claimed_at"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    idempotency_key: Mapped[str] = mapped_column(sa.String(200), unique=True)
    article_id: Mapped[int | None] = mapped_column(sa.BigInteger, sa.ForeignKey("articles.id"))
    cluster_id: Mapped[int | None] = mapped_column(sa.BigInteger)  # Phase 3 (story clusters)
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


# ------------------------------------------------------------------------------ Phase 2


class AIRun(Base):
    """Every AI call (spec C5): items, model, prompt version, tokens, cost, result, error."""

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
    This is also the translation: full articles are never translated (spec A5)."""

    __tablename__ = "summaries"
    __table_args__ = (
        sa.Index("ix_summaries_source_hash_prompt_version", "source_hash", "prompt_version"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    article_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("articles.id", ondelete="CASCADE"), index=True
    )
    language: Mapped[str] = mapped_column(sa.String(8))
    origin: Mapped[str] = mapped_column(sa.String(16))  # ai | rewrite | human
    prompt_version: Mapped[str] = mapped_column(sa.String(64))
    model: Mapped[str | None] = mapped_column(sa.String(64))
    source_hash: Mapped[str] = mapped_column(sa.String(80))
    title: Mapped[str] = mapped_column(sa.Text)
    summary: Mapped[str] = mapped_column(sa.Text)
    key_points: Mapped[list[str]] = mapped_column(JSONType, default=list)
    event_type: Mapped[str | None] = mapped_column(sa.String(32))
    #: the whole validated draft (entities, quotes, claims, transfer, injury, importance)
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
    """Persian names (spec C3). ``verified_by_human`` is set only by an admin; the AI's
    proposals stay unverified. The original spelling is always kept."""

    __tablename__ = "name_glossary"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(sa.String(200), unique=True)  # normalized original
    original_name: Mapped[str] = mapped_column(sa.String(200))
    name_fa: Mapped[str] = mapped_column(sa.String(200))
    kind: Mapped[str] = mapped_column(sa.String(16))
    sport: Mapped[str | None] = mapped_column(sa.String(32))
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


class Setting(Base):
    """Key/value state: the run lease (``lock:<name>``), later the admin's settings."""

    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(sa.String(100), primary_key=True)
    value: Mapped[Any] = mapped_column(JSONType)
    updated_at: Mapped[datetime] = mapped_column(server_default=_now)


# ------------------------------------------------------------------------------ Phase 3


class StoryCluster(Base):
    """Spec C2 SportsStoryCluster: the reports of one event. ``reports`` holds one entry per
    article (source, owner group, checkable facts); the articles point back via story_id."""

    __tablename__ = "story_clusters"
    __table_args__ = (sa.Index("ix_story_clusters_status_last_updated", "status", "last_updated"),)
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(sa.Text)
    sport: Mapped[str | None] = mapped_column(sa.String(32))
    competition: Mapped[str | None] = mapped_column(sa.String(48))
    event_type: Mapped[str | None] = mapped_column(sa.String(32))
    family: Mapped[str] = mapped_column(sa.String(32))
    teams: Mapped[list[str]] = mapped_column(JSONType, default=list)
    players: Mapped[list[str]] = mapped_column(JSONType, default=list)
    coaches: Mapped[list[str]] = mapped_column(JSONType, default=list)
    names: Mapped[list[str]] = mapped_column(JSONType, default=list)  # normalized match keys
    words: Mapped[list[str]] = mapped_column(JSONType, default=list)  # title words
    player_key: Mapped[str | None] = mapped_column(sa.String(200), index=True)
    importance_score: Mapped[int | None] = mapped_column(sa.Integer)
    confidence_score: Mapped[int | None] = mapped_column(sa.Integer)
    independent_sources: Mapped[int] = mapped_column(sa.Integer, server_default="1")
    reports: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    lead_article_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    transfer_level: Mapped[str | None] = mapped_column(sa.String(16))
    official_confirmation: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    contradictions: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    timeline: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    breaking: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    status: Mapped[str] = mapped_column(sa.String(16))  # open | published | closed
    first_seen: Mapped[datetime] = mapped_column()
    last_updated: Mapped[datetime] = mapped_column()
    published_at: Mapped[datetime | None] = mapped_column()


class Claim(Base):
    """Spec C6 Claim/Evidence: one important statement of a story and its status
    (reported / confirmed / denied / unverified)."""

    __tablename__ = "claims"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    story_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("story_clusters.id", ondelete="CASCADE"), index=True
    )
    article_id: Mapped[int] = mapped_column(sa.BigInteger)  # the report that made the claim
    text: Mapped[str] = mapped_column(sa.Text)  # Persian (from the checked summary)
    evidence: Mapped[str] = mapped_column(sa.Text)  # verbatim source excerpt
    status: Mapped[str] = mapped_column(sa.String(16))
    confidence: Mapped[int | None] = mapped_column(sa.Integer)
    origins: Mapped[int] = mapped_column(sa.Integer, server_default="1")
    created_at: Mapped[datetime] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column()


class Evidence(Base):
    """A report that supports (or denies) a claim."""

    __tablename__ = "evidence"
    __table_args__ = (sa.UniqueConstraint("claim_id", "article_id"),)
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    claim_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("claims.id", ondelete="CASCADE"), index=True
    )
    article_id: Mapped[int] = mapped_column(sa.BigInteger)
    source_id: Mapped[str] = mapped_column(sa.String(64))
    owner_group: Mapped[str] = mapped_column(sa.String(64))
    stance: Mapped[str] = mapped_column(sa.String(16))  # supports | denies
    excerpt: Mapped[str] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column()


class TransferRecord(Base):
    """Spec C6 transfer record, one per report (a saga = the rows of one player_key)."""

    __tablename__ = "transfers"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    story_id: Mapped[int | None] = mapped_column(sa.BigInteger, index=True)
    article_id: Mapped[int] = mapped_column(sa.BigInteger, unique=True)
    player: Mapped[str] = mapped_column(sa.String(200))
    player_key: Mapped[str] = mapped_column(sa.String(200), index=True)
    current_club: Mapped[str] = mapped_column(sa.String(200), server_default="")
    potential_club: Mapped[str] = mapped_column(sa.String(200), server_default="")
    transfer_type: Mapped[str] = mapped_column(sa.String(32))
    level: Mapped[str] = mapped_column(sa.String(16))  # after domain.transfer.check
    fee: Mapped[str] = mapped_column(sa.String(200), server_default="")  # only if stated
    contract_length: Mapped[str] = mapped_column(sa.String(200), server_default="")
    source_id: Mapped[str] = mapped_column(sa.String(64))
    confidence: Mapped[int | None] = mapped_column(sa.Integer)
    official_confirmation: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    reported_at: Mapped[datetime] = mapped_column(index=True)


class InjuryRecord(Base):
    __tablename__ = "injuries"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    story_id: Mapped[int | None] = mapped_column(sa.BigInteger, index=True)
    article_id: Mapped[int] = mapped_column(sa.BigInteger, unique=True)
    player: Mapped[str] = mapped_column(sa.String(200))
    player_key: Mapped[str] = mapped_column(sa.String(200), index=True)
    injury: Mapped[str] = mapped_column(sa.String(300), server_default="")
    body_part: Mapped[str] = mapped_column(sa.String(100), server_default="")
    severity: Mapped[str] = mapped_column(sa.String(16), server_default="unknown")
    expected_return: Mapped[str] = mapped_column(sa.String(200), server_default="")
    source_id: Mapped[str] = mapped_column(sa.String(64))
    reported_at: Mapped[datetime] = mapped_column(index=True)


class SuspensionRecord(Base):
    __tablename__ = "suspensions"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    story_id: Mapped[int | None] = mapped_column(sa.BigInteger, index=True)
    article_id: Mapped[int] = mapped_column(sa.BigInteger, unique=True)
    person: Mapped[str] = mapped_column(sa.String(200))
    person_key: Mapped[str] = mapped_column(sa.String(200), index=True)
    reason: Mapped[str] = mapped_column(sa.String(32))  # red_card | yellow_cards | …
    length: Mapped[str] = mapped_column(sa.String(200), server_default="")  # only if stated
    source_id: Mapped[str] = mapped_column(sa.String(64))
    reported_at: Mapped[datetime] = mapped_column(index=True)


# ------------------------------------------------------------------------------ Phase 4


class Team(Base):
    """Spec C2 Team, as the data provider names it (``name_fa`` comes from the glossary)."""

    __tablename__ = "teams"
    __table_args__ = (sa.UniqueConstraint("provider", "external_id"),)
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(sa.String(32))
    external_id: Mapped[str] = mapped_column(sa.String(64))
    sport: Mapped[str] = mapped_column(sa.String(32))
    original_name: Mapped[str] = mapped_column(sa.String(200))
    short_name: Mapped[str] = mapped_column(sa.String(120), server_default="")
    tla: Mapped[str] = mapped_column(sa.String(8), server_default="")
    aliases: Mapped[list[str]] = mapped_column(JSONType, default=list)
    updated_at: Mapped[datetime] = mapped_column()


class Match(Base):
    """Spec C2 Match. Scores only as the provider states them (never guessed)."""

    __tablename__ = "matches"
    __table_args__ = (
        sa.UniqueConstraint("provider", "external_id"),
        sa.Index("ix_matches_status_scheduled_at", "status", "scheduled_at"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(sa.String(32))
    external_id: Mapped[str] = mapped_column(sa.String(64))
    sport: Mapped[str] = mapped_column(sa.String(32))
    competition_code: Mapped[str] = mapped_column(sa.String(16))
    competition: Mapped[str | None] = mapped_column(sa.String(48))  # our id (sports.yaml)
    season: Mapped[str] = mapped_column(sa.String(16), server_default="")
    matchday: Mapped[int | None] = mapped_column(sa.Integer)
    stage: Mapped[str] = mapped_column(sa.String(32), server_default="")
    home_team_id: Mapped[str] = mapped_column(sa.String(64))
    away_team_id: Mapped[str] = mapped_column(sa.String(64))
    home_name: Mapped[str] = mapped_column(sa.String(200))
    away_name: Mapped[str] = mapped_column(sa.String(200))
    home_short: Mapped[str] = mapped_column(sa.String(120), server_default="")
    away_short: Mapped[str] = mapped_column(sa.String(120), server_default="")
    scheduled_at: Mapped[datetime] = mapped_column()
    status: Mapped[str] = mapped_column(sa.String(16))
    home_score: Mapped[int | None] = mapped_column(sa.Integer)
    away_score: Mapped[int | None] = mapped_column(sa.Integer)
    winner: Mapped[str | None] = mapped_column(sa.String(8))
    venue: Mapped[str] = mapped_column(sa.String(200), server_default="")
    referee: Mapped[str] = mapped_column(sa.String(200), server_default="")
    finished_seen_at: Mapped[datetime | None] = mapped_column()  # first run that saw it finished
    result_posted_at: Mapped[datetime | None] = mapped_column()
    sources: Mapped[list[str]] = mapped_column(JSONType, default=list)
    updated_at: Mapped[datetime] = mapped_column()


class Standing(Base):
    """The latest table of a competition (one row per competition: a snapshot)."""

    __tablename__ = "standings"
    __table_args__ = (sa.UniqueConstraint("provider", "competition_code"),)
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(sa.String(32))
    competition_code: Mapped[str] = mapped_column(sa.String(16))
    competition: Mapped[str | None] = mapped_column(sa.String(48))
    rows: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    fetched_at: Mapped[datetime] = mapped_column()


# ------------------------------------------------------------------------------ Phase 5


class TrendingTopic(Base):
    """One detection of a trending entity (history is kept: spec C13, nothing deleted)."""

    __tablename__ = "trending_topics"
    __table_args__ = (sa.Index("ix_trending_topics_key_detected_at", "key", "detected_at"),)
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(sa.String(200))
    name: Mapped[str] = mapped_column(sa.String(200))
    kind: Mapped[str] = mapped_column(sa.String(16))
    window_minutes: Mapped[int] = mapped_column(sa.Integer)
    count: Mapped[int] = mapped_column(sa.Integer)
    baseline: Mapped[float] = mapped_column(sa.Float)
    ratio: Mapped[float] = mapped_column(sa.Float)
    detected_at: Mapped[datetime] = mapped_column(index=True)
    alerted_at: Mapped[datetime | None] = mapped_column()


# ------------------------------------------------------------------------------ Phase 6


class SourceReliabilityHistory(Base):
    """Every change of a source's ``reliability_score`` (a human's edit of sources.yaml, seen by
    the seed). The bot only suggests a change (/sources); it never makes one."""

    __tablename__ = "source_reliability_history"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    source_id: Mapped[str] = mapped_column(sa.String(64), index=True)
    old_score: Mapped[int | None] = mapped_column(sa.Integer)
    new_score: Mapped[int] = mapped_column(sa.Integer)
    changed_at: Mapped[datetime] = mapped_column()
