"""All SQL lives here (ORM / parameterized statements only — never string-built SQL). Core rules:
inserts that may race use the dialect's ON CONFLICT; claims use ``RETURNING``, never
``rowcount`` (psycopg's async cursor reports -1)."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from wanger_rapnews.enums import (
    ArticleStatus,
    ChannelRole,
    JobStatus,
    PostStatus,
    SendKind,
    SendStatus,
    SourceKind,
)
from wanger_rapnews.storage.models import (
    Admin,
    AIRun,
    Article,
    BotMessage,
    Channel,
    DestinationSettings,
    Lock,
    ProcessingJob,
    PublishedPost,
    Setting,
    Source,
    SourceChannelSettings,
    SourceHealth,
    Summary,
    SystemLog,
    TelegramPost,
    TelegramUpdate,
    TerminologyTerm,
    Translation,
)
from wanger_rapnews.storage.repositories_dashboard import DashboardRepo
from wanger_rapnews.storage.repositories_intel import (
    ArtistRepo,
    EmbeddingRepo,
    EventRepo,
    LabelRepo,
    RapRepo,
    WorkRepo,
)
from wanger_rapnews.storage.repositories_review import CorrectionRepo, ReportRepo
from wanger_rapnews.storage.repositories_routing import CopyRepo, FeedRepo, RouteRepo

#: posts a newer copy is compared with (a failed post never reached the destination)
SEEN_STATUSES = (
    PostStatus.PENDING_REVIEW.value,
    PostStatus.APPROVED.value,
    PostStatus.PUBLISHED.value,
    PostStatus.REJECTED.value,
    PostStatus.UNCERTAIN.value,
    PostStatus.IGNORED_DUPLICATE.value,
)


#: articles a newer one is compared with (Phase 2): the same as posts, plus "irrelevant" is not
#: a reason to publish a copy of it either
SEEN_ARTICLE_STATUSES = (
    ArticleStatus.PENDING_REVIEW.value,
    ArticleStatus.APPROVED.value,
    ArticleStatus.PUBLISHED.value,
    ArticleStatus.REJECTED.value,
    ArticleStatus.UNCERTAIN.value,
    ArticleStatus.IGNORED_DUPLICATE.value,
)


def _insert(session: AsyncSession, table: Any) -> Any:
    """INSERT with the dialect's ON CONFLICT support (PostgreSQL in production, SQLite in tests)."""
    name = session.get_bind().dialect.name
    if name == "postgresql":
        return postgresql.insert(table)
    if name == "sqlite":
        return sqlite.insert(table)
    raise RuntimeError(f"unsupported database dialect: {name}")


def short_id(value: uuid.UUID) -> str:
    """The id admins type: the first 8 hex digits (``/approve 1a2b3c4d``)."""
    return value.hex[:8]


# --------------------------------------------------------------------------------------------


class SettingsRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(self, key: str, default: Any = None) -> Any:
        row = await self.s.get(Setting, key)
        return default if row is None else row.value

    async def set(self, key: str, value: Any, now: datetime) -> None:
        stmt = _insert(self.s, Setting).values(key=key, value=value, updated_at=now)
        stmt = stmt.on_conflict_do_update(
            index_elements=["key"], set_={"value": stmt.excluded.value, "updated_at": now}
        )
        await self.s.execute(stmt)

    async def many(self, prefix: str) -> dict[str, Any]:
        rows = await self.s.scalars(sa.select(Setting).where(Setting.key.startswith(prefix)))
        return {row.key: row.value for row in rows}

    async def get_for_update(self, key: str, default: Any = None) -> Any:
        """``get`` under a row lock (PostgreSQL), for a value two admins' buttons may change."""
        row = await self.s.scalar(sa.select(Setting).where(Setting.key == key).with_for_update())
        return default if row is None else row.value

    async def delete(self, key: str) -> None:
        await self.s.execute(sa.delete(Setting).where(Setting.key == key))

    async def delete_older(self, prefix: str, before: datetime) -> int:
        """D-61: rows under ``prefix`` last written before ``before`` (RETURNING, never
        rowcount)."""
        stmt = (
            sa.delete(Setting)
            .where(Setting.key.startswith(prefix, autoescape=True), Setting.updated_at < before)
            .returning(Setting.key)
        )
        return len((await self.s.execute(stmt)).all())

    async def keep_newest(self, prefix: str, limit: int) -> int:
        """D-61: only the ``limit`` most recently written rows under ``prefix`` stay."""
        under = Setting.key.startswith(prefix, autoescape=True)
        newest = (
            sa.select(Setting.key)
            .where(under)
            .order_by(Setting.updated_at.desc(), Setting.key)
            .limit(limit)
        )
        stmt = sa.delete(Setting).where(under, Setting.key.not_in(newest)).returning(Setting.key)
        return len((await self.s.execute(stmt)).all())


