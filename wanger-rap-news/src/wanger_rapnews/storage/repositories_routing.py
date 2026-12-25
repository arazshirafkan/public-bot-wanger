"""Phase 6 repositories (docs/DECISIONS.md D-47 … D-50): routed channels and their copies, and the
mother bot's event feed. SQL lives only in the ``storage/repositories*.py`` files (code rule)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from wanger_rapnews.enums import (
    ArticleStatus,
    CopyStatus,
    CorrectionStatus,
    PostStatus,
    SendKind,
    SendStatus,
)
from wanger_rapnews.storage.models import (
    Article,
    Channel,
    Correction,
    DestinationSettings,
    Event,
    EventMember,
    PublishedPost,
    Route,
    RouteCopy,
    TelegramPost,
)


def _insert(session: AsyncSession, table: Any) -> Any:
    """INSERT … ON CONFLICT for both dialects (the same helper as ``repositories.py``; a copy,
    because that module imports this one)."""
    name = session.get_bind().dialect.name
    if name == "postgresql":
        return postgresql.insert(table)
    if name == "sqlite":
        return sqlite.insert(table)
    raise RuntimeError(f"unsupported database dialect: {name}")


def item_key(*, post_id: uuid.UUID | None = None, article_id: uuid.UUID | None = None) -> str:
    """One string per item (``p:<uuid>`` / ``a:<uuid>``): dictionary keys and send keys."""
    if post_id is not None:
        return f"p:{post_id}"
    if article_id is not None:
        return f"a:{article_id}"
    raise ValueError("an item needs a post or an article id")


@dataclass(frozen=True, slots=True)
class Candidate:
    """A published item a route may copy, with its event's importance (Phase 4)."""

    post: TelegramPost | None
    article: Article | None
    importance: int | None

    @property
    def item(self) -> TelegramPost | Article:
        found = self.post or self.article
        assert found is not None
        return found

    @property
    def key(self) -> str:
        if self.post is not None:
            return item_key(post_id=self.post.id)
        assert self.article is not None
        return item_key(article_id=self.article.id)


