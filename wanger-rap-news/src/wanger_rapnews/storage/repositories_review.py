"""Phase 5 repositories (docs/DECISIONS.md D-43 … D-46): corrections, and the read-only queries
of the daily brief, the weekly report, ``/analytics`` and ``/sourcehealth``. SQL lives only in
the ``storage/repositories*.py`` files (code rule)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from wanger_rapnews.enums import ArticleStatus, PostStatus, SendKind, SendStatus
from wanger_rapnews.storage.models import (
    AIRun,
    Article,
    Correction,
    Event,
    EventMember,
    PublishedPost,
    SourceHealth,
    SystemLog,
    TelegramPost,
)


class CorrectionRepo:
    """``corrections`` (spec §6): every correction of a published item."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add(self, row: Correction) -> Correction:
        self.s.add(row)
        await self.s.flush()
        return row

    async def get(self, correction_id: int) -> Correction | None:
        return await self.s.get(Correction, correction_id)

    async def recent(self, limit: int) -> list[Correction]:
        stmt = sa.select(Correction).order_by(Correction.id.desc()).limit(limit)
        return list((await self.s.scalars(stmt)).all())

    async def for_item(
        self, *, post_id: uuid.UUID | None = None, article_id: uuid.UUID | None = None
    ) -> list[Correction]:
        stmt = sa.select(Correction).order_by(Correction.id)
        if post_id is not None:
            stmt = stmt.where(Correction.telegram_post_id == post_id)
        else:
            stmt = stmt.where(Correction.article_id == article_id)
        return list((await self.s.scalars(stmt)).all())

    async def counts_since(self, since: datetime) -> dict[str, int]:
        """kind → how many (the weekly report, /analytics)."""
        stmt = (
            sa.select(Correction.kind, sa.func.count())
            .where(Correction.created_at >= since)
            .group_by(Correction.kind)
        )
        return {str(k): int(v) for k, v in (await self.s.execute(stmt)).all()}


@dataclass(frozen=True, slots=True)
class SentItem:
    """One published news in a channel: its first message (the daily brief links to it)."""

    post_id: uuid.UUID | None
    article_id: uuid.UUID | None
    chat_id: int
    message_id: int
    published_at: datetime


@dataclass(frozen=True, slots=True)
class FetchStats:
    """A site's reads in a window (``source_health``)."""

    fetches: int
    failures: int
    new_items: int
    last_ok_at: datetime | None
    #: failed reads in a row, newest first (0: the last read worked)
    streak: int
    last_error: str | None