class LockRepo:
    """Lease locks (core): a crashed holder's lock simply expires."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def acquire(self, name: str, holder: str, now: datetime, ttl: timedelta) -> bool:
        stmt = _insert(self.s, Lock).values(
            name=name, holder=holder, acquired_at=now, expires_at=now + ttl
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["name"],
            set_={"holder": holder, "acquired_at": now, "expires_at": now + ttl},
            where=sa.or_(Lock.expires_at < now, Lock.holder == holder),
        ).returning(Lock.holder)
        row = (await self.s.execute(stmt)).first()
        return row is not None and row[0] == holder

    async def release(self, name: str, holder: str) -> None:
        await self.s.execute(sa.delete(Lock).where(Lock.name == name, Lock.holder == holder))

    async def holder(self, name: str, now: datetime) -> str | None:
        row = await self.s.get(Lock, name)
        if row is None or row.expires_at < now:
            return None
        return row.holder


class AdminRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def sync(self, admin_ids: Sequence[int], now: datetime) -> None:
        """``admins`` mirrors ``WANGER_RAPNEWS_ADMIN_IDS`` (the first id is the owner)."""
        wanted = {tid: ("owner" if i == 0 else "admin") for i, tid in enumerate(admin_ids)}
        for telegram_id, role in wanted.items():
            stmt = _insert(self.s, Admin).values(
                telegram_id=telegram_id, role=role, created_at=now, updated_at=now
            )
            await self.s.execute(
                stmt.on_conflict_do_update(
                    index_elements=["telegram_id"], set_={"role": role, "updated_at": now}
                )
            )
        await self.s.execute(sa.delete(Admin).where(Admin.telegram_id.not_in(list(wanted) or [0])))


class ChannelRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(self, channel_id: int) -> Channel | None:
        return await self.s.get(Channel, channel_id)

    async def by_chat_id(self, chat_id: int) -> Channel | None:
        return await self.s.scalar(sa.select(Channel).where(Channel.chat_id == chat_id))

    async def by_username(self, username: str) -> Channel | None:
        return await self.s.scalar(
            sa.select(Channel)
            .where(Channel.username == username.lower())
            .order_by(Channel.active.desc(), Channel.id.desc())
            .limit(1)
        )

    async def add(
        self,
        *,
        chat_id: int,
        role: ChannelRole,
        username: str | None,
        title: str | None,
        added_by: int | None,
        now: datetime,
    ) -> Channel | None:
        """None when the chat is already registered (in either role: UNIQUE chat_id)."""
        stmt = (
            _insert(self.s, Channel)
            .values(
                chat_id=chat_id,
                role=role.value,
                username=username.lower() if username else None,
                title=title,
                active=True,
                added_by=added_by,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=["chat_id"])
            .returning(Channel.id)
        )
        row = (await self.s.execute(stmt)).first()
        return None if row is None else await self.s.get(Channel, row[0])

    async def sources(self, *, active_only: bool = False) -> list[Channel]:
        stmt = sa.select(Channel).where(Channel.role == ChannelRole.SOURCE.value)
        if active_only:
            stmt = stmt.where(Channel.active.is_(True))
        return list((await self.s.scalars(stmt.order_by(Channel.id))).all())

    async def active_destination(self) -> Channel | None:
        return await self.s.scalar(
            sa.select(Channel)
            .where(Channel.role == ChannelRole.DESTINATION.value, Channel.active.is_(True))
            .order_by(Channel.id.desc())
            .limit(1)
        )

    async def destination_chat_ids(self) -> set[int]:
        """Every chat that is or ever was a destination (loop guard)."""
        rows = await self.s.scalars(
            sa.select(Channel.chat_id).where(Channel.role == ChannelRole.DESTINATION.value)
        )
        return set(rows)

    async def deactivate_destinations(self, except_id: int | None, now: datetime) -> None:
        stmt = sa.update(Channel).where(Channel.role == ChannelRole.DESTINATION.value)
        if except_id is not None:
            stmt = stmt.where(Channel.id != except_id)
        await self.s.execute(stmt.values(active=False, updated_at=now))

    async def active_destinations(self) -> list[tuple[Channel, DestinationSettings | None]]:
        """Phase 2 (D-26): every active destination with its settings, newest first — one per
        language (``destinations.py`` maps them to languages)."""
        stmt = (
            sa.select(Channel, DestinationSettings)
            .outerjoin(DestinationSettings, DestinationSettings.channel_id == Channel.id)
            .where(Channel.role == ChannelRole.DESTINATION.value, Channel.active.is_(True))
            .order_by(Channel.id.desc())
        )
        return [(channel, row) for channel, row in (await self.s.execute(stmt)).all()]

    async def deactivate(self, channel_ids: Sequence[int], now: datetime) -> None:
        if channel_ids:
            await self.s.execute(
                sa.update(Channel)
                .where(Channel.id.in_(list(channel_ids)))
                .values(active=False, updated_at=now)
            )

    async def source_settings(self, channel_id: int) -> SourceChannelSettings | None:
        return await self.s.get(SourceChannelSettings, channel_id)

    async def destination_settings(self, channel_id: int) -> DestinationSettings | None:
        return await self.s.get(DestinationSettings, channel_id)

    async def add_source_settings(self, row: SourceChannelSettings) -> None:
        self.s.add(row)
        await self.s.flush()

    async def add_destination_settings(self, row: DestinationSettings) -> None:
        self.s.add(row)
        await self.s.flush()


@dataclass(frozen=True, slots=True)
class NearCandidate:
    id: uuid.UUID
    simhash: int
    duplicate_of: uuid.UUID | None


class PostRepo:
    """``telegram_posts``: one row per Event (a post, or a whole album)."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(self, post_id: uuid.UUID) -> TelegramPost | None:
        return await self.s.get(TelegramPost, post_id)

    async def get_for_update(self, post_id: uuid.UUID) -> TelegramPost | None:
        """Row-locked on PostgreSQL (SQLite has one writer anyway)."""
        return await self.s.scalar(
            sa.select(TelegramPost).where(TelegramPost.id == post_id).with_for_update()
        )

    async def by_short_id(self, prefix: str, limit: int = 3) -> list[TelegramPost]:
        """Posts whose id starts with ``prefix`` (hex). The textual form of a UUID differs per
        backend (dashes), but its first 8 hex digits never contain one."""
        text = sa.cast(TelegramPost.id, sa.String)
        stmt = sa.select(TelegramPost).where(text.like(f"{prefix[:8]}%")).limit(limit)
        rows = list((await self.s.scalars(stmt)).all())
        return [r for r in rows if r.id.hex.startswith(prefix)]

    async def by_message(self, chat_id: int, message_id: int) -> TelegramPost | None:
        return await self.s.scalar(
            sa.select(TelegramPost).where(
                TelegramPost.chat_id == chat_id, TelegramPost.source_message_id == message_id
            )
        )

    async def by_album(self, chat_id: int, media_group_id: str) -> TelegramPost | None:
        return await self.s.scalar(
            sa.select(TelegramPost)
            .where(TelegramPost.chat_id == chat_id, TelegramPost.media_group_id == media_group_id)
            .with_for_update()
        )

    async def insert(self, values: dict[str, Any]) -> TelegramPost | None:
        """None when the message (or the album) is already stored: a re-delivered update."""
        stmt = (
            _insert(self.s, TelegramPost)
            .values(**values)
            .on_conflict_do_nothing()
            .returning(TelegramPost.id)
        )
        row = (await self.s.execute(stmt)).first()
        return None if row is None else await self.s.get(TelegramPost, row[0])

    async def expired_buffers(self, now: datetime, limit: int) -> list[TelegramPost]:
        stmt = (
            sa.select(TelegramPost)
            .where(
                TelegramPost.processing_status == PostStatus.BUFFERED.value,
                TelegramPost.buffer_until <= now,
            )
            .order_by(TelegramPost.buffer_until)
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def next_buffer_due(self) -> datetime | None:
        return await self.s.scalar(
            sa.select(sa.func.min(TelegramPost.buffer_until)).where(
                TelegramPost.processing_status == PostStatus.BUFFERED.value
            )
        )

    async def exact_match(
        self, content_hash: str, since: datetime, exclude: uuid.UUID, scene: str | None = None
    ) -> TelegramPost | None:
        """``scene`` (Phase 2, D-26): only posts for the same destination language — the same
        video in a Persian and a Russian source is news for both channels."""
        stmt = (
            sa.select(TelegramPost)
            .where(
                TelegramPost.content_hash == content_hash,
                TelegramPost.id != exclude,
                TelegramPost.created_at >= since,
                TelegramPost.processing_status.in_(SEEN_STATUSES),
            )
            .order_by(TelegramPost.created_at)
            .limit(1)
        )
        if scene is not None:
            stmt = stmt.where(TelegramPost.scene == scene)
        return await self.s.scalar(stmt)

    async def near_candidates(
        self, since: datetime, exclude: uuid.UUID, limit: int, scene: str | None = None
    ) -> list[NearCandidate]:
        stmt = (
            sa.select(TelegramPost.id, TelegramPost.simhash, TelegramPost.duplicate_of)
            .where(
                TelegramPost.simhash.is_not(None),
                TelegramPost.id != exclude,
                TelegramPost.created_at >= since,
                TelegramPost.processing_status.in_(SEEN_STATUSES),
            )
            .order_by(TelegramPost.created_at.desc())
            .limit(limit)
        )
        if scene is not None:
            stmt = stmt.where(TelegramPost.scene == scene)
        return [
            NearCandidate(id=r[0], simhash=int(r[1]), duplicate_of=r[2])
            for r in (await self.s.execute(stmt)).all()
            if r[1] is not None
        ]

    async def by_status(self, status: PostStatus, limit: int) -> list[TelegramPost]:
        stmt = (
            sa.select(TelegramPost)
            .where(TelegramPost.processing_status == status.value)
            .order_by(TelegramPost.created_at)
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def count_status(self, status: PostStatus) -> int:
        return int(
            await self.s.scalar(
                sa.select(sa.func.count())
                .select_from(TelegramPost)
                .where(TelegramPost.processing_status == status.value)
            )
            or 0
        )

    async def needing_cards(self, limit: int) -> list[TelegramPost]:
        """Posts waiting for a human whose review card was not sent for this version."""
        stmt = (
            sa.select(TelegramPost)
            .where(
                sa.or_(
                    TelegramPost.processing_status == PostStatus.PENDING_REVIEW.value,
                    TelegramPost.pending_edit.is_not(None),
                )
            )
            .order_by(TelegramPost.created_at)
            .limit(limit * 5)
        )
        out = []
        for post in (await self.s.scalars(stmt)).all():
            review = post.review or {}
            edit = post.pending_edit or {}
            if post.processing_status == PostStatus.PENDING_REVIEW.value:
                if review.get("cards_version") != post.content_version:
                    out.append(post)
            elif edit and edit.get("cards_version") != edit.get("version"):
                out.append(post)
            if len(out) >= limit:
                break
        return out

    async def status_counts(self, since: datetime | None = None) -> dict[str, int]:
        stmt = sa.select(TelegramPost.processing_status, sa.func.count()).group_by(
            TelegramPost.processing_status
        )
        if since is not None:
            stmt = stmt.where(TelegramPost.created_at >= since)
        return {str(k): int(v) for k, v in (await self.s.execute(stmt)).all()}

    async def counts_by_source(self, since: datetime) -> dict[int, dict[str, int]]:
        stmt = (
            sa.select(TelegramPost.chat_id, TelegramPost.processing_status, sa.func.count())
            .where(TelegramPost.created_at >= since)
            .group_by(TelegramPost.chat_id, TelegramPost.processing_status)
        )
        out: dict[int, dict[str, int]] = {}
        for chat_id, status, count in (await self.s.execute(stmt)).all():
            out.setdefault(int(chat_id), {})[str(status)] = int(count)
        return out

    async def last_published(self) -> TelegramPost | None:
        return await self.s.scalar(
            sa.select(TelegramPost)
            .where(TelegramPost.published_at.is_not(None))
            .order_by(TelegramPost.published_at.desc())
            .limit(1)
        )

    async def due_auto_approve(self, now: datetime, limit: int) -> list[uuid.UUID]:
        """Phase 5 (D-42): semi-automatic posts whose moment has come (still waiting)."""
        stmt = (
            sa.select(TelegramPost.id)
            .where(
                TelegramPost.processing_status == PostStatus.PENDING_REVIEW.value,
                TelegramPost.auto_approve_at.is_not(None),
                TelegramPost.auto_approve_at <= now,
            )
            .order_by(TelegramPost.auto_approve_at)
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())


class PublishedRepo:
    """``published_posts``: claim (unique key, committed) → send → record (core)."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(self, key: str) -> PublishedPost | None:
        return await self.s.scalar(
            sa.select(PublishedPost).where(PublishedPost.idempotency_key == key)
        )

    async def claim(
        self,
        *,
        key: str,
        post_id: uuid.UUID | None,
        kind: str,
        chat_id: int,
        method: str,
        now: datetime,
        max_attempts: int,
        mode_used: str | None = None,
        details: dict[str, Any] | None = None,
        article_id: uuid.UUID | None = None,
    ) -> PublishedPost | None:
        """Atomically take the right to send. None → already sent, uncertain, or held."""
        stmt = (
            _insert(self.s, PublishedPost)
            .values(
                idempotency_key=key,
                telegram_post_id=post_id,
                article_id=article_id,
                kind=kind,
                destination_chat_id=chat_id,
                destination_message_ids=[],
                mode_used=mode_used,
                method=method,
                status=SendStatus.CLAIMED.value,
                attempts=1,
                details=details,
                claimed_at=now,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
            .returning(PublishedPost.id)
        )
        # RETURNING, never rowcount: psycopg's async cursor reports -1 for this statement.
        inserted = (await self.s.execute(stmt)).first()
        if inserted is None:
            # A definite failure may be retried while attempts remain — still one claimant only.
            retried = await self.s.execute(
                sa.update(PublishedPost)
                .where(
                    PublishedPost.idempotency_key == key,
                    PublishedPost.status == SendStatus.FAILED.value,
                    PublishedPost.attempts < max_attempts,
                )
                .values(
                    status=SendStatus.CLAIMED.value,
                    claimed_at=now,
                    attempts=PublishedPost.attempts + 1,
                    method=method,
                    details=details,
                    updated_at=now,
                )
                .returning(PublishedPost.id)
            )
            if retried.first() is None:
                return None
        row = await self.get(key)
        if row is not None:
            await self.s.refresh(row)
        return row

    async def finish(
        self,
        row: PublishedPost,
        status: SendStatus,
        now: datetime,
        *,
        message_ids: list[int] | None = None,
        error: str | None = None,
        text: str | None = None,
        method: str | None = None,
        refund_attempt: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        row.status = status.value
        row.updated_at = now
        if message_ids is not None:
            row.destination_message_ids = message_ids
        if error is not None:
            row.error = error[:2000]
        if text is not None:
            row.text = text
        if method is not None:
            row.method = method
        if details is not None:
            row.details = {**(row.details or {}), **details}
        if refund_attempt and row.attempts > 0:
            row.attempts -= 1  # a 429 is not the message's fault
        if status is SendStatus.SENT:
            row.published_at = now
        await self.s.flush()

    async def reset_failed(self, post_id: uuid.UUID, now: datetime) -> int:
        """An admin's /retry: definite failures of this post get their attempts back (sent and
        uncertain sends are never touched — they may be in the channel)."""
        rows = await self.s.execute(
            sa.update(PublishedPost)
            .where(
                PublishedPost.telegram_post_id == post_id,
                PublishedPost.status == SendStatus.FAILED.value,
            )
            .values(attempts=0, updated_at=now)
            .returning(PublishedPost.id)
        )
        return len(rows.all())

    async def reset_failed_article(self, article_id: uuid.UUID, now: datetime) -> int:
        """/retry of an article: like ``reset_failed`` (never a sent or uncertain send)."""
        rows = await self.s.execute(
            sa.update(PublishedPost)
            .where(
                PublishedPost.article_id == article_id,
                PublishedPost.status == SendStatus.FAILED.value,
            )
            .values(attempts=0, updated_at=now)
            .returning(PublishedPost.id)
        )
        return len(rows.all())

    async def for_article(self, article_id: uuid.UUID) -> list[PublishedPost]:
        stmt = sa.select(PublishedPost).where(PublishedPost.article_id == article_id)
        return list((await self.s.scalars(stmt.order_by(PublishedPost.id))).all())

    async def set_text(self, row_id: int, text: str | None, now: datetime) -> None:
        await self.s.execute(
            sa.update(PublishedPost)
            .where(PublishedPost.id == row_id)
            .values(text=text, updated_at=now)
        )

    async def for_post(self, post_id: uuid.UUID, kind: str | None = None) -> list[PublishedPost]:
        stmt = sa.select(PublishedPost).where(PublishedPost.telegram_post_id == post_id)
        if kind is not None:
            stmt = stmt.where(PublishedPost.kind == kind)
        return list((await self.s.scalars(stmt.order_by(PublishedPost.id))).all())

    async def stale_claims(self, older_than: datetime) -> list[PublishedPost]:
        stmt = sa.select(PublishedPost).where(
            PublishedPost.status == SendStatus.CLAIMED.value,
            PublishedPost.claimed_at < older_than,
        )
        return list((await self.s.scalars(stmt)).all())

    async def count_sent_since(self, since: datetime) -> int:
        return int(
            await self.s.scalar(
                sa.select(sa.func.count())
                .select_from(PublishedPost)
                .where(
                    PublishedPost.status == SendStatus.SENT.value,
                    PublishedPost.published_at >= since,
                    PublishedPost.kind != SendKind.REPORT.value,  # D-59: an admin's chat
                )
            )
            or 0
        )


class BotMessageRepo:
    """Every message the bot put into a channel (loop guard)."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add(
        self, chat_id: int, message_ids: Iterable[int], published_id: int | None, now: datetime
    ) -> None:
        for message_id in message_ids:
            stmt = _insert(self.s, BotMessage).values(
                chat_id=chat_id,
                message_id=message_id,
                published_post_id=published_id,
                created_at=now,
            )
            await self.s.execute(stmt.on_conflict_do_nothing())

    async def exists(self, chat_id: int, message_id: int) -> bool:
        return await self.s.get(BotMessage, (chat_id, message_id)) is not None


