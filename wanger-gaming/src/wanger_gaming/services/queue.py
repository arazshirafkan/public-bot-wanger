"""QUEUE stage: ``new`` (fresh, classified, not a duplicate) → the next stage.

With the AI: → ``ai_pending`` + an AI job, sensitive items (``held`` by the rules) too, because the
owner needs a text to decide on. Without an AI key: → ``queued`` + a publish job (Phase 1), and
sensitive items stay ``held``. Turning the AI on or off moves the waiting items along.
"""

from __future__ import annotations

from datetime import timedelta

from wanger_gaming.config.models import AppConfig
from wanger_gaming.db.repositories import Repositories
from wanger_gaming.db.tables import Article
from wanger_gaming.domain.enums import ArticleStatus, EventType, Stage
from wanger_gaming.services.context import RunContext
from wanger_gaming.services.editorial import verdict

BATCH = 200


class QueueService:
    def __init__(self, config: AppConfig) -> None:
        self._cfg = config

    def _priority(self, article: Article) -> int:
        source = self._cfg.source(article.source_id)
        return source.priority if source else 50

    def _ai_priority(self, article: Article) -> int:
        """Who gets the AI first when the quota is short: the source and the kind of news."""
        weight = self._cfg.editorial.weight(EventType(article.event_type))
        return round((self._priority(article) + weight) / 2)

    async def run(self, repos: Repositories, ctx: RunContext, *, ai: bool) -> dict[str, int]:
        since = ctx.now() - timedelta(hours=self._cfg.pipeline.publish.max_article_age_hours)
        for article in await repos.articles.by_status(ArticleStatus.AI_PENDING, BATCH):
            if article.effective_at < since:
                await repos.articles.set_status(
                    article, ArticleStatus.EXPIRED, ctx.now(), "too old before the AI got to it"
                )
        await repos.commit()
        counts: dict[str, int] = {}
        moved: list[Article] = []
        if ai:
            moved = await repos.articles.without_base_text(ArticleStatus.QUEUED, since, BATCH)
            held = await repos.articles.without_base_text(ArticleStatus.HELD, since, BATCH)
            moved += [a for a in held if (a.status_reason or "").startswith("sensitive:")]
        else:
            moved = await repos.articles.by_status(ArticleStatus.AI_PENDING, BATCH)
        await self._move(repos, ctx, moved, counts, ai=ai)
        while batch := await repos.articles.by_status(ArticleStatus.NEW, BATCH):
            await self._move(repos, ctx, batch, counts, ai=ai)
        return counts

    async def _move(
        self,
        repos: Repositories,
        ctx: RunContext,
        batch: list[Article],
        counts: dict[str, int],
        *,
        ai: bool,
    ) -> None:
        for article in batch:
            now = ctx.now()
            reason = str((article.classification or {}).get("reason") or "")
            ruled = verdict(self._cfg, article, EventType(article.event_type))
            if ruled.action == "skip":
                await repos.articles.set_status(
                    article, ArticleStatus.FILTERED, now, f"rule:{ruled.rule}"
                )
                continue
            if ai:
                await repos.articles.set_status(article, ArticleStatus.AI_PENDING, now, "queued")
                await repos.jobs.enqueue(
                    article.id, Stage.AI, now, self._ai_priority(article), reset=True
                )
            elif reason.startswith("sensitive:") or ruled.action:
                reason = reason if reason.startswith("sensitive:") else f"rule:{ruled.rule}"
                await repos.articles.set_status(article, ArticleStatus.HELD, now, reason)
                continue
            else:
                await repos.articles.set_status(article, ArticleStatus.QUEUED, now, "queued")
                await repos.jobs.enqueue(
                    article.id, Stage.PUBLISH, now, self._priority(article), reset=True
                )
            counts[article.event_type] = counts.get(article.event_type, 0) + 1
        await repos.commit()
