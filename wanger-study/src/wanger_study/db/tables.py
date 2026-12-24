"""All tables. ALL state lives here (GitHub Actions runs are stateless).

taxonomy_terms, sources, source_health, channels, articles, deadlines, published_posts,
processing_jobs, system_logs, settings (Phase 1); ai_runs, summaries, review_requests,
telegram_updates (Phase 2); opportunities (Phase 3); notices (Phase 4); users,
saved_calls, required_channels, broadcasts, broadcast_deliveries (Phase 5). Later phases add
their own tables and columns in their own migrations (PLAN.md), never before they are used.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from wanger_study.core.db_base import Base, BigId, JSONType

_now = sa.text("CURRENT_TIMESTAMP")


class TaxonomyTerm(Base):
    """Countries, study levels, fields of study and categories: a mirror of config/*.yaml."""

    __tablename__ = "taxonomy_terms"
    kind: Mapped[str] = mapped_column(sa.String(16), primary_key=True)
    id: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    name_fa: Mapped[str] = mapped_column(sa.String(80))
    hashtag: Mapped[str | None] = mapped_column(sa.String(64))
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
    default_category: Mapped[str | None] = mapped_column(sa.String(32))
    #: the licence allows quoting the feed's own summary
    excerpt: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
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
    """A target channel; so far only the test one."""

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
    category: Mapped[str | None] = mapped_column(sa.String(32), index=True)
    countries: Mapped[list[str]] = mapped_column(JSONType, default=list)  # ids, "INT" included
    levels: Mapped[list[str]] = mapped_column(JSONType, default=list)
    fields: Mapped[list[str]] = mapped_column(JSONType, default=list)
    #: DeadlineSet.signature: a different value means the source changed the deadline
    deadline_key: Mapped[str] = mapped_column(sa.Text, server_default="")
    tags: Mapped[list[str]] = mapped_column(JSONType, default=list)
    image_url: Mapped[str | None] = mapped_column(sa.Text)  # stored, never posted
    hash: Mapped[str | None] = mapped_column(sa.String(80), index=True)  # content hash
    simhash: Mapped[int | None] = mapped_column(sa.BigInteger)
    token_count: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    title_key: Mapped[str] = mapped_column(sa.Text, server_default="")
    classification: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    status: Mapped[str] = mapped_column(sa.String(16))
    status_reason: Mapped[str | None] = mapped_column(sa.String(300))
    #: the current Persian text; None: the post keeps the source's own words
    summary_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    #: the owner (or an admin) released exactly this version of the item
    approved_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    approved_at: Mapped[datetime | None] = mapped_column()
    opportunity_id: Mapped[int | None] = mapped_column(sa.BigInteger, index=True)
    #: the item whose post this one answers; its own id: a correction of its own post
    reply_to_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    reply_kind: Mapped[str | None] = mapped_column(sa.String(16))
    #: when the source changed the deadline: the age of a correction counts from here
    changed_at: Mapped[datetime | None] = mapped_column()
    #: 0: the post itself; 1, 2 …: its corrections
    revision: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    duplicate_of_id: Mapped[int | None] = mapped_column(sa.BigInteger, index=True)
    dedup_level: Mapped[str | None] = mapped_column(sa.String(8))
    dedup_score: Mapped[float | None] = mapped_column(sa.Float)
    created_at: Mapped[datetime] = mapped_column(server_default=_now)
    updated_at: Mapped[datetime] = mapped_column(server_default=_now)


class Opportunity(Base):
    """One scholarship or call; every item about it points here (``articles.opportunity_id``)."""

    __tablename__ = "opportunities"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(sa.Text)  # the first item's headline
    category: Mapped[str] = mapped_column(sa.String(32))
    created_at: Mapped[datetime] = mapped_column()


class ArticleDeadline(Base):
    """A deadline as the source states it. Replaced rows stay, with ``superseded_at`` (history)."""

    __tablename__ = "deadlines"
    __table_args__ = (
        sa.Index("ix_deadlines_article_id_superseded_at", "article_id", "superseded_at"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    article_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("articles.id", ondelete="CASCADE")
    )
    position: Mapped[int] = mapped_column(sa.Integer)
    status: Mapped[str] = mapped_column(sa.String(16))
    raw: Mapped[str] = mapped_column(sa.Text)  # verbatim
    context: Mapped[str] = mapped_column(sa.Text, server_default="")  # the sentence
    year: Mapped[int | None] = mapped_column(sa.Integer)
    month: Mapped[int | None] = mapped_column(sa.Integer)
    day: Mapped[int | None] = mapped_column(sa.Integer)
    due_date: Mapped[date | None] = mapped_column(sa.Date, index=True)  # exact dates only
    at_time: Mapped[str | None] = mapped_column(sa.String(5))  # "23:59", in the source's zone
    time_text: Mapped[str | None] = mapped_column(sa.String(40))  # as written
    tz_text: Mapped[str | None] = mapped_column(sa.String(40))  # as written
    utc_offset: Mapped[int | None] = mapped_column(sa.Integer)  # minutes, unambiguous zones only
    at_utc: Mapped[datetime | None] = mapped_column()  # date, time and zone all stated
    label: Mapped[str | None] = mapped_column(sa.String(60))
    created_at: Mapped[datetime] = mapped_column(server_default=_now)
    superseded_at: Mapped[datetime | None] = mapped_column()


class PublishedPost(Base):
    """One row per (article, channel, revision): the unique keys make a double post impossible."""

    __tablename__ = "published_posts"
    __table_args__ = (
        sa.UniqueConstraint("article_id", "channel_id", "revision"),
        sa.Index("ix_published_posts_status_claimed_at", "status", "claimed_at"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    idempotency_key: Mapped[str] = mapped_column(sa.String(200), unique=True)
    article_id: Mapped[int | None] = mapped_column(sa.BigInteger, sa.ForeignKey("articles.id"))
    channel_id: Mapped[int] = mapped_column(sa.BigInteger, sa.ForeignKey("channels.id"))
    revision: Mapped[int] = mapped_column(sa.Integer, server_default="0")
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


class Notice(Base):
    """Reminders, calendars and reports: one row per message, so none goes out twice."""

    __tablename__ = "notices"
    __table_args__ = (sa.Index("ix_notices_chat_kind", "chat", "kind"),)
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(sa.String(200), unique=True)
    kind: Mapped[str] = mapped_column(sa.String(16))
    chat: Mapped[str] = mapped_column(sa.String(64))
    article_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    status: Mapped[str] = mapped_column(sa.String(16))
    message_ids: Mapped[list[int]] = mapped_column(JSONType, default=list)
    text: Mapped[str | None] = mapped_column(sa.Text)  # channel messages only
    attempts: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    error: Mapped[str | None] = mapped_column(sa.Text)
    claimed_at: Mapped[datetime] = mapped_column()
    sent_at: Mapped[datetime | None] = mapped_column()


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
    """Key/value state: the run lease (``lock:<name>``), Telegram's offset, the owner's switches."""

    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(sa.String(100), primary_key=True)
    value: Mapped[Any] = mapped_column(JSONType)
    updated_at: Mapped[datetime] = mapped_column(server_default=_now)


# ------------------------------------------------------------------------------ Phase 2


class AIRun(Base):
    """Every AI call: items, model, prompt version, tokens, result, error."""

    __tablename__ = "ai_runs"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    run_id: Mapped[str | None] = mapped_column(sa.String(64), index=True)
    provider: Mapped[str] = mapped_column(sa.String(32))
    model: Mapped[str] = mapped_column(sa.String(64))
    operation: Mapped[str] = mapped_column(sa.String(32))  # summarize | verify | rewrite
    prompt_version: Mapped[str] = mapped_column(sa.String(64))
    article_ids: Mapped[list[int]] = mapped_column(JSONType, default=list)
    status: Mapped[str] = mapped_column(sa.String(24))
    started_at: Mapped[datetime] = mapped_column(index=True)
    finished_at: Mapped[datetime | None] = mapped_column()
    input_tokens: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    output_tokens: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    thinking_tokens: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    error: Mapped[str | None] = mapped_column(sa.Text)
    response_excerpt: Mapped[str | None] = mapped_column(sa.Text)


class Summary(Base):
    """A Persian text of an article (AI, rewrite or a human edit) and its guard report."""

    __tablename__ = "summaries"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    article_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("articles.id", ondelete="CASCADE"), index=True
    )
    language: Mapped[str] = mapped_column(sa.String(8))
    origin: Mapped[str] = mapped_column(sa.String(16))  # ai | rewrite | human
    prompt_version: Mapped[str] = mapped_column(sa.String(64))
    model: Mapped[str | None] = mapped_column(sa.String(64))
    #: domain.draft.Draft: every statement with the source's words it comes from
    draft: Mapped[dict[str, Any]] = mapped_column(JSONType)
    guard: Mapped[dict[str, Any]] = mapped_column(JSONType)
    valid: Mapped[bool] = mapped_column(sa.Boolean)
    created_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    created_at: Mapped[datetime] = mapped_column()


class ReviewRequest(Base):
    """A review card (or an edit prompt) sent to an admin's private chat."""

    __tablename__ = "review_requests"
    __table_args__ = (sa.Index("ix_review_requests_status_kind", "status", "kind"),)
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    article_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("articles.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(sa.String(16))  # card | edit_prompt
    chat_id: Mapped[int] = mapped_column(sa.BigInteger)
    message_id: Mapped[int] = mapped_column(sa.BigInteger)
    #: the version of the item that was shown: another version needs another look
    version: Mapped[str] = mapped_column(sa.String(24))
    status: Mapped[str] = mapped_column(sa.String(16))  # open | closed
    outcome: Mapped[str | None] = mapped_column(sa.String(32))
    closed_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    created_at: Mapped[datetime] = mapped_column()
    closed_at: Mapped[datetime | None] = mapped_column()


class TelegramUpdate(Base):
    """Inbox of getUpdates results; stored before the offset is confirmed to Telegram."""

    __tablename__ = "telegram_updates"
    update_id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True, autoincrement=False)
    kind: Mapped[str] = mapped_column(sa.String(24))
    #: admins' updates keep their content; a user's is emptied once it is answered
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    received_at: Mapped[datetime] = mapped_column()
    processed_at: Mapped[datetime | None] = mapped_column(index=True)
    outcome: Mapped[str | None] = mapped_column(sa.String(64))


# ------------------------------------------------------------------------------ Phase 5


class User(Base):
    """Someone who uses the private chat. No name, no username, no message text."""

    __tablename__ = "users"
    id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True, autoincrement=False)
    language: Mapped[str] = mapped_column(sa.String(8))
    #: days before a deadline on which they want a reminder of what they saved
    remind_days: Mapped[list[int]] = mapped_column(JSONType, default=list)
    #: membership of the required channels was seen; checked again after this moment
    member_until: Mapped[datetime | None] = mapped_column()
    blocked_at: Mapped[datetime | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column()
    last_seen_at: Mapped[datetime] = mapped_column()


class SavedCall(Base):
    __tablename__ = "saved_calls"
    user_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    #: services.calls.Call.key: the opportunity, whichever item speaks for it
    call_key: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    #: the deadline (DeadlineSet.signature) this user was last told
    deadline_key: Mapped[str] = mapped_column(sa.Text)
    changes: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    created_at: Mapped[datetime] = mapped_column()


class RequiredChannel(Base):
    """A channel users must join; managed only by the owner (services/membership.py)."""

    __tablename__ = "required_channels"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    chat: Mapped[str] = mapped_column(sa.String(64), unique=True)  # numeric id
    title: Mapped[str] = mapped_column(sa.String(120))
    url: Mapped[str] = mapped_column(sa.String(200))
    created_at: Mapped[datetime] = mapped_column()


class Broadcast(Base):
    __tablename__ = "broadcasts"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    from_chat: Mapped[int] = mapped_column(sa.BigInteger)
    message_id: Mapped[int] = mapped_column(sa.BigInteger)
    status: Mapped[str] = mapped_column(sa.String(16))
    created_at: Mapped[datetime] = mapped_column()
    finished_at: Mapped[datetime | None] = mapped_column()


class BroadcastDelivery(Base):
    __tablename__ = "broadcast_deliveries"
    __table_args__ = (
        sa.Index("ix_broadcast_deliveries_broadcast_id_status", "broadcast_id", "status"),
    )
    broadcast_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("broadcasts.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    status: Mapped[str] = mapped_column(sa.String(16))
    claimed_at: Mapped[datetime | None] = mapped_column()
