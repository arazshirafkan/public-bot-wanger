"""Phase 1 tables (spec §6). ALL state lives here: the GitHub Actions fallback is stateless, and
the always-on server and the fallback must see the same queue, locks and posts.

Besides the spec's tables: ``telegram_updates`` and ``locks`` come from the core (every update is
stored before getUpdates confirms it; lease locks), and ``bot_messages`` makes the loop guard a
primary-key lookup (docs/DECISIONS.md D-10). Phase 2 (migration 0002): ``sources``,
``source_health``, ``articles``, ``translations``, ``summaries``, ``terminology`` and an
``article_id`` next to every ``telegram_post_id``; migration 0003 (D-26): a ``scene`` (the
destination language) on source channels, sources, posts and articles. Phase 3 (migration
0004, D-29 … D-35): the entity registry (``artists`` + ``artist_aliases``, ``labels``,
``tracks``, ``albums``), ``events`` (= story clusters) with ``event_members`` and
``event_entities``, ``claims`` + ``evidence``, and ``embeddings`` (pgvector). Later phases:
ARCHITECTURE.md §5.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from wanger_rapnews.core.db_base import Base, BigId, EmbeddingType, JSONType
from wanger_rapnews.enums import (
    ArticleOrigin,
    ArticleStatus,
    ArtistCategory,
    ChannelRole,
    ClaimKind,
    ClaimSlot,
    CopyStatus,
    CorrectionKind,
    CorrectionStatus,
    DissKind,
    DissStatus,
    EntityKind,
    EntityRole,
    EventState,
    LinkedBy,
    MemberRole,
    PostStatus,
    ReleaseStatus,
    Reliability,
    SourceKind,
    SourceScope,
    Stance,
    Verification,
    WorkKind,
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
ARTIST_CATEGORY_VALUES = [c.value for c in ArtistCategory]
VERIFICATION_VALUES = [v.value for v in Verification]
EVENT_STATE_VALUES = [s.value for s in EventState]
MEMBER_ROLE_VALUES = [r.value for r in MemberRole]
LINKED_BY_VALUES = [b.value for b in LinkedBy]
ENTITY_KIND_VALUES = [k.value for k in EntityKind]
ENTITY_ROLE_VALUES = [r.value for r in EntityRole]
CLAIM_KIND_VALUES = [k.value for k in ClaimKind]
CLAIM_SLOT_VALUES = [s.value for s in ClaimSlot]
STANCE_VALUES = [s.value for s in Stance]
TRACK_KIND_VALUES = [k.value for k in WorkKind if not k.is_album]
ALBUM_KIND_VALUES = [k.value for k in WorkKind if k.is_album]
RELEASE_STATUS_VALUES = [s.value for s in ReleaseStatus]
FACTS_STATUS_VALUES = ["pending", "done", "skipped", "failed"]
DISS_KIND_VALUES = [k.value for k in DissKind]
DISS_STATUS_VALUES = [s.value for s in DissStatus]
CORRECTION_KIND_VALUES = [k.value for k in CorrectionKind]
CORRECTION_STATUS_VALUES = [s.value for s in CorrectionStatus]
COPY_STATUS_VALUES = [s.value for s in CopyStatus]
#: exactly one of a post and an article (event members, embeddings)
ONE_ITEM = "(telegram_post_id IS NULL) <> (article_id IS NULL)"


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
    #: Phase 4 (D-38): its event was breaking news when it went out (or became so): «🚨»
    breaking_at: Mapped[datetime | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(index=True)
    updated_at: Mapped[datetime] = mapped_column()
    #: Phase 5 (D-42): a semi-automatic item is published at this moment unless an admin
    #: decides first; (D-43) /correct … delete withdrew it (never edited or listed again)
    auto_approve_at: Mapped[datetime | None] = mapped_column()
    withdrawn_at: Mapped[datetime | None] = mapped_column()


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
    #: Phase 4 (D-38): «🚨», as for posts
    breaking_at: Mapped[datetime | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(index=True)
    updated_at: Mapped[datetime] = mapped_column()
    #: Phase 5 (D-42, D-43): as for posts
    auto_approve_at: Mapped[datetime | None] = mapped_column()
    withdrawn_at: Mapped[datetime | None] = mapped_column()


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
    /addterm and /removeterm; wins over ``config/terminology.yaml`` (D-23). D-62: one
    dictionary per output language (``language``), a term once in each."""

    __tablename__ = "terminology"
    __table_args__ = (sa.UniqueConstraint("language", "term_key"),)
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    term: Mapped[str] = mapped_column(sa.String(100))
    #: the term's comparison form (normalized, lower-case)
    term_key: Mapped[str] = mapped_column(sa.String(100))
    #: the term's form in ``language`` (the column keeps its Phase 2 name: Persian came first)
    fa: Mapped[str] = mapped_column(sa.String(100))
    #: D-62: the output language this form is for (``fa``: the Persian dictionary)
    language: Mapped[str] = mapped_column(sa.String(8), server_default="fa")
    note: Mapped[str | None] = mapped_column(sa.String(300))
    active: Mapped[bool] = mapped_column(sa.Boolean)
    updated_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    created_at: Mapped[datetime] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column()


