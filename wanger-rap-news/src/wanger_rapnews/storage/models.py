"""Phase 1 tables (spec §6). ALL state lives here: the GitHub Actions fallback is stateless, and
the always-on server and the fallback must see the same queue, locks and posts.

Besides the spec's tables: ``telegram_updates`` and ``locks`` come from the core (every update is
stored before getUpdates confirms it; lease locks), and ``bot_messages`` makes the loop guard a
primary-key lookup (docs/DECISIONS.md D-10). Phase 2 (migration 0002): ``sources``,
``source_health``, ``articles``, ``translations``, ``summaries``, ``terminology`` and an
``article_id`` next to every ``telegram_post_id``; migration 0003 (D-26): a ``scene`` (the
destination language) on source channels, sources, posts and articles. Later phases:
ARCHITECTURE.md §5.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from wanger_rapnews.core.db_base import Base, BigId, JSONType
from wanger_rapnews.enums import (
    ArticleOrigin,
    ArticleStatus,
    ChannelRole,
    PostStatus,
    Reliability,
    SourceKind,
    SourceScope,
)

_now = sa.text("CURRENT_TIMESTAMP")


def _in(column: str, values: list[str]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


ROLE_VALUES = [r.value for r in ChannelRole]
POST_STATUS_VALUES = [s.value for s in PostStatus]
SOURCE_KIND_VALUES = [k.value for k in SourceKind]
RELIABILITY_VALUES = [r.value for r in Reliability]
SCOPE_VALUES = [s.value for s in SourceScope]
ORIGIN_VALUES = [o.value for o in ArticleOrigin]
ARTICLE_STATUS_VALUES = [s.value for s in ArticleStatus]


class Admin(Base):
    __tablename__ = "admins"
    telegram_id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True, autoincrement=False)
    role: Mapped[str] = mapped_column(sa.String(16))  # owner | admin
    created_at: Mapped[datetime] = mapped_column(server_default=_now)
    updated_at: Mapped[datetime] = mapped_column(server_default=_now)


class Channel(Base):
    """A source or the destination. ``chat_id`` is UNIQUE, so one chat can never hold both roles
    (loop prevention, spec §5); a removed channel is deactivated, never deleted."""

    __tablename__ = "channels"
    __table_args__ = (
        sa.UniqueConstraint("chat_id"),
        sa.CheckConstraint(_in("role", ROLE_VALUES), name="role"),
        sa.Index("ix_channels_role_active", "role", "active"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(sa.BigInteger)
    role: Mapped[str] = mapped_column(sa.String(16))
    username: Mapped[str | None] = mapped_column(sa.String(64), index=True)  # lower-case
    title: Mapped[str | None] = mapped_column(sa.String(255))
    active: Mapped[bool] = mapped_column(sa.Boolean)
    added_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    created_at: Mapped[datetime] = mapped_column(server_default=_now)
    updated_at: Mapped[datetime] = mapped_column(server_default=_now)


class SourceChannelSettings(Base):
    __tablename__ = "source_channel_settings"
    channel_id: Mapped[int] = mapped_column(
        BigId, sa.ForeignKey("channels.id", ondelete="CASCADE"), primary_key=True
    )
    mode: Mapped[str | None] = mapped_column(sa.String(16))  # None = the destination's default
    preserve_media: Mapped[bool] = mapped_column(sa.Boolean)
    add_source_link: Mapped[bool] = mapped_column(sa.Boolean)
    add_destination_link: Mapped[bool] = mapped_column(sa.Boolean)
    require_review: Mapped[bool] = mapped_column(sa.Boolean)
    edit_behavior: Mapped[str] = mapped_column(sa.String(24))
    priority: Mapped[int] = mapped_column(sa.Integer)
    updated_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    updated_at: Mapped[datetime] = mapped_column(server_default=_now)
    #: Phase 2 (D-20): official | high | medium | low — caps the «📌 وضعیت» line
    reliability: Mapped[str] = mapped_column(sa.String(16), server_default="medium")
    #: Phase 2 (D-26): the language of the destination channel its posts go to
    scene: Mapped[str] = mapped_column(sa.String(8), server_default="fa")


class DestinationSettings(Base):
    __tablename__ = "destination_settings"
    channel_id: Mapped[int] = mapped_column(
        BigId, sa.ForeignKey("channels.id", ondelete="CASCADE"), primary_key=True
    )
    default_mode: Mapped[str] = mapped_column(sa.String(16))
    default_language: Mapped[str] = mapped_column(sa.String(8))
    auto_publish: Mapped[bool] = mapped_column(sa.Boolean)
    minimum_confidence: Mapped[int] = mapped_column(sa.Integer)
    minimum_importance: Mapped[int] = mapped_column(sa.Integer)
    cta_text: Mapped[str] = mapped_column(sa.String(200))
    caption_overflow: Mapped[str] = mapped_column(sa.String(24))
    edit_fallback: Mapped[str] = mapped_column(sa.String(16))
    mirror_deletes: Mapped[bool] = mapped_column(sa.Boolean)
    updated_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    updated_at: Mapped[datetime] = mapped_column(server_default=_now)


class TelegramPost(Base):
    """One Event: a channel post, or a whole album (spec §6). Idempotency keys (spec §5):
    ``(chat_id, source_message_id)`` and, for albums, ``(chat_id, media_group_id)``."""

    __tablename__ = "telegram_posts"
    __table_args__ = (
        sa.UniqueConstraint("chat_id", "source_message_id"),
        sa.UniqueConstraint("chat_id", "media_group_id"),
        sa.CheckConstraint(_in("processing_status", POST_STATUS_VALUES), name="status"),
        sa.Index("ix_telegram_posts_status_created", "processing_status", "created_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    chat_id: Mapped[int] = mapped_column(sa.BigInteger)
    chat_username: Mapped[str | None] = mapped_column(sa.String(64))
    source_channel_id: Mapped[int | None] = mapped_column(BigId, sa.ForeignKey("channels.id"))
    source_message_id: Mapped[int] = mapped_column(sa.BigInteger)
    media_group_id: Mapped[str | None] = mapped_column(sa.String(64))
    source_message_url: Mapped[str | None] = mapped_column(sa.String(255))
    text: Mapped[str | None] = mapped_column(sa.Text)
    caption: Mapped[str | None] = mapped_column(sa.Text)
    entities: Mapped[list[dict[str, Any]]] = mapped_column(JSONType)
    media: Mapped[list[dict[str, Any]]] = mapped_column(JSONType)
    date: Mapped[datetime] = mapped_column()
    edit_date: Mapped[datetime | None] = mapped_column()
    #: not in the Bot API (ARCHITECTURE.md §4); reserved for an MTProto adapter
    views: Mapped[int | None] = mapped_column(sa.Integer)
    forwards: Mapped[int | None] = mapped_column(sa.Integer)
    reply_to: Mapped[int | None] = mapped_column(sa.BigInteger)
    forward_origin: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    author_signature: Mapped[str | None] = mapped_column(sa.String(128))
    content_hash: Mapped[str | None] = mapped_column(sa.String(80), index=True)
    simhash: Mapped[int | None] = mapped_column(sa.BigInteger)
    token_count: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    normalized_text: Mapped[str] = mapped_column(sa.Text, server_default="")
    processing_status: Mapped[str] = mapped_column(sa.String(24))
    status_reason: Mapped[str | None] = mapped_column(sa.Text)
    mode_used: Mapped[str | None] = mapped_column(sa.String(16))
    classification: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    verification: Mapped[str | None] = mapped_column(sa.String(16))
    scores: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    duplicate_of: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid)
    duplicate_info: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    ai_output: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    review: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    pending_edit: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    #: small flags: album parts that came too late, notices already sent …
    meta: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    #: bumped by every source edit; a pipeline result for an older version is discarded
    content_version: Mapped[int] = mapped_column(sa.Integer, server_default="1")
    #: Phase 2 (D-26): the language of the destination channel it is for (set by processing,
    #: from its source channel; kept for its edits and corrections)
    scene: Mapped[str] = mapped_column(sa.String(8), server_default="fa")
    #: albums: the moment the album counts as complete (no new item for the window)
    buffer_until: Mapped[datetime | None] = mapped_column()
    source_deleted_at: Mapped[datetime | None] = mapped_column()
    processed_at: Mapped[datetime | None] = mapped_column()
    published_at: Mapped[datetime | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(index=True)
    updated_at: Mapped[datetime] = mapped_column()


class PublishedPost(Base):
    """A message (or album) the bot sends: claim (unique key, committed) → send → record."""

    __tablename__ = "published_posts"
    __table_args__ = (
        sa.UniqueConstraint("idempotency_key"),
        sa.Index("ix_published_posts_status_claimed", "status", "claimed_at"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    idempotency_key: Mapped[str] = mapped_column(sa.String(200))
    telegram_post_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("telegram_posts.id"), index=True
    )
    kind: Mapped[str] = mapped_column(sa.String(16))
    destination_chat_id: Mapped[int] = mapped_column(sa.BigInteger)
    destination_message_ids: Mapped[list[int]] = mapped_column(JSONType)
    mode_used: Mapped[str | None] = mapped_column(sa.String(16))
    method: Mapped[str | None] = mapped_column(sa.String(32))
    status: Mapped[str] = mapped_column(sa.String(16))
    attempts: Mapped[int] = mapped_column(sa.Integer)
    error: Mapped[str | None] = mapped_column(sa.Text)
    text: Mapped[str | None] = mapped_column(sa.Text)
    reply_to_message_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    #: what an edit needs: part (main | text | fallback), text_kind (caption | text), the message
    #: that carries the caption of an album, the post's content_version …
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    claimed_at: Mapped[datetime] = mapped_column()
    published_at: Mapped[datetime | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column()
    #: Phase 2: the public-source item this send belongs to
    article_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("articles.id"), index=True
    )


class BotMessage(Base):
    """Every message the bot itself put into a channel: an update about one is never processed."""

    __tablename__ = "bot_messages"
    chat_id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True, autoincrement=False)
    message_id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True, autoincrement=False)
    published_post_id: Mapped[int | None] = mapped_column(
        BigId, sa.ForeignKey("published_posts.id")
    )
    created_at: Mapped[datetime] = mapped_column()


class ProcessingJob(Base):
    """The job queue (core: PostgreSQL, ``FOR UPDATE SKIP LOCKED``). ``dead`` = dead letter."""

    __tablename__ = "processing_jobs"
    __table_args__ = (
        sa.UniqueConstraint("job_key"),
        sa.Index("ix_processing_jobs_status_run_after", "status", "run_after"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    job_key: Mapped[str] = mapped_column(sa.String(200))
    kind: Mapped[str] = mapped_column(sa.String(16))
    telegram_post_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("telegram_posts.id"), index=True
    )
    status: Mapped[str] = mapped_column(sa.String(16))
    attempts: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    #: Phase 2: the subject of ``article`` / ``article_publish`` jobs
    article_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("articles.id"), index=True
    )
    max_attempts: Mapped[int] = mapped_column(sa.Integer)
    run_after: Mapped[datetime] = mapped_column()
    locked_by: Mapped[str | None] = mapped_column(sa.String(64))
    locked_at: Mapped[datetime | None] = mapped_column()
    last_error: Mapped[str | None] = mapped_column(sa.Text)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    created_at: Mapped[datetime] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column()
    finished_at: Mapped[datetime | None] = mapped_column()


class AIRun(Base):
    __tablename__ = "ai_runs"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    telegram_post_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("telegram_posts.id"), index=True
    )
    provider: Mapped[str] = mapped_column(sa.String(32))
    model: Mapped[str] = mapped_column(sa.String(64))
    operation: Mapped[str] = mapped_column(sa.String(32))
    prompt_version: Mapped[str] = mapped_column(sa.String(64))
    input_tokens: Mapped[int | None] = mapped_column(sa.Integer)
    output_tokens: Mapped[int | None] = mapped_column(sa.Integer)
    cost_usd: Mapped[float | None] = mapped_column(sa.Float)
    latency_ms: Mapped[int | None] = mapped_column(sa.Integer)
    status: Mapped[str] = mapped_column(sa.String(16))
    error: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(index=True)
    article_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("articles.id"), index=True
    )


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(sa.String(128), primary_key=True)
    value: Mapped[Any] = mapped_column(JSONType)
    updated_at: Mapped[datetime] = mapped_column(server_default=_now)


class SystemLog(Base):
    __tablename__ = "system_logs"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(index=True)
    level: Mapped[str] = mapped_column(sa.String(10))
    event: Mapped[str] = mapped_column(sa.String(100))
    telegram_post_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, index=True)
    context: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    article_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, index=True)


class TelegramUpdate(Base):
    """Core: every received update, stored BEFORE getUpdates confirms it (or before the webhook
    answers 200), so a crash loses nothing. ``outcome`` says what processing did with it."""

    __tablename__ = "telegram_updates"
    update_id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True, autoincrement=False)
    kind: Mapped[str] = mapped_column(sa.String(24))
    chat_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONType)
    via: Mapped[str] = mapped_column(sa.String(16))  # polling | webhook
    received_at: Mapped[datetime] = mapped_column()
    processed_at: Mapped[datetime | None] = mapped_column(index=True)
    outcome: Mapped[str | None] = mapped_column(sa.String(64))


class Lock(Base):
    """Core: lease locks — a crashed holder's lock simply expires."""

    __tablename__ = "locks"
    name: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    holder: Mapped[str] = mapped_column(sa.String(64))
    acquired_at: Mapped[datetime] = mapped_column()
    expires_at: Mapped[datetime] = mapped_column()