class ReportRepo:
    """Read-only queries of the reports (D-44 … D-46): nothing here writes."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    # ---------------------------------------------------------------- the daily brief
    async def sent_items(
        self, chat_id: int, start: datetime, end: datetime, *, after_start: bool = False
    ) -> list[SentItem]:
        """The news a channel got in [start, end] — (start, end] with ``after_start`` (start is
        the last brief: what it listed is not listed again): one entry per post or article (its
        first message), oldest first. Edits, corrections, tests and briefs are not news."""
        stmt = (
            sa.select(PublishedPost)
            .where(
                PublishedPost.destination_chat_id == chat_id,
                PublishedPost.status == SendStatus.SENT.value,
                PublishedPost.kind.in_([SendKind.POST.value, SendKind.ARTICLE.value]),
                PublishedPost.published_at > start
                if after_start
                else PublishedPost.published_at >= start,
                PublishedPost.published_at <= end,
            )
            .order_by(PublishedPost.published_at, PublishedPost.id)
        )
        seen: set[tuple[str, uuid.UUID]] = set()
        out: list[SentItem] = []
        for row in (await self.s.scalars(stmt)).all():
            ids = list(row.destination_message_ids or [])
            if not ids or row.published_at is None:
                continue
            item = (
                ("post", row.telegram_post_id)
                if row.telegram_post_id is not None
                else ("article", row.article_id)
            )
            if item[1] is None or item in seen:
                continue
            seen.add((item[0], item[1]))
            out.append(
                SentItem(
                    post_id=row.telegram_post_id,
                    article_id=row.article_id,
                    chat_id=chat_id,
                    message_id=int(ids[0]),
                    published_at=row.published_at,
                )
            )
        return out

    async def last_brief(self, chat_id: int) -> datetime | None:
        """When the channel's last daily brief went out."""
        result: datetime | None = await self.s.scalar(
            sa.select(sa.func.max(PublishedPost.published_at)).where(
                PublishedPost.destination_chat_id == chat_id,
                PublishedPost.kind == SendKind.DAILY.value,
                PublishedPost.status == SendStatus.SENT.value,
            )
        )
        return result

    async def events(self, ids: Sequence[int]) -> dict[int, Event]:
        if not ids:
            return {}
        rows = await self.s.scalars(sa.select(Event).where(Event.id.in_(list(set(ids)))))
        return {e.id: e for e in rows.all()}

    # ---------------------------------------------------------------- analytics
    async def published_posts(self, start: datetime) -> list[TelegramPost]:
        stmt = sa.select(TelegramPost).where(
            TelegramPost.published_at >= start,
            TelegramPost.processing_status == PostStatus.PUBLISHED.value,
        )
        return list((await self.s.scalars(stmt)).all())

    async def published_articles(self, start: datetime) -> list[Article]:
        stmt = sa.select(Article).where(
            Article.published_at >= start, Article.status == ArticleStatus.PUBLISHED.value
        )
        return list((await self.s.scalars(stmt)).all())

    async def sent_by_chat(self, start: datetime) -> dict[int, dict[str, int]]:
        """chat → send kind → messages sent (every message the bot put in a channel)."""
        stmt = (
            sa.select(PublishedPost.destination_chat_id, PublishedPost.kind, sa.func.count())
            .where(
                PublishedPost.status == SendStatus.SENT.value,
                PublishedPost.published_at >= start,
                PublishedPost.kind != SendKind.REPORT.value,  # D-59: an admin's chat
            )
            .group_by(PublishedPost.destination_chat_id, PublishedPost.kind)
        )
        out: dict[int, dict[str, int]] = {}
        for chat_id, kind, count in (await self.s.execute(stmt)).all():
            out.setdefault(int(chat_id), {})[str(kind)] = int(count)
        return out

    async def log_counts(self, events: Sequence[str], start: datetime) -> dict[str, int]:
        """How many times each of these ``system_logs`` events happened since ``start``."""
        stmt = (
            sa.select(SystemLog.event, sa.func.count())
            .where(SystemLog.event.in_(list(events)), SystemLog.created_at >= start)
            .group_by(SystemLog.event)
        )
        return {str(k): int(v) for k, v in (await self.s.execute(stmt)).all()}

    async def ai_usage(self, start: datetime) -> dict[str, tuple[int, int, float]]:
        """operation → (calls, failed calls, cost in USD as the provider reported it)."""
        stmt = (
            sa.select(
                AIRun.operation,
                sa.func.count(),
                sa.func.sum(sa.case((AIRun.status == "ok", 0), else_=1)),
                sa.func.sum(AIRun.cost_usd),
            )
            .where(AIRun.created_at >= start)
            .group_by(AIRun.operation)
        )
        return {
            str(op): (int(calls), int(failed or 0), float(cost or 0.0))
            for op, calls, failed, cost in (await self.s.execute(stmt)).all()
        }

    async def top_events(self, start: datetime, scene: str | None, limit: int) -> list[Event]:
        """The most important events that reached a channel since ``start`` (merged ones are
        counted in the event they joined)."""
        stmt = (
            sa.select(Event)
            .where(
                Event.published_at >= start,
                Event.importance.is_not(None),
                Event.merged_into.is_(None),
            )
            .order_by(Event.importance.desc(), Event.id)
            .limit(limit)
        )
        if scene is not None:
            stmt = stmt.where(Event.scene == scene)
        return list((await self.s.scalars(stmt)).all())

    async def event_of_items(
        self, post_ids: Sequence[uuid.UUID], article_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, int]:
        """item id → its event (an item is in one event)."""
        out: dict[uuid.UUID, int] = {}
        if post_ids:
            stmt = sa.select(EventMember.telegram_post_id, EventMember.event_id).where(
                EventMember.telegram_post_id.in_(list(post_ids))
            )
            for item, event in (await self.s.execute(stmt)).all():
                if item is not None:
                    out[item] = int(event)
        if article_ids:
            stmt = sa.select(EventMember.article_id, EventMember.event_id).where(
                EventMember.article_id.in_(list(article_ids))
            )
            for item, event in (await self.s.execute(stmt)).all():
                if item is not None:
                    out[item] = int(event)
        return out

    # ---------------------------------------------------------------- source health
    async def fetch_stats(self, since: datetime) -> dict[int, FetchStats]:
        """Every site read since ``since``: counts, the last good read, the failure streak."""
        stmt = (
            sa.select(SourceHealth)
            .where(SourceHealth.fetched_at >= since)
            .order_by(SourceHealth.source_id, SourceHealth.id.desc())
        )
        rows: dict[int, list[SourceHealth]] = {}
        for row in (await self.s.scalars(stmt)).all():
            rows.setdefault(row.source_id, []).append(row)
        out: dict[int, FetchStats] = {}
        for source_id, reads in rows.items():
            ok = [r for r in reads if r.status in ("ok", "not_modified")]
            streak = 0
            for read in reads:  # newest first
                if read.status in ("ok", "not_modified"):
                    break
                streak += 1
            errors = [r.error for r in reads if r.error]
            out[source_id] = FetchStats(
                fetches=len(reads),
                failures=len(reads) - len(ok),
                new_items=sum(int(r.new_items or 0) for r in reads),
                last_ok_at=ok[0].fetched_at if ok else None,
                streak=streak,
                last_error=errors[0] if errors and streak else None,
            )
        return out

    async def last_ok_fetch(self) -> dict[int, datetime]:
        """Every site's last good read, however old (a site failing for weeks)."""
        stmt = (
            sa.select(SourceHealth.source_id, sa.func.max(SourceHealth.fetched_at))
            .where(SourceHealth.status.in_(["ok", "not_modified"]))
            .group_by(SourceHealth.source_id)
        )
        return {int(k): v for k, v in (await self.s.execute(stmt)).all() if v is not None}

    async def last_item_at(self) -> dict[int, datetime]:
        """source id → when its newest article arrived."""
        stmt = (
            sa.select(Article.source_id, sa.func.max(Article.created_at))
            .where(Article.source_id.is_not(None))
            .group_by(Article.source_id)
        )
        return {
            int(k): v
            for k, v in (await self.s.execute(stmt)).all()
            if k is not None and v is not None
        }

    async def channel_activity(self, since: datetime) -> dict[int, tuple[int, int]]:
        """source chat → (posts received, posts published) since ``since``."""
        stmt = (
            sa.select(
                TelegramPost.chat_id,
                sa.func.count(),
                sa.func.sum(
                    sa.case(
                        (TelegramPost.processing_status == PostStatus.PUBLISHED.value, 1),
                        else_=0,
                    )
                ),
            )
            .where(TelegramPost.created_at >= since)
            .group_by(TelegramPost.chat_id)
        )
        return {
            int(chat): (int(total), int(published or 0))
            for chat, total, published in (await self.s.execute(stmt)).all()
        }

    async def last_post_at(self) -> dict[int, datetime]:
        """source chat → when its newest post arrived."""
        stmt = sa.select(TelegramPost.chat_id, sa.func.max(TelegramPost.created_at)).group_by(
            TelegramPost.chat_id
        )
        return {int(k): v for k, v in (await self.s.execute(stmt)).all() if v is not None}