class JobRepo:
    """``processing_jobs``: the queue. A job is claimed by compare-and-set on its status
    (``FOR UPDATE SKIP LOCKED`` on PostgreSQL), so two workers never run the same job."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(self, key: str) -> ProcessingJob | None:
        return await self.s.scalar(sa.select(ProcessingJob).where(ProcessingJob.job_key == key))

    async def enqueue(
        self,
        *,
        key: str,
        kind: str,
        post_id: uuid.UUID | None,
        now: datetime,
        max_attempts: int,
        run_after: datetime | None = None,
        details: dict[str, Any] | None = None,
        article_id: uuid.UUID | None = None,
    ) -> bool:
        """False when a job with this key exists (enqueueing twice is harmless)."""
        stmt = (
            _insert(self.s, ProcessingJob)
            .values(
                job_key=key,
                kind=kind,
                telegram_post_id=post_id,
                article_id=article_id,
                status=JobStatus.PENDING.value,
                attempts=0,
                max_attempts=max_attempts,
                run_after=run_after or now,
                details=details,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=["job_key"])
            .returning(ProcessingJob.id)
        )
        return (await self.s.execute(stmt)).first() is not None

    async def reset(self, key: str, now: datetime, *, max_attempts: int) -> bool:
        """Put a finished / dead job back in the queue (an admin's /approve or /retry)."""
        result = await self.s.execute(
            sa.update(ProcessingJob)
            .where(ProcessingJob.job_key == key)
            .values(
                status=JobStatus.PENDING.value,
                attempts=0,
                max_attempts=max_attempts,
                run_after=now,
                locked_by=None,
                locked_at=None,
                last_error=None,
                finished_at=None,
                updated_at=now,
            )
            .returning(ProcessingJob.id)
        )
        return result.first() is not None

    @staticmethod
    def _kinds(stmt: Any, kinds: Sequence[str] | None, exclude: Sequence[str]) -> Any:
        """Only these kinds / not these kinds (the worker leaves ``article`` jobs to the
        collector, D-22)."""
        if kinds is not None:
            stmt = stmt.where(ProcessingJob.kind.in_(list(kinds)))
        if exclude:
            stmt = stmt.where(ProcessingJob.kind.not_in(list(exclude)))
        return stmt

    async def claim_due(
        self,
        now: datetime,
        worker: str,
        limit: int,
        *,
        kinds: Sequence[str] | None = None,
        exclude: Sequence[str] = (),
    ) -> list[ProcessingJob]:
        due = self._kinds(
            sa.select(ProcessingJob.id).where(
                ProcessingJob.status.in_([JobStatus.PENDING.value, JobStatus.FAILED.value]),
                ProcessingJob.run_after <= now,
            ),
            kinds,
            exclude,
        )
        due = (
            due.order_by(ProcessingJob.run_after, ProcessingJob.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        ids = list((await self.s.scalars(due)).all())
        claimed: list[ProcessingJob] = []
        for job_id in ids:
            result = await self.s.execute(
                sa.update(ProcessingJob)
                .where(
                    ProcessingJob.id == job_id,
                    ProcessingJob.status.in_([JobStatus.PENDING.value, JobStatus.FAILED.value]),
                )
                .values(
                    status=JobStatus.RUNNING.value,
                    locked_by=worker,
                    locked_at=now,
                    attempts=ProcessingJob.attempts + 1,
                    updated_at=now,
                )
                .returning(ProcessingJob.id)
            )
            if result.first() is not None:
                job = await self.s.get(ProcessingJob, job_id)
                if job is not None:
                    await self.s.refresh(job)
                    claimed.append(job)
        return claimed

    async def done(self, job_id: int, now: datetime, details: dict[str, Any] | None) -> None:
        await self.s.execute(
            sa.update(ProcessingJob)
            .where(ProcessingJob.id == job_id)
            .values(
                status=JobStatus.DONE.value,
                locked_by=None,
                locked_at=None,
                finished_at=now,
                updated_at=now,
                details=details,
            )
        )

    async def retry(
        self, job_id: int, now: datetime, run_after: datetime, error: str, *, refund: bool
    ) -> None:
        values: dict[str, Any] = {
            "status": JobStatus.FAILED.value,
            "locked_by": None,
            "locked_at": None,
            "run_after": run_after,
            "last_error": error[:2000],
            "updated_at": now,
        }
        if refund:  # waiting (pause, rate limit) does not use up an attempt
            values["attempts"] = sa.case(
                (ProcessingJob.attempts > 0, ProcessingJob.attempts - 1), else_=0
            )
        await self.s.execute(
            sa.update(ProcessingJob).where(ProcessingJob.id == job_id).values(**values)
        )

    async def dead(self, job_id: int, now: datetime, error: str) -> None:
        await self.s.execute(
            sa.update(ProcessingJob)
            .where(ProcessingJob.id == job_id)
            .values(
                status=JobStatus.DEAD.value,
                locked_by=None,
                locked_at=None,
                last_error=error[:2000],
                finished_at=now,
                updated_at=now,
            )
        )

    async def count_with_prefix(self, prefix: str) -> int:
        """D-56: jobs whose key starts with ``prefix`` (the edits of one item read again)."""
        stmt = sa.select(sa.func.count(ProcessingJob.id)).where(
            ProcessingJob.job_key.startswith(prefix, autoescape=True)
        )
        return int((await self.s.scalar(stmt)) or 0)

    async def cancel_for_post(self, post_id: uuid.UUID, kind: str, now: datetime) -> None:
        await self.s.execute(
            sa.update(ProcessingJob)
            .where(
                ProcessingJob.telegram_post_id == post_id,
                ProcessingJob.kind == kind,
                ProcessingJob.status.in_([JobStatus.PENDING.value, JobStatus.FAILED.value]),
            )
            .values(
                status=JobStatus.DONE.value,
                finished_at=now,
                updated_at=now,
                details={"cancelled": True},
            )
        )

    async def cancel_for_article(self, article_id: uuid.UUID, kind: str, now: datetime) -> None:
        await self.s.execute(
            sa.update(ProcessingJob)
            .where(
                ProcessingJob.article_id == article_id,
                ProcessingJob.kind == kind,
                ProcessingJob.status.in_([JobStatus.PENDING.value, JobStatus.FAILED.value]),
            )
            .values(
                status=JobStatus.DONE.value,
                finished_at=now,
                updated_at=now,
                details={"cancelled": True},
            )
        )

    async def wake(self, kind: str, now: datetime) -> None:
        """Waiting jobs of this kind may run at once (a destination was set, /resume)."""
        await self.s.execute(
            sa.update(ProcessingJob)
            .where(
                ProcessingJob.kind == kind,
                ProcessingJob.status.in_([JobStatus.PENDING.value, JobStatus.FAILED.value]),
                ProcessingJob.run_after > now,
            )
            .values(run_after=now, updated_at=now)
        )

    async def wake_waiting(self, kind: str, reason: str, now: datetime) -> None:
        """D-51: the jobs of this kind that wait for this (a ``Deferred``'s reason) may run at
        once — unlike ``wake``, the other waits (a pause, a rate limit, the AI) are kept."""
        await self.s.execute(
            sa.update(ProcessingJob)
            .where(
                ProcessingJob.kind == kind,
                ProcessingJob.status == JobStatus.FAILED.value,
                ProcessingJob.last_error == reason,
                ProcessingJob.run_after > now,
            )
            .values(run_after=now, updated_at=now)
        )

    async def stuck(self, older_than: datetime) -> list[ProcessingJob]:
        stmt = sa.select(ProcessingJob).where(
            ProcessingJob.status == JobStatus.RUNNING.value, ProcessingJob.locked_at < older_than
        )
        return list((await self.s.scalars(stmt)).all())

    async def by_status(self, status: JobStatus, limit: int) -> list[ProcessingJob]:
        stmt = (
            sa.select(ProcessingJob)
            .where(ProcessingJob.status == status.value)
            .order_by(ProcessingJob.updated_at.desc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def next_due(
        self, *, kinds: Sequence[str] | None = None, exclude: Sequence[str] = ()
    ) -> datetime | None:
        stmt = sa.select(sa.func.min(ProcessingJob.run_after)).where(
            ProcessingJob.status.in_([JobStatus.PENDING.value, JobStatus.FAILED.value])
        )
        result: datetime | None = await self.s.scalar(self._kinds(stmt, kinds, exclude))
        return result

    async def counts(self) -> dict[str, int]:
        stmt = sa.select(ProcessingJob.status, sa.func.count()).group_by(ProcessingJob.status)
        return {str(k): int(v) for k, v in (await self.s.execute(stmt)).all()}

    async def waiting_publish(self) -> int:
        return int(
            await self.s.scalar(
                sa.select(sa.func.count())
                .select_from(ProcessingJob)
                .where(
                    ProcessingJob.kind == "publish",
                    ProcessingJob.status.in_(
                        [JobStatus.PENDING.value, JobStatus.FAILED.value, JobStatus.RUNNING.value]
                    ),
                )
            )
            or 0
        )


class AIRunRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add(self, run: AIRun) -> None:
        self.s.add(run)
        await self.s.flush()

    async def count_calls_since(
        self,
        since: datetime,
        provider: str,
        *,
        only: Sequence[str] = (),
        exclude: Sequence[str] = (),
    ) -> int:
        """Calls that reached the provider (the daily budget, D-21): not the ones refused
        before an answer (``unavailable``, ``quota``). Phase 3: ``only`` / ``exclude`` count
        some operations (the embedding model has a quota of its own)."""
        stmt = (
            sa.select(sa.func.count())
            .select_from(AIRun)
            .where(
                AIRun.created_at >= since,
                AIRun.provider == provider,
                AIRun.status.in_(["ok", "error", "blocked"]),
            )
        )
        if only:
            stmt = stmt.where(AIRun.operation.in_(list(only)))
        if exclude:
            stmt = stmt.where(AIRun.operation.not_in(list(exclude)))
        return int(await self.s.scalar(stmt) or 0)

    async def for_article(self, article_id: uuid.UUID, limit: int = 50) -> list[AIRun]:
        stmt = (
            sa.select(AIRun).where(AIRun.article_id == article_id).order_by(AIRun.id).limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())


class LogRepo:
    """``system_logs``: the per-post log (spec acceptance 13) and important events."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add(
        self,
        event: str,
        now: datetime,
        *,
        level: str = "info",
        post_id: uuid.UUID | None = None,
        article_id: uuid.UUID | None = None,
        **context: Any,
    ) -> None:
        self.s.add(
            SystemLog(
                created_at=now,
                level=level,
                event=event[:100],
                telegram_post_id=post_id,
                article_id=article_id,
                context=_jsonable(context) or None,
            )
        )
        await self.s.flush()

    async def for_article(self, article_id: uuid.UUID, limit: int = 50) -> list[SystemLog]:
        stmt = (
            sa.select(SystemLog)
            .where(SystemLog.article_id == article_id)
            .order_by(SystemLog.id)
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def for_post(self, post_id: uuid.UUID, limit: int = 50) -> list[SystemLog]:
        stmt = (
            sa.select(SystemLog)
            .where(SystemLog.telegram_post_id == post_id)
            .order_by(SystemLog.id)
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def recent(self, levels: Sequence[str], limit: int) -> list[SystemLog]:
        stmt = (
            sa.select(SystemLog)
            .where(SystemLog.level.in_(list(levels)))
            .order_by(SystemLog.id.desc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items() if v is not None}
    if isinstance(value, list | tuple | set):
        return [_jsonable(v) for v in value]
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str | int | float | bool) or value is None:
        return value
    return str(value)


class UpdateRepo:
    """``telegram_updates``: stored BEFORE getUpdates confirms them (core)."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def store(
        self,
        payload: dict[str, Any],
        *,
        kind: str,
        chat_id: int | None,
        via: str,
        now: datetime,
    ) -> bool:
        stmt = (
            _insert(self.s, TelegramUpdate)
            .values(
                update_id=int(payload["update_id"]),
                kind=kind,
                chat_id=chat_id,
                payload=payload,
                via=via,
                received_at=now,
            )
            .on_conflict_do_nothing(index_elements=["update_id"])
            .returning(TelegramUpdate.update_id)
        )
        return (await self.s.execute(stmt)).first() is not None

    async def pending(self, limit: int) -> list[tuple[int, dict[str, Any]]]:
        """Plain values: a rollback in one update must not expire the others (core)."""
        stmt = (
            sa.select(TelegramUpdate.update_id, TelegramUpdate.payload)
            .where(TelegramUpdate.processed_at.is_(None))
            .order_by(TelegramUpdate.update_id)
            .limit(limit)
        )
        return [(int(r[0]), dict(r[1])) for r in (await self.s.execute(stmt)).all()]

    async def mark(self, update_id: int, outcome: str, now: datetime) -> None:
        await self.s.execute(
            sa.update(TelegramUpdate)
            .where(TelegramUpdate.update_id == update_id)
            .values(processed_at=now, outcome=outcome[:64])
        )

    async def count_pending(self, *, exclude: int | None = None) -> int:
        """Updates not processed yet; ``exclude``: the one being answered now (``/status``)."""
        stmt = (
            sa.select(sa.func.count())
            .select_from(TelegramUpdate)
            .where(TelegramUpdate.processed_at.is_(None))
        )
        if exclude is not None:
            stmt = stmt.where(TelegramUpdate.update_id != exclude)
        return int(await self.s.scalar(stmt) or 0)


class MaintenanceRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def purge(
        self,
        *,
        updates_before: datetime,
        logs_before: datetime,
        jobs_before: datetime,
        health_before: datetime | None = None,
    ) -> dict[str, int]:
        out = {}
        if health_before is not None:
            out["source_health"] = await self._delete(
                sa.delete(SourceHealth).where(SourceHealth.fetched_at < health_before)
            )
        out["telegram_updates"] = await self._delete(
            sa.delete(TelegramUpdate).where(
                TelegramUpdate.processed_at.is_not(None),
                TelegramUpdate.received_at < updates_before,
            )
        )
        out["system_logs"] = await self._delete(
            sa.delete(SystemLog).where(SystemLog.created_at < logs_before)
        )
        out["processing_jobs"] = await self._delete(
            sa.delete(ProcessingJob).where(
                ProcessingJob.status == JobStatus.DONE.value,
                ProcessingJob.finished_at < jobs_before,
            )
        )
        return out

    async def _delete(self, stmt: Any) -> int:
        rows = (await self.s.execute(stmt.returning(sa.literal(1)))).all()
        return len(rows)


# ------------------------------------------------------------------ Phase 2: public sources


@dataclass(frozen=True, slots=True)
class HealthSummary:
    fetches: int
    failures: int
    new_items: int
    last_status: str | None


class SourceRepo:
    """``sources`` and ``source_health`` (public sources, Phase 2)."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(self, source_id: int) -> Source | None:
        return await self.s.get(Source, source_id)

    async def get_for_update(self, source_id: int) -> Source | None:
        return await self.s.scalar(
            sa.select(Source).where(Source.id == source_id).with_for_update()
        )

    async def by_url_key(self, url_key: str) -> Source | None:
        return await self.s.scalar(sa.select(Source).where(Source.url_key == url_key))

    async def add(self, values: dict[str, Any]) -> Source | None:
        """None when this URL is a source already (two admins adding it at once included)."""
        stmt = (
            _insert(self.s, Source)
            .values(**values)
            .on_conflict_do_nothing(index_elements=["url_key"])
            .returning(Source.id)
        )
        row = (await self.s.execute(stmt)).first()
        return None if row is None else await self.s.get(Source, row[0])

    async def all(self, *, active_only: bool = False) -> list[Source]:
        stmt = sa.select(Source)
        if active_only:
            stmt = stmt.where(Source.active.is_(True))
        return list((await self.s.scalars(stmt.order_by(Source.id))).all())

    @staticmethod
    def _fetchable(scenes: Sequence[str] | None = None) -> Any:
        """Active, and a web source only with the admin's terms confirmation (D-15). ``scenes``
        (D-26): only sources whose language has an active destination channel — nothing is
        read (or sent to an AI) for a channel that does not exist."""
        condition = sa.and_(
            Source.active.is_(True),
            sa.or_(Source.kind == SourceKind.RSS.value, Source.terms_ok.is_(True)),
        )
        if scenes is not None:
            condition = sa.and_(condition, Source.scene.in_(list(scenes)))
        return condition

    async def due(
        self, now: datetime, limit: int, scenes: Sequence[str] | None = None
    ) -> list[Source]:
        stmt = (
            sa.select(Source)
            .where(
                self._fetchable(scenes),
                sa.or_(Source.next_fetch_at.is_(None), Source.next_fetch_at <= now),
            )
            .order_by(Source.priority.desc(), Source.next_fetch_at, Source.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return list((await self.s.scalars(stmt)).all())

    async def next_due(self, scenes: Sequence[str] | None = None) -> datetime | None:
        """The next fetch time; a source never fetched is due now (None → nothing to fetch)."""
        never = await self.s.scalar(
            sa.select(sa.func.count())
            .select_from(Source)
            .where(self._fetchable(scenes), Source.next_fetch_at.is_(None))
        )
        if never:
            return datetime.min.replace(tzinfo=UTC)
        result: datetime | None = await self.s.scalar(
            sa.select(sa.func.min(Source.next_fetch_at)).where(self._fetchable(scenes))
        )
        return result

    async def add_health(self, row: SourceHealth) -> None:
        self.s.add(row)
        await self.s.flush()

    async def health(self, since: datetime) -> dict[int, HealthSummary]:
        stmt = (
            sa.select(
                SourceHealth.source_id,
                sa.func.count(),
                sa.func.sum(sa.case((SourceHealth.status.in_(["ok", "not_modified"]), 0), else_=1)),
                sa.func.sum(SourceHealth.new_items),
            )
            .where(SourceHealth.fetched_at >= since)
            .group_by(SourceHealth.source_id)
        )
        out: dict[int, HealthSummary] = {}
        for source_id, fetches, failures, new in (await self.s.execute(stmt)).all():
            out[int(source_id)] = HealthSummary(
                int(fetches), int(failures or 0), int(new or 0), None
            )
        last = (
            sa.select(SourceHealth.source_id, SourceHealth.status)
            .where(SourceHealth.fetched_at >= since)
            .order_by(SourceHealth.source_id, SourceHealth.id.desc())
        )
        seen: set[int] = set()
        for source_id, status in (await self.s.execute(last)).all():
            key = int(source_id)
            if key in seen or key not in out:
                continue
            seen.add(key)
            item = out[key]
            out[key] = HealthSummary(item.fetches, item.failures, item.new_items, str(status))
        return out

    async def recent_health(self, source_id: int, limit: int = 5) -> list[SourceHealth]:
        stmt = (
            sa.select(SourceHealth)
            .where(SourceHealth.source_id == source_id)
            .order_by(SourceHealth.id.desc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())


class ArticleRepo:
    """``articles``: public-source items (Phase 2). Same shapes as ``PostRepo``."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(self, article_id: uuid.UUID) -> Article | None:
        return await self.s.get(Article, article_id)

    async def get_for_update(self, article_id: uuid.UUID) -> Article | None:
        return await self.s.scalar(
            sa.select(Article).where(Article.id == article_id).with_for_update()
        )

    async def by_short_id(self, prefix: str, limit: int = 3) -> list[Article]:
        text = sa.cast(Article.id, sa.String)
        stmt = sa.select(Article).where(text.like(f"{prefix[:8]}%")).limit(limit)
        rows = list((await self.s.scalars(stmt)).all())
        return [r for r in rows if r.id.hex.startswith(prefix)]

    async def by_url_key(self, url_key: str) -> Article | None:
        return await self.s.scalar(sa.select(Article).where(Article.url_key == url_key))

    async def known_url_keys(self, keys: Iterable[str]) -> set[str]:
        wanted = list(dict.fromkeys(keys))
        if not wanted:
            return set()
        rows = await self.s.scalars(sa.select(Article.url_key).where(Article.url_key.in_(wanted)))
        return set(rows.all())

    async def insert(self, values: dict[str, Any]) -> Article | None:
        """None when the article is stored already (same canonical URL, or the same guid of the
        same source): a feed repeats its entries on every fetch."""
        stmt = (
            _insert(self.s, Article).values(**values).on_conflict_do_nothing().returning(Article.id)
        )
        row = (await self.s.execute(stmt)).first()
        return None if row is None else await self.s.get(Article, row[0])

    async def exact_match(
        self, content_hash: str, since: datetime, exclude: uuid.UUID, scene: str | None = None
    ) -> Article | None:
        """``scene`` (D-26): only articles for the same destination language."""
        stmt = (
            sa.select(Article)
            .where(
                Article.content_hash == content_hash,
                Article.id != exclude,
                Article.created_at >= since,
                Article.status.in_(SEEN_ARTICLE_STATUSES),
            )
            .order_by(Article.created_at)
            .limit(1)
        )
        if scene is not None:
            stmt = stmt.where(Article.scene == scene)
        return await self.s.scalar(stmt)

    async def near_candidates(
        self, since: datetime, exclude: uuid.UUID, limit: int, scene: str | None = None
    ) -> list[NearCandidate]:
        stmt = (
            sa.select(Article.id, Article.simhash, Article.duplicate_of)
            .where(
                Article.simhash.is_not(None),
                Article.id != exclude,
                Article.created_at >= since,
                Article.status.in_(SEEN_ARTICLE_STATUSES),
            )
            .order_by(Article.created_at.desc())
            .limit(limit)
        )
        if scene is not None:
            stmt = stmt.where(Article.scene == scene)
        return [
            NearCandidate(id=r[0], simhash=int(r[1]), duplicate_of=r[2])
            for r in (await self.s.execute(stmt)).all()
            if r[1] is not None
        ]

    async def by_status(self, status: ArticleStatus, limit: int) -> list[Article]:
        stmt = (
            sa.select(Article)
            .where(Article.status == status.value)
            .order_by(Article.created_at)
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def count_status(self, status: ArticleStatus) -> int:
        return int(
            await self.s.scalar(
                sa.select(sa.func.count())
                .select_from(Article)
                .where(Article.status == status.value)
            )
            or 0
        )

    async def needing_cards(self, limit: int) -> list[Article]:
        """Articles waiting for a human whose review card was not sent yet."""
        stmt = (
            sa.select(Article)
            .where(Article.status == ArticleStatus.PENDING_REVIEW.value)
            .order_by(Article.created_at)
            .limit(limit * 5)
        )
        out = [a for a in (await self.s.scalars(stmt)).all() if not (a.review or {}).get("cards")]
        return out[:limit]

    async def status_counts(self, since: datetime | None = None) -> dict[str, int]:
        stmt = sa.select(Article.status, sa.func.count()).group_by(Article.status)
        if since is not None:
            stmt = stmt.where(Article.created_at >= since)
        return {str(k): int(v) for k, v in (await self.s.execute(stmt)).all()}

    async def counts_by_source(self, since: datetime) -> dict[int, dict[str, int]]:
        stmt = (
            sa.select(Article.source_id, Article.status, sa.func.count())
            .where(Article.created_at >= since, Article.source_id.is_not(None))
            .group_by(Article.source_id, Article.status)
        )
        out: dict[int, dict[str, int]] = {}
        for source_id, status, count in (await self.s.execute(stmt)).all():
            if source_id is not None:
                out.setdefault(int(source_id), {})[str(status)] = int(count)
        return out

    async def recent_for_source(self, source_id: int, limit: int) -> list[Article]:
        stmt = (
            sa.select(Article)
            .where(Article.source_id == source_id)
            .order_by(Article.created_at.desc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def last_published(self) -> Article | None:
        return await self.s.scalar(
            sa.select(Article)
            .where(Article.published_at.is_not(None))
            .order_by(Article.published_at.desc())
            .limit(1)
        )

    async def due_auto_approve(self, now: datetime, limit: int) -> list[uuid.UUID]:
        """Phase 5 (D-42): semi-automatic articles whose moment has come (still waiting)."""
        stmt = (
            sa.select(Article.id)
            .where(
                Article.status == ArticleStatus.PENDING_REVIEW.value,
                Article.auto_approve_at.is_not(None),
                Article.auto_approve_at <= now,
            )
            .order_by(Article.auto_approve_at)
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())


class AITextRepo:
    """``translations`` and ``summaries``: every AI text with its model and prompt (D-24)."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add_translation(self, row: Translation) -> None:
        self.s.add(row)
        await self.s.flush()

    async def add_summary(self, row: Summary) -> None:
        self.s.add(row)
        await self.s.flush()

    async def summaries_for_article(self, article_id: uuid.UUID) -> list[Summary]:
        stmt = sa.select(Summary).where(Summary.article_id == article_id).order_by(Summary.id)
        return list((await self.s.scalars(stmt)).all())

    async def translations_for_article(self, article_id: uuid.UUID) -> list[Translation]:
        stmt = (
            sa.select(Translation)
            .where(Translation.article_id == article_id)
            .order_by(Translation.id)
        )
        return list((await self.s.scalars(stmt)).all())


class TerminologyRepo:
    """``terminology``: the admins' terms (they win over config/terminology.yaml, D-23)."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def all(self, language: str | None = None) -> list[TerminologyTerm]:
        """Every language's terms, or one language's (D-62)."""
        stmt = sa.select(TerminologyTerm).order_by(
            TerminologyTerm.language, TerminologyTerm.term_key
        )
        if language is not None:
            stmt = stmt.where(TerminologyTerm.language == language)
        rows = await self.s.scalars(stmt)
        return list(rows.all())

    async def get(self, term_key: str, language: str = "fa") -> TerminologyTerm | None:
        return await self.s.scalar(
            sa.select(TerminologyTerm).where(
                TerminologyTerm.term_key == term_key, TerminologyTerm.language == language
            )
        )

    async def upsert(
        self,
        *,
        term: str,
        term_key: str,
        fa: str,
        note: str | None,
        active: bool,
        by: int | None,
        now: datetime,
        language: str = "fa",
    ) -> None:
        stmt = (
            _insert(self.s, TerminologyTerm)
            .values(
                language=language,
                term=term,
                term_key=term_key,
                fa=fa,
                note=note,
                active=active,
                updated_by=by,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=["language", "term_key"],
                set_={
                    "term": term,
                    "fa": fa,
                    "note": note,
                    "active": active,
                    "updated_by": by,
                    "updated_at": now,
                },
            )
        )
        await self.s.execute(stmt)


class Repos:
    """One unit of work: every repository on one session (one transaction)."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.settings = SettingsRepo(session)
        self.locks = LockRepo(session)
        self.admins = AdminRepo(session)
        self.channels = ChannelRepo(session)
        self.posts = PostRepo(session)
        self.published = PublishedRepo(session)
        self.bot_messages = BotMessageRepo(session)
        self.jobs = JobRepo(session)
        self.ai_runs = AIRunRepo(session)
        self.logs = LogRepo(session)
        self.updates = UpdateRepo(session)
        self.maintenance = MaintenanceRepo(session)
        self.sources = SourceRepo(session)
        self.articles = ArticleRepo(session)
        self.ai_texts = AITextRepo(session)
        self.terms = TerminologyRepo(session)
        # Phase 3 (repositories_intel.py)
        self.artists = ArtistRepo(session)
        self.labels = LabelRepo(session)
        self.works = WorkRepo(session)
        self.events = EventRepo(session)
        self.embeddings = EmbeddingRepo(session)
        # Phase 4
        self.rap = RapRepo(session)
        # Phase 5 (repositories_review.py)
        self.corrections = CorrectionRepo(session)
        self.reports = ReportRepo(session)
        # Phase 6 (repositories_routing.py)
        self.routes = RouteRepo(session)
        self.copies = CopyRepo(session)
        self.feed = FeedRepo(session)
        # Phase 6: the web dashboard's read-only queries (repositories_dashboard.py, D-49)
        self.dashboard = DashboardRepo(session)

    async def flush(self) -> None:
        await self.session.flush()