class RouteRepo:
    """``routes`` (D-47): one rule per routed channel."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(self, route_id: int) -> Route | None:
        return await self.s.get(Route, route_id)

    async def for_channel(self, channel_id: int) -> Route | None:
        return await self.s.scalar(sa.select(Route).where(Route.channel_id == channel_id))

    async def add(self, route: Route) -> Route:
        self.s.add(route)
        await self.s.flush()
        return route

    async def listing(
        self, *, active_only: bool = False
    ) -> list[tuple[Route, Channel, DestinationSettings | None]]:
        stmt = (
            sa.select(Route, Channel, DestinationSettings)
            .join(Channel, Channel.id == Route.channel_id)
            .outerjoin(DestinationSettings, DestinationSettings.channel_id == Channel.id)
            .order_by(Route.id)
        )
        if active_only:
            stmt = stmt.where(Route.active.is_(True))
        return [(r, c, d) for r, c, d in (await self.s.execute(stmt)).all()]


class CopyRepo:
    """``route_copies`` (D-47, D-48): one copy of one item in one routed channel."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(self, copy_id: int) -> RouteCopy | None:
        return await self.s.get(RouteCopy, copy_id)

    async def get_for_update(self, copy_id: int) -> RouteCopy | None:
        return await self.s.scalar(
            sa.select(RouteCopy).where(RouteCopy.id == copy_id).with_for_update()
        )

    async def add(self, values: dict[str, Any]) -> int | None:
        """The new copy's id; None when this channel already has a copy of this item."""
        stmt = (_insert(self.s, RouteCopy).values(**values).on_conflict_do_nothing()).returning(
            RouteCopy.id
        )
        row = (await self.s.execute(stmt)).first()
        return None if row is None else int(row[0])

    async def existing(
        self, channel_id: int, post_ids: Sequence[uuid.UUID], article_ids: Sequence[uuid.UUID]
    ) -> set[str]:
        """The items this channel already has a copy of (whatever its status)."""
        out: set[str] = set()
        if post_ids:
            rows = await self.s.scalars(
                sa.select(RouteCopy.telegram_post_id).where(
                    RouteCopy.channel_id == channel_id,
                    RouteCopy.telegram_post_id.in_(list(post_ids)),
                )
            )
            out.update(item_key(post_id=r) for r in rows if r is not None)
        if article_ids:
            rows_a = await self.s.scalars(
                sa.select(RouteCopy.article_id).where(
                    RouteCopy.channel_id == channel_id,
                    RouteCopy.article_id.in_(list(article_ids)),
                )
            )
            out.update(item_key(article_id=r) for r in rows_a if r is not None)
        return out

    async def main_chats(
        self, post_ids: Sequence[uuid.UUID], article_ids: Sequence[uuid.UUID]
    ) -> dict[str, int]:
        """item → the chat its main messages went to (a channel never copies its own news)."""
        out: dict[str, int] = {}
        if post_ids:
            stmt = sa.select(
                PublishedPost.telegram_post_id, PublishedPost.destination_chat_id
            ).where(
                PublishedPost.kind == SendKind.POST.value,
                PublishedPost.status == SendStatus.SENT.value,
                PublishedPost.telegram_post_id.in_(list(post_ids)),
            )
            for post_id, chat_id in (await self.s.execute(stmt)).all():
                out.setdefault(item_key(post_id=post_id), int(chat_id))
        if article_ids:
            stmt_a = sa.select(PublishedPost.article_id, PublishedPost.destination_chat_id).where(
                PublishedPost.kind == SendKind.ARTICLE.value,
                PublishedPost.status == SendStatus.SENT.value,
                PublishedPost.article_id.in_(list(article_ids)),
            )
            for article_id, chat_id in (await self.s.execute(stmt_a)).all():
                out.setdefault(item_key(article_id=article_id), int(chat_id))
        return out

    async def candidates(
        self, scenes: Sequence[str], since: datetime, limit: int
    ) -> list[Candidate]:
        """Published, never withdrawn items of these scenes since ``since``, oldest first, with
        their event's importance."""
        if not scenes:
            return []
        posts = (
            sa.select(TelegramPost, Event.importance)
            .outerjoin(EventMember, EventMember.telegram_post_id == TelegramPost.id)
            .outerjoin(Event, Event.id == EventMember.event_id)
            .where(
                TelegramPost.processing_status == PostStatus.PUBLISHED.value,
                TelegramPost.published_at >= since,
                TelegramPost.withdrawn_at.is_(None),
                TelegramPost.scene.in_(list(scenes)),
            )
            .order_by(TelegramPost.published_at, TelegramPost.id)
            .limit(limit)
        )
        articles = (
            sa.select(Article, Event.importance)
            .outerjoin(EventMember, EventMember.article_id == Article.id)
            .outerjoin(Event, Event.id == EventMember.event_id)
            .where(
                Article.status == ArticleStatus.PUBLISHED.value,
                Article.published_at >= since,
                Article.withdrawn_at.is_(None),
                Article.scene.in_(list(scenes)),
            )
            .order_by(Article.published_at, Article.id)
            .limit(limit)
        )
        out = [Candidate(p, None, i) for p, i in (await self.s.execute(posts)).all()]
        out.extend(Candidate(None, a, i) for a, i in (await self.s.execute(articles)).all())
        out.sort(key=lambda c: (c.item.published_at or since, str(c.item.id)))
        return out[:limit]

    async def due(self, now: datetime, limit: int) -> list[int]:
        """Pending copies whose time has come, oldest first."""
        stmt = (
            sa.select(RouteCopy.id)
            .where(
                RouteCopy.status == CopyStatus.PENDING.value,
                sa.or_(RouteCopy.next_attempt_at.is_(None), RouteCopy.next_attempt_at <= now),
            )
            .order_by(RouteCopy.id)
            .limit(limit)
        )
        return [int(i) for i in (await self.s.scalars(stmt)).all()]

    async def to_withdraw(self, limit: int) -> list[int]:
        """Sent copies whose news was withdrawn (/correct … delete): they go too."""
        post_side = (
            sa.select(RouteCopy.id)
            .join(TelegramPost, TelegramPost.id == RouteCopy.telegram_post_id)
            .where(
                RouteCopy.status.in_([CopyStatus.SENT.value, CopyStatus.REVIEW.value,
                                      CopyStatus.PENDING.value]),
                TelegramPost.withdrawn_at.is_not(None),
            )
        )  # fmt: skip
        article_side = (
            sa.select(RouteCopy.id)
            .join(Article, Article.id == RouteCopy.article_id)
            .where(
                RouteCopy.status.in_([CopyStatus.SENT.value, CopyStatus.REVIEW.value,
                                      CopyStatus.PENDING.value]),
                Article.withdrawn_at.is_not(None),
            )
        )  # fmt: skip
        stmt = sa.union_all(post_side, article_side).limit(limit)
        return sorted(int(i) for i in (await self.s.scalars(stmt)).all())

    async def sent_since(self, since: datetime, limit: int) -> list[int]:
        """Sent copies young enough to follow their news (edits, «📌», «🚨», notes)."""
        stmt = (
            sa.select(RouteCopy.id)
            .where(RouteCopy.status == CopyStatus.SENT.value, RouteCopy.sent_at >= since)
            .order_by(RouteCopy.id)
            .limit(limit)
        )
        return [int(i) for i in (await self.s.scalars(stmt)).all()]

    async def sent_to(
        self, channel_id: int, start: datetime, end: datetime, *, after_start: bool = False
    ) -> list[RouteCopy]:
        """D-60: the copies a channel shows that were sent in [start, end] — (start, end] with
        ``after_start`` (the last brief) — oldest first; a withdrawn copy is not «sent»."""
        stmt = (
            sa.select(RouteCopy)
            .where(
                RouteCopy.channel_id == channel_id,
                RouteCopy.status == CopyStatus.SENT.value,
                RouteCopy.sent_at > start if after_start else RouteCopy.sent_at >= start,
                RouteCopy.sent_at <= end,
            )
            .order_by(RouteCopy.sent_at, RouteCopy.id)
        )
        return list((await self.s.scalars(stmt)).all())

    async def for_item(
        self, *, post_id: uuid.UUID | None = None, article_id: uuid.UUID | None = None
    ) -> list[RouteCopy]:
        stmt = sa.select(RouteCopy).order_by(RouteCopy.id)
        if post_id is not None:
            stmt = stmt.where(RouteCopy.telegram_post_id == post_id)
        else:
            stmt = stmt.where(RouteCopy.article_id == article_id)
        return list((await self.s.scalars(stmt)).all())

    async def counts(self) -> dict[tuple[int, str], int]:
        """(route id, status) → how many copies."""
        stmt = sa.select(RouteCopy.route_id, RouteCopy.status, sa.func.count()).group_by(
            RouteCopy.route_id, RouteCopy.status
        )
        return {(int(r), str(s)): int(n) for r, s, n in (await self.s.execute(stmt)).all()}

    async def counts_since(self, since: datetime) -> dict[str, int]:
        """status → copies made since (``/analytics``, the dashboard)."""
        stmt = (
            sa.select(RouteCopy.status, sa.func.count())
            .where(RouteCopy.created_at >= since)
            .group_by(RouteCopy.status)
        )
        return {str(s): int(n) for s, n in (await self.s.execute(stmt)).all()}

    async def recent(
        self, limit: int, *, status: str | None = None
    ) -> list[tuple[RouteCopy, Channel]]:
        stmt = (
            sa.select(RouteCopy, Channel)
            .join(Channel, Channel.id == RouteCopy.channel_id)
            .order_by(RouteCopy.id.desc())
            .limit(limit)
        )
        if status is not None:
            stmt = stmt.where(RouteCopy.status == status)
        return [(c, ch) for c, ch in (await self.s.execute(stmt)).all()]