# ------------------------------------------------------------------ Phase 2: public sources


class Source(Base):
    """A public source (spec §11): an RSS / Atom feed or a web page listing articles. Added and
    changed by admins (``/addsource``, ``/source``); a removed source is deactivated, never
    deleted (its articles keep their attribution). ``url_key`` is the canonical URL's hash, so
    one feed can be added only once."""

    __tablename__ = "sources"
    __table_args__ = (
        sa.UniqueConstraint("url_key"),
        sa.CheckConstraint(_in("kind", SOURCE_KIND_VALUES), name="kind"),
        sa.CheckConstraint(_in("reliability", RELIABILITY_VALUES), name="reliability"),
        sa.CheckConstraint(_in("scope", SCOPE_VALUES), name="scope"),
        sa.Index("ix_sources_active_next_fetch", "active", "next_fetch_at"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(sa.String(100))
    kind: Mapped[str] = mapped_column(sa.String(8))
    url: Mapped[str] = mapped_column(sa.String(2048))
    url_key: Mapped[str] = mapped_column(sa.String(64))
    #: the site's home page (attribution); None → the feed's host
    site_url: Mapped[str | None] = mapped_column(sa.String(2048))
    #: the language the source writes in, when known (detected per item otherwise)
    language: Mapped[str | None] = mapped_column(sa.String(8))
    #: Phase 2 (D-26): the language of the destination channel it feeds (its rap scene) — not
    #: necessarily the language it writes in (an English site about Persian rap: ``fa``)
    scene: Mapped[str] = mapped_column(sa.String(8), server_default="fa")
    reliability: Mapped[str] = mapped_column(sa.String(16))
    priority: Mapped[int] = mapped_column(sa.Integer)
    scope: Mapped[str] = mapped_column(sa.String(16))
    mode: Mapped[str | None] = mapped_column(sa.String(16))  # None = the destination's default
    require_review: Mapped[bool] = mapped_column(sa.Boolean)
    active: Mapped[bool] = mapped_column(sa.Boolean)
    #: web sources: an admin confirmed that the site's terms allow reading it (D-15)
    terms_ok: Mapped[bool] = mapped_column(sa.Boolean)
    #: web sources: a regular expression every article link must match
    link_pattern: Mapped[str | None] = mapped_column(sa.String(300))
    fetch_interval_minutes: Mapped[int] = mapped_column(sa.Integer)
    etag: Mapped[str | None] = mapped_column(sa.String(255))
    last_modified: Mapped[str | None] = mapped_column(sa.String(64))
    next_fetch_at: Mapped[datetime | None] = mapped_column()
    last_fetched_at: Mapped[datetime | None] = mapped_column()
    last_success_at: Mapped[datetime | None] = mapped_column()
    consecutive_failures: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    last_error: Mapped[str | None] = mapped_column(sa.Text)
    #: the last robots.txt decision for this source's URL (RFC 9309; cached a day)
    robots_allowed: Mapped[bool | None] = mapped_column(sa.Boolean)
    robots_checked_at: Mapped[datetime | None] = mapped_column()
    robots_reason: Mapped[str | None] = mapped_column(sa.String(200))
    #: small flags: notices already sent …
    meta: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    added_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    updated_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    created_at: Mapped[datetime] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column()


class SourceHealth(Base):
    """One row per fetch (spec §6 ``source_health``): what happened, how long it took, how many
    items were new. ``/sources`` and ``/source`` summarize it; old rows are purged."""

    __tablename__ = "source_health"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    source_id: Mapped[int] = mapped_column(
        BigId, sa.ForeignKey("sources.id", ondelete="CASCADE"), index=True
    )
    fetched_at: Mapped[datetime] = mapped_column(index=True)
    #: ok | not_modified | error | blocked | robots | parse_error
    status: Mapped[str] = mapped_column(sa.String(24))
    http_status: Mapped[int | None] = mapped_column(sa.Integer)
    latency_ms: Mapped[int | None] = mapped_column(sa.Integer)
    items: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    new_items: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    error: Mapped[str | None] = mapped_column(sa.Text)


class Article(Base):
    """One public-source item (a feed entry, a web page, or an admin's /publish <url>).
    ``url_key`` (the canonical URL's hash) is UNIQUE: the same article from two sources is one
    row. ``content`` is AI input only — never published (D-18)."""

    __tablename__ = "articles"
    __table_args__ = (
        sa.UniqueConstraint("url_key"),
        sa.UniqueConstraint("source_id", "guid_key"),
        sa.CheckConstraint(_in("status", ARTICLE_STATUS_VALUES), name="status"),
        sa.CheckConstraint(_in("origin", ORIGIN_VALUES), name="origin"),
        sa.Index("ix_articles_status_created", "status", "created_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    source_id: Mapped[int | None] = mapped_column(BigId, sa.ForeignKey("sources.id"), index=True)
    origin: Mapped[str] = mapped_column(sa.String(16))
    guid: Mapped[str | None] = mapped_column(sa.String(512))
    guid_key: Mapped[str | None] = mapped_column(sa.String(64))
    url: Mapped[str] = mapped_column(sa.String(2048))
    url_key: Mapped[str] = mapped_column(sa.String(64))
    #: the publisher's name for attribution (og:site_name, the feed title or the host)
    site_name: Mapped[str | None] = mapped_column(sa.String(200))
    title: Mapped[str] = mapped_column(sa.Text)
    description: Mapped[str] = mapped_column(sa.Text, server_default="")
    content: Mapped[str] = mapped_column(sa.Text, server_default="")
    author: Mapped[str | None] = mapped_column(sa.String(200))
    #: the date the source gives (feed pubDate, article:published_time); ``published_at`` is
    #: when this bot published it
    source_date: Mapped[datetime | None] = mapped_column()
    language: Mapped[str | None] = mapped_column(sa.String(8))
    #: Phase 2 (D-26): the language of the destination channel it is for — fixed when its
    #: text is written (a summary in Russian is published in the Russian channel only)
    scene: Mapped[str] = mapped_column(sa.String(8), server_default="fa")
    tags: Mapped[list[str]] = mapped_column(JSONType)
    #: the page says it is not free to read (JSON-LD isAccessibleForFree: false): no body kept
    paywalled: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    content_hash: Mapped[str | None] = mapped_column(sa.String(80), index=True)
    simhash: Mapped[int | None] = mapped_column(sa.BigInteger)
    token_count: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    normalized_text: Mapped[str] = mapped_column(sa.Text, server_default="")
    status: Mapped[str] = mapped_column(sa.String(24))
    status_reason: Mapped[str | None] = mapped_column(sa.Text)
    relevance: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    classification: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    mode_used: Mapped[str | None] = mapped_column(sa.String(16))
    verification: Mapped[str | None] = mapped_column(sa.String(16))
    scores: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    ai_output: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    #: the verbatim, limited quote from the source's own description that is published
    excerpt: Mapped[str | None] = mapped_column(sa.Text)
    review: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    duplicate_of: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid)
    duplicate_info: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    meta: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    added_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    fetched_at: Mapped[datetime] = mapped_column()
    processed_at: Mapped[datetime | None] = mapped_column()
    published_at: Mapped[datetime | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(index=True)
    updated_at: Mapped[datetime] = mapped_column()


class Translation(Base):
    """Every AI translation (spec §6): which text, which model and prompt version (D-24)."""

    __tablename__ = "translations"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    article_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("articles.id"), index=True
    )
    telegram_post_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("telegram_posts.id"), index=True
    )
    source_language: Mapped[str | None] = mapped_column(sa.String(8))
    target_language: Mapped[str] = mapped_column(sa.String(8))
    text: Mapped[str] = mapped_column(sa.Text)
    provider: Mapped[str] = mapped_column(sa.String(32))
    model: Mapped[str] = mapped_column(sa.String(64))
    prompt_version: Mapped[str] = mapped_column(sa.String(64))
    created_at: Mapped[datetime] = mapped_column()


class Summary(Base):
    """Every AI summary or rewrite (spec §6), with the deterministic post-check's findings."""

    __tablename__ = "summaries"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    article_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("articles.id"), index=True
    )
    telegram_post_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("telegram_posts.id"), index=True
    )
    kind: Mapped[str] = mapped_column(sa.String(16))  # summarize | rewrite
    language: Mapped[str] = mapped_column(sa.String(8))
    headline: Mapped[str] = mapped_column(sa.String(300))
    text: Mapped[str] = mapped_column(sa.Text)
    postcheck: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    provider: Mapped[str] = mapped_column(sa.String(32))
    model: Mapped[str] = mapped_column(sa.String(64))
    prompt_version: Mapped[str] = mapped_column(sa.String(64))
    created_at: Mapped[datetime] = mapped_column()


class TerminologyTerm(Base):
    """An admin's term (spec §11 terminology dictionary): added, changed or switched off with
    /addterm and /removeterm; wins over ``config/terminology.yaml`` (D-23)."""

    __tablename__ = "terminology"
    __table_args__ = (sa.UniqueConstraint("term_key"),)
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    term: Mapped[str] = mapped_column(sa.String(100))
    #: the term's comparison form (normalized, lower-case)
    term_key: Mapped[str] = mapped_column(sa.String(100))
    fa: Mapped[str] = mapped_column(sa.String(100))
    note: Mapped[str | None] = mapped_column(sa.String(300))
    active: Mapped[bool] = mapped_column(sa.Boolean)
    updated_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    created_at: Mapped[datetime] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column()
