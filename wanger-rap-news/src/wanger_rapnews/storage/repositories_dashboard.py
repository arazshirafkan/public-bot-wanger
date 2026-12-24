"""Phase 6 (docs/DECISIONS.md D-49): the web dashboard's read-only queries. Nothing here writes;
every list has a limit. SQL lives only in the ``storage/repositories*.py`` files (code rule)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from wanger_rapnews.enums import ArticleStatus, PostStatus, SendKind, SendStatus
from wanger_rapnews.storage.models import Article, Channel, PublishedPost, TelegramPost


class DashboardRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def recent_posts(self, limit: int, scene: str | None = None) -> list[TelegramPost]:
        """Published channel posts (withdrawn ones too), newest first."""
        stmt = sa.select(TelegramPost).where(
            TelegramPost.processing_status == PostStatus.PUBLISHED.value,
            TelegramPost.published_at.is_not(None),
        )
        if scene is not None:
            stmt = stmt.where(TelegramPost.scene == scene)
        stmt = stmt.order_by(TelegramPost.published_at.desc(), TelegramPost.id).limit(limit)
        return list((await self.s.scalars(stmt)).all())

    async def recent_articles(self, limit: int, scene: str | None = None) -> list[Article]:
        stmt = sa.select(Article).where(
            Article.status == ArticleStatus.PUBLISHED.value, Article.published_at.is_not(None)
        )
        if scene is not None:
            stmt = stmt.where(Article.scene == scene)
        stmt = stmt.order_by(Article.published_at.desc(), Article.id).limit(limit)
        return list((await self.s.scalars(stmt)).all())

    async def review_posts(self, limit: int) -> list[TelegramPost]:
        """Posts waiting for an admin: a new post's review or a source edit's (``pending_edit``)."""
        stmt = (
            sa.select(TelegramPost)
            .where(
                sa.or_(
                    TelegramPost.processing_status == PostStatus.PENDING_REVIEW.value,
                    TelegramPost.pending_edit.is_not(None),
                )
            )
            .order_by(TelegramPost.created_at, TelegramPost.id)
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def review_articles(self, limit: int) -> list[Article]:
        stmt = (
            sa.select(Article)
            .where(Article.status == ArticleStatus.PENDING_REVIEW.value)
            .order_by(Article.created_at, Article.id)
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def main_messages(
        self, post_ids: Sequence[uuid.UUID], article_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, tuple[int, list[int]]]:
        """item id → (chat, message ids) of its main send (for a link to the published news)."""
        out: dict[uuid.UUID, tuple[int, list[int]]] = {}
        wanted = [
            (SendKind.POST, PublishedPost.telegram_post_id, list(post_ids)),
            (SendKind.ARTICLE, PublishedPost.article_id, list(article_ids)),
        ]
        for kind, column, ids in wanted:
            if not ids:
                continue
            stmt = (
                sa.select(
                    column, PublishedPost.destination_chat_id, PublishedPost.destination_message_ids
                )
                .where(
                    PublishedPost.kind == kind.value,
                    PublishedPost.status == SendStatus.SENT.value,
                    column.in_(ids),
                )
                .order_by(PublishedPost.id)
            )
            for item_id, chat_id, message_ids in (await self.s.execute(stmt)).all():
                if item_id is not None and item_id not in out:
                    out[item_id] = (int(chat_id), [int(m) for m in message_ids or []])
        return out

    async def channels(self, chat_ids: Sequence[int]) -> dict[int, Channel]:
        if not chat_ids:
            return {}
        rows = await self.s.scalars(sa.select(Channel).where(Channel.chat_id.in_(list(chat_ids))))
        return {int(c.chat_id): c for c in rows.all()}