class FeedRepo:
    """The mother bot's event feed (D-50). The cursor is (moment, id) of the last row delivered:
    a send counts from the moment it was SENT (``published_at``), so a send retried later is
    still seen; a correction from its last change (``updated_at``), when it is final."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def sent_after(
        self, cursor: tuple[datetime, int] | None, until: datetime, limit: int
    ) -> list[PublishedPost]:
        """SENT main, routed and daily sends after ``cursor``, at most until ``until``."""
        kinds = [SendKind.POST, SendKind.ARTICLE, SendKind.ROUTED, SendKind.DAILY]
        stmt = sa.select(PublishedPost).where(
            PublishedPost.status == SendStatus.SENT.value,
            PublishedPost.kind.in_([k.value for k in kinds]),
            PublishedPost.published_at.is_not(None),
            PublishedPost.published_at <= until,
        )
        if cursor is not None:
            moment, row_id = cursor
            stmt = stmt.where(
                sa.or_(
                    PublishedPost.published_at > moment,
                    sa.and_(PublishedPost.published_at == moment, PublishedPost.id > row_id),
                )
            )
        stmt = stmt.order_by(PublishedPost.published_at, PublishedPost.id).limit(limit)
        return list((await self.s.scalars(stmt)).all())

    async def corrections_after(
        self, cursor: tuple[datetime, int] | None, until: datetime, limit: int
    ) -> list[Correction]:
        """Corrections that reached the channel (done, or its fallback) after ``cursor``."""
        stmt = sa.select(Correction).where(
            Correction.status.in_([CorrectionStatus.DONE.value, CorrectionStatus.FALLBACK.value]),
            Correction.updated_at <= until,
        )
        if cursor is not None:
            moment, row_id = cursor
            stmt = stmt.where(
                sa.or_(
                    Correction.updated_at > moment,
                    sa.and_(Correction.updated_at == moment, Correction.id > row_id),
                )
            )
        stmt = stmt.order_by(Correction.updated_at, Correction.id).limit(limit)
        return list((await self.s.scalars(stmt)).all())

    async def channels(self, chat_ids: Sequence[int]) -> dict[int, Channel]:
        if not chat_ids:
            return {}
        stmt = sa.select(Channel).where(Channel.chat_id.in_(list(set(chat_ids))))
        return {c.chat_id: c for c in (await self.s.scalars(stmt)).all()}

    async def posts(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, TelegramPost]:
        if not ids:
            return {}
        stmt = sa.select(TelegramPost).where(TelegramPost.id.in_(list(set(ids))))
        return {p.id: p for p in (await self.s.scalars(stmt)).all()}

    async def articles(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Article]:
        if not ids:
            return {}
        stmt = sa.select(Article).where(Article.id.in_(list(set(ids))))
        return {a.id: a for a in (await self.s.scalars(stmt)).all()}