# ------------------------------------------------------------------ Phase 3: intelligence


class Artist(Base):
    """The artist registry (spec §6 ``artists``; D-34), one per scene (a Persian and a Russian
    rapper never collide). ``verified``: an admin's entry; otherwise a candidate the AI found
    in a source (shown in /artists as «پیشنهادی», never used as a fact). ``original_name``,
    ``country`` and ``city`` are written by admins only (golden rule 9: no unverified personal
    information). ``news_priority_score`` orders news only (Phase 4), never artistic worth."""

    __tablename__ = "artists"
    __table_args__ = (
        sa.UniqueConstraint("scene", "name_key"),
        sa.CheckConstraint(_in("category", ARTIST_CATEGORY_VALUES), name="category"),
        sa.CheckConstraint("news_priority_score BETWEEN 0 AND 100", name="news_priority"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    scene: Mapped[str] = mapped_column(sa.String(8))
    stage_name: Mapped[str] = mapped_column(sa.String(100))
    #: the stage name's comparison form (normalize.match_key)
    name_key: Mapped[str] = mapped_column(sa.String(100))
    original_name: Mapped[str | None] = mapped_column(sa.String(200))
    #: other spellings, as admins wrote them (their keys are in ``artist_aliases``)
    aliases: Mapped[list[str]] = mapped_column(JSONType)
    category: Mapped[str] = mapped_column(sa.String(16))
    country: Mapped[str | None] = mapped_column(sa.String(64))
    city: Mapped[str | None] = mapped_column(sa.String(64))
    active: Mapped[bool] = mapped_column(sa.Boolean)
    official_links: Mapped[list[str]] = mapped_column(JSONType)
    social_links: Mapped[list[str]] = mapped_column(JSONType)
    news_priority_score: Mapped[int] = mapped_column(sa.Integer, server_default="50")
    verified: Mapped[bool] = mapped_column(sa.Boolean)
    #: items that named this artist (candidates with many mentions are worth a look)
    mentions: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    first_seen_at: Mapped[datetime | None] = mapped_column()
    last_seen_at: Mapped[datetime | None] = mapped_column()
    added_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    updated_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    created_at: Mapped[datetime] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column()


class ArtistAlias(Base):
    """Every spelling that names an artist (the stage name included), one artist per spelling
    and scene — a lookup is one indexed query, and one name can never mean two artists."""

    __tablename__ = "artist_aliases"
    __table_args__ = (sa.UniqueConstraint("scene", "alias_key"),)
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    artist_id: Mapped[int] = mapped_column(
        BigId, sa.ForeignKey("artists.id", ondelete="CASCADE"), index=True
    )
    scene: Mapped[str] = mapped_column(sa.String(8))
    alias: Mapped[str] = mapped_column(sa.String(100))
    alias_key: Mapped[str] = mapped_column(sa.String(100))
    created_at: Mapped[datetime] = mapped_column()


class Label(Base):
    """A record label (spec §6 ``labels``), registry rules as ``artists``."""

    __tablename__ = "labels"
    __table_args__ = (sa.UniqueConstraint("scene", "name_key"),)
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    scene: Mapped[str] = mapped_column(sa.String(8))
    name: Mapped[str] = mapped_column(sa.String(100))
    name_key: Mapped[str] = mapped_column(sa.String(100))
    aliases: Mapped[list[str]] = mapped_column(JSONType)
    official_links: Mapped[list[str]] = mapped_column(JSONType)
    verified: Mapped[bool] = mapped_column(sa.Boolean)
    mentions: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    first_seen_at: Mapped[datetime | None] = mapped_column()
    last_seen_at: Mapped[datetime | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column()


class _Work:
    """Columns of ``albums`` and ``tracks`` (Phase 4 release intelligence: artist, title, type,
    release_date, label, producer, featured artists, platforms, official_url). ``facts`` keeps,
    per field, the value with its claim status and sources (golden rule 9: a reported date is
    shown as reported, never as a fact)."""

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    scene: Mapped[str] = mapped_column(sa.String(8))
    title: Mapped[str] = mapped_column(sa.String(300))
    title_key: Mapped[str] = mapped_column(sa.String(300))
    #: the main artist's key + the title's key: one row per work and scene
    work_key: Mapped[str] = mapped_column(sa.String(420))
    kind: Mapped[str] = mapped_column(sa.String(16))
    featured: Mapped[list[str]] = mapped_column(JSONType)
    producers: Mapped[list[str]] = mapped_column(JSONType)
    release_date: Mapped[date | None] = mapped_column(sa.Date)
    platforms: Mapped[list[str]] = mapped_column(JSONType)
    official_url: Mapped[str | None] = mapped_column(sa.String(2048))
    status: Mapped[str] = mapped_column(sa.String(16))
    facts: Mapped[dict[str, Any]] = mapped_column(JSONType)
    first_seen_at: Mapped[datetime] = mapped_column()
    last_seen_at: Mapped[datetime] = mapped_column()
    created_at: Mapped[datetime] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column()


class Album(_Work, Base):
    """An album, EP or mixtape (spec §6 ``albums``)."""

    __tablename__ = "albums"
    __table_args__ = (
        sa.UniqueConstraint("scene", "work_key"),
        sa.CheckConstraint(_in("kind", ALBUM_KIND_VALUES), name="kind"),
        sa.CheckConstraint(_in("status", RELEASE_STATUS_VALUES), name="status"),
    )
    artist_id: Mapped[int | None] = mapped_column(BigId, sa.ForeignKey("artists.id"), index=True)
    label_id: Mapped[int | None] = mapped_column(BigId, sa.ForeignKey("labels.id"))
    event_id: Mapped[int | None] = mapped_column(BigId, sa.ForeignKey("events.id"))


class Track(_Work, Base):
    """A single, a track or a music video (spec §6 ``tracks``)."""

    __tablename__ = "tracks"
    __table_args__ = (
        sa.UniqueConstraint("scene", "work_key"),
        sa.CheckConstraint(_in("kind", TRACK_KIND_VALUES), name="kind"),
        sa.CheckConstraint(_in("status", RELEASE_STATUS_VALUES), name="status"),
    )
    artist_id: Mapped[int | None] = mapped_column(BigId, sa.ForeignKey("artists.id"), index=True)
    label_id: Mapped[int | None] = mapped_column(BigId, sa.ForeignKey("labels.id"))
    event_id: Mapped[int | None] = mapped_column(BigId, sa.ForeignKey("events.id"))
    album_id: Mapped[int | None] = mapped_column(BigId, sa.ForeignKey("albums.id"))


class Event(Base):
    """A real-world happening (a release, a concert, an arrest, a diss) — and the story cluster
    of the items about it: ``events`` and ``story_clusters`` are ONE concept (spec §6, D-29).
    One per scene (the channel of a language posts its own news). Merging keeps the older
    event and points the other at it (``merged_into``)."""

    __tablename__ = "events"
    __table_args__ = (
        sa.CheckConstraint(_in("state", EVENT_STATE_VALUES), name="state"),
        sa.CheckConstraint(_in("verification", VERIFICATION_VALUES), name="verification"),
        sa.Index("ix_events_scene_last_seen_at", "scene", "last_seen_at"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    scene: Mapped[str] = mapped_column(sa.String(8))
    state: Mapped[str] = mapped_column(sa.String(16))
    #: what admins see (the lead's headline or title)
    title: Mapped[str] = mapped_column(sa.Text)
    #: rule categories of its items (a new item must share one, D-29)
    categories: Mapped[list[str]] = mapped_column(JSONType)
    #: normalized names of its items (artists, works, labels): the "shared names" signal
    names: Mapped[list[str]] = mapped_column(JSONType)
    lead_post_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("telegram_posts.id")
    )
    lead_article_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, sa.ForeignKey("articles.id"))
    #: the normalized mean of its members' embeddings (pgvector on PostgreSQL)
    centroid: Mapped[list[float] | None] = mapped_column(EmbeddingType)
    embedded_members: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    member_count: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    #: independent origins among its members (D-35)
    origin_count: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    #: the six-state line computed from its claims (D-33); None until claims exist
    verification: Mapped[str | None] = mapped_column(sa.String(16))
    verification_details: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    #: the conflict the admins were last told about (claim keys), so they hear it once
    conflict_notified: Mapped[list[str] | None] = mapped_column(JSONType)
    published_at: Mapped[datetime | None] = mapped_column()
    merged_into: Mapped[int | None] = mapped_column(BigId, sa.ForeignKey("events.id"))
    #: Phase 4: importance (0–100) and the moment it was posted as breaking news
    importance: Mapped[int | None] = mapped_column(sa.Integer)
    breaking_at: Mapped[datetime | None] = mapped_column()
    #: Phase 4 (D-37): the signals behind ``importance`` (shown in /event)
    importance_details: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    first_seen_at: Mapped[datetime] = mapped_column()
    last_seen_at: Mapped[datetime] = mapped_column()
    created_at: Mapped[datetime] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column()


class EventMember(Base):
    """An item of an event (``cluster_members``): a channel post or an article — each item
    belongs to at most one event. ``source_key`` names its source (``channel:<id>``,
    ``source:<id>``, ``site:<host>``) for independence (D-35)."""

    __tablename__ = "event_members"
    __table_args__ = (
        sa.UniqueConstraint("telegram_post_id"),
        sa.UniqueConstraint("article_id"),
        sa.CheckConstraint(ONE_ITEM, name="one_item"),
        sa.CheckConstraint(_in("role", MEMBER_ROLE_VALUES), name="role"),
        sa.CheckConstraint(_in("linked_by", LINKED_BY_VALUES), name="linked_by"),
        sa.CheckConstraint(_in("reliability", RELIABILITY_VALUES), name="reliability"),
        sa.CheckConstraint(_in("facts_status", FACTS_STATUS_VALUES), name="facts_status"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(BigId, sa.ForeignKey("events.id"), index=True)
    telegram_post_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("telegram_posts.id")
    )
    article_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, sa.ForeignKey("articles.id"))
    role: Mapped[str] = mapped_column(sa.String(16))
    linked_by: Mapped[str] = mapped_column(sa.String(16))
    #: the match that linked it: cosine, names, time, score
    similarity: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    source_key: Mapped[str] = mapped_column(sa.String(300))
    #: the source's name for admins (@channel, the site)
    source_name: Mapped[str] = mapped_column(sa.String(200))
    reliability: Mapped[str] = mapped_column(sa.String(16))
    #: the text's SimHash (a copied text is the same origin, D-35)
    simhash: Mapped[int | None] = mapped_column(sa.BigInteger)
    #: the chat a forwarded post came from (a forward of another source is its origin)
    forwarded_from: Mapped[int | None] = mapped_column(sa.BigInteger)
    #: pending → done | skipped | failed: its entities and claims (JobKind.INTEL)
    facts_status: Mapped[str] = mapped_column(sa.String(16))
    joined_at: Mapped[datetime] = mapped_column()


class EventEntity(Base):
    """Which artists / labels / works an event is about, and as what (Phase 4 timelines)."""

    __tablename__ = "event_entities"
    __table_args__ = (
        sa.UniqueConstraint("event_id", "kind", "entity_id", "role"),
        sa.CheckConstraint(_in("kind", ENTITY_KIND_VALUES), name="kind"),
        sa.CheckConstraint(_in("role", ENTITY_ROLE_VALUES), name="role"),
        sa.Index("ix_event_entities_kind_entity_id", "kind", "entity_id"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(
        BigId, sa.ForeignKey("events.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(sa.String(16))
    entity_id: Mapped[int] = mapped_column(sa.BigInteger)
    role: Mapped[str] = mapped_column(sa.String(16))
    created_at: Mapped[datetime] = mapped_column()


class Claim(Base):
    """One checkable statement about an event (spec §11: Claim → Evidence → Source →
    Confidence): its kind and slot (``release`` / ``date``), the status its evidence gives it
    and the values its sources gave (D-32). ``main``: the lead's headline fact."""

    __tablename__ = "claims"
    __table_args__ = (
        sa.UniqueConstraint("event_id", "claim_key"),
        sa.CheckConstraint(_in("kind", CLAIM_KIND_VALUES), name="kind"),
        sa.CheckConstraint(_in("slot", CLAIM_SLOT_VALUES), name="slot"),
        sa.CheckConstraint(_in("status", VERIFICATION_VALUES), name="status"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(
        BigId, sa.ForeignKey("events.id", ondelete="CASCADE"), index=True
    )
    claim_key: Mapped[str] = mapped_column(sa.String(48))
    kind: Mapped[str] = mapped_column(sa.String(24))
    slot: Mapped[str] = mapped_column(sa.String(16))
    main: Mapped[bool] = mapped_column(sa.Boolean)
    status: Mapped[str] = mapped_column(sa.String(16))
    confidence: Mapped[int] = mapped_column(sa.Integer)
    origins: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    #: the versions its sources gave: [{value, key, origins, members}] (two versions of one
    #: slot from independent origins = «متناقض»)
    versions: Mapped[list[dict[str, Any]]] = mapped_column(JSONType)
    created_at: Mapped[datetime] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column()


class Evidence(Base):
    """A verbatim quote of one item that supports (or denies) a claim — checked against THAT
    item's text before it is stored (golden rule 2)."""

    __tablename__ = "evidence"
    __table_args__ = (
        sa.UniqueConstraint("claim_id", "member_id"),
        sa.CheckConstraint(_in("stance", STANCE_VALUES), name="stance"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    claim_id: Mapped[int] = mapped_column(
        BigId, sa.ForeignKey("claims.id", ondelete="CASCADE"), index=True
    )
    member_id: Mapped[int] = mapped_column(
        BigId, sa.ForeignKey("event_members.id", ondelete="CASCADE"), index=True
    )
    stance: Mapped[str] = mapped_column(sa.String(16))
    #: the value as the source wrote it, and its comparison form
    value: Mapped[str | None] = mapped_column(sa.Text)
    value_key: Mapped[str | None] = mapped_column(sa.String(300))
    quote: Mapped[str] = mapped_column(sa.Text)
    #: the source itself calls it a rumour / unconfirmed / "reportedly"
    hedged: Mapped[bool] = mapped_column(sa.Boolean)
    attributed_to: Mapped[str | None] = mapped_column(sa.String(200))
    created_at: Mapped[datetime] = mapped_column()


class Embedding(Base):
    """One embedding per item and model (spec §6 ``embeddings``, pgvector on PostgreSQL, a JSON
    list on SQLite). ``text_hash``: an edited text gets a new vector, an unchanged one none."""

    __tablename__ = "embeddings"
    __table_args__ = (
        sa.UniqueConstraint("telegram_post_id", "model"),
        sa.UniqueConstraint("article_id", "model"),
        sa.CheckConstraint(ONE_ITEM, name="one_item"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    telegram_post_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("telegram_posts.id")
    )
    article_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, sa.ForeignKey("articles.id"))
    model: Mapped[str] = mapped_column(sa.String(64))
    dimensions: Mapped[int] = mapped_column(sa.Integer)
    text_hash: Mapped[str] = mapped_column(sa.String(64))
    vector: Mapped[list[float]] = mapped_column(EmbeddingType)
    created_at: Mapped[datetime] = mapped_column()


# ---------------------------------------------------------------- Phase 4 (migration 0005)


class TrendingTopic(Base):
    """A snapshot of what is trending (spec §6 ``trending_topics``; D-39): one row per name and
    snapshot, written by the collector every ``trending.snapshot_minutes``."""

    __tablename__ = "trending_topics"
    __table_args__ = (
        sa.CheckConstraint(_in("entity_kind", ENTITY_KIND_VALUES), name="entity_kind"),
        sa.Index("ix_trending_topics_scene_computed_at", "scene", "computed_at"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    scene: Mapped[str] = mapped_column(sa.String(8))
    entity_kind: Mapped[str] = mapped_column(sa.String(16))
    entity_id: Mapped[int] = mapped_column(BigId)
    name: Mapped[str] = mapped_column(sa.String(300))
    window_hours: Mapped[float] = mapped_column(sa.Float)
    #: independent origins naming it in the window, and the baseline's rate for that length
    mentions: Mapped[int] = mapped_column(sa.Integer)
    baseline: Mapped[float] = mapped_column(sa.Float)
    score: Mapped[float] = mapped_column(sa.Float)
    rank: Mapped[int] = mapped_column(sa.Integer)
    events: Mapped[list[int]] = mapped_column(JSONType)
    computed_at: Mapped[datetime] = mapped_column()


class Diss(Base):
    """A diss or a beef a source reported (D-41): one row per event with a diss / beef claim.
    ``status`` is «confirmed» only when that claim's line is official or confirmed; otherwise
    «unconfirmed» — never decided from similar texts or a guess (spec §11)."""

    __tablename__ = "disses"
    __table_args__ = (
        sa.UniqueConstraint("event_id"),
        sa.CheckConstraint(_in("kind", DISS_KIND_VALUES), name="kind"),
        sa.CheckConstraint(_in("status", DISS_STATUS_VALUES), name="status"),
        sa.Index("ix_disses_scene_first_seen_at", "scene", "first_seen_at"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    scene: Mapped[str] = mapped_column(sa.String(8))
    event_id: Mapped[int] = mapped_column(BigId, sa.ForeignKey("events.id"))
    #: who dissed whom, as the claim and its quote say (None: the text does not name them)
    from_artist_id: Mapped[int | None] = mapped_column(
        BigId, sa.ForeignKey("artists.id"), index=True
    )
    to_artist_id: Mapped[int | None] = mapped_column(BigId, sa.ForeignKey("artists.id"), index=True)
    kind: Mapped[str] = mapped_column(sa.String(16))
    status: Mapped[str] = mapped_column(sa.String(16))
    #: the claim it stands on and its line (official … unverified)
    claim_id: Mapped[int | None] = mapped_column(BigId, sa.ForeignKey("claims.id"))
    line: Mapped[str | None] = mapped_column(sa.String(16))
    origins: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    #: the diss track, when the text names it
    track_id: Mapped[int | None] = mapped_column(BigId, sa.ForeignKey("tracks.id"))
    first_seen_at: Mapped[datetime] = mapped_column()
    created_at: Mapped[datetime] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column()


# ------------------------------------------------------------------ Phase 5 (migration 0006)


class Correction(Base):
    """Spec §6 ``corrections`` (D-43): every correction of a published item — an admin's
    /correct (edit, delete, note) and the correction messages of source edits. ``status``:
    done as asked, the configured fallback, or failed (the admins are told)."""

    __tablename__ = "corrections"
    __table_args__ = (
        sa.CheckConstraint(_in("kind", CORRECTION_KIND_VALUES), name="kind"),
        sa.CheckConstraint(_in("status", CORRECTION_STATUS_VALUES), name="status"),
        sa.CheckConstraint(ONE_ITEM, name="one_item"),
        sa.Index("ix_corrections_created_at", "created_at"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    telegram_post_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("telegram_posts.id"), index=True
    )
    article_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("articles.id"), index=True
    )
    kind: Mapped[str] = mapped_column(sa.String(16))
    status: Mapped[str] = mapped_column(sa.String(16))
    #: the admin's text (an edit or a note) or the reason of a deletion
    text: Mapped[str | None] = mapped_column(sa.Text)
    #: who asked (None: the bot itself, for a source edit)
    admin_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    destination_chat_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    #: what happened: the messages edited / deleted, the note's message, the fallback used
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    error: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column()


# ---------------------------------------------------------------- Phase 6 (D-47, D-48)
class Route(Base):
    """The rule of one routed channel (D-47) — or of a main channel that also takes more. The
    channel is a ``channels`` row with role ``destination`` (the loop guard and golden rule 5
    hold); ``channels.active`` stays off unless it is also the main channel of its language.
    An item matches when its scene is in ``scenes`` and (no condition, or any of): one of
    ``categories``, ``breaking`` and it was breaking news, its event's importance ≥
    ``min_importance``. Only items published since ``since`` (set when the rule changes)."""

    __tablename__ = "routes"
    __table_args__ = (
        sa.CheckConstraint(
            "min_importance IS NULL OR min_importance BETWEEN 0 AND 100", name="min_importance"
        ),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    channel_id: Mapped[int] = mapped_column(BigId, sa.ForeignKey("channels.id"), unique=True)
    #: the scenes (languages) whose news it takes
    scenes: Mapped[list[str]] = mapped_column(JSONType)
    #: None: no category condition
    categories: Mapped[list[str] | None] = mapped_column(JSONType)
    breaking: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    min_importance: Mapped[int | None] = mapped_column(sa.Integer)
    active: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.true())
    since: Mapped[datetime] = mapped_column()
    created_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    updated_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    created_at: Mapped[datetime] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column()


class RouteCopy(Base):
    """One copy of one published item in one routed channel (D-47): made once (unique), sent
    under ``route:<chat>:<item>:<index>``. A translated copy (D-48) keeps the AI text the
    channel shows (``text``) and a new one waiting to be sent or approved (``draft``)."""

    __tablename__ = "route_copies"
    __table_args__ = (
        sa.CheckConstraint(_in("status", COPY_STATUS_VALUES), name="status"),
        sa.CheckConstraint(ONE_ITEM, name="one_item"),
        sa.UniqueConstraint("channel_id", "telegram_post_id"),
        sa.UniqueConstraint("channel_id", "article_id"),
        sa.Index("ix_route_copies_due", "status", "next_attempt_at"),
    )
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    route_id: Mapped[int] = mapped_column(BigId, sa.ForeignKey("routes.id"), index=True)
    channel_id: Mapped[int] = mapped_column(BigId, sa.ForeignKey("channels.id"))
    telegram_post_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("telegram_posts.id"), index=True
    )
    article_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("articles.id"), index=True
    )
    #: the channel's language; ``translated``: it differs from the news' own (an AI text)
    language: Mapped[str] = mapped_column(sa.String(8))
    translated: Mapped[bool] = mapped_column(sa.Boolean)
    status: Mapped[str] = mapped_column(sa.String(16))
    #: why it matched (the route's condition) or why it was not sent
    reason: Mapped[str | None] = mapped_column(sa.Text)
    #: a translated copy: {headline, text, translated_quotes, postcheck, content_key} shown now
    text: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    #: a translated copy: the next text (to send, to approve, or one that failed)
    draft: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    #: what the news' main messages showed when this copy was last made or synced
    main_key: Mapped[str | None] = mapped_column(sa.String(64))
    attempts: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    next_attempt_at: Mapped[datetime | None] = mapped_column()
    decided_by: Mapped[int | None] = mapped_column(sa.BigInteger)
    message_ids: Mapped[list[int] | None] = mapped_column(JSONType)
    error: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column()
    sent_at: Mapped[datetime | None] = mapped_column()
    withdrawn_at: Mapped[datetime | None] = mapped_column()
