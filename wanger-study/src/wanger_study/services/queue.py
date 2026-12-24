"""QUEUE stage: ``new`` (fresh, screened, not a duplicate) → ``ai_pending`` + an AI job, and an AI
job for every held item (it stays held; the owner's card then shows a Persian text). Without an AI:
``new`` → ``queued`` + a publish job, in the source's own words.

Jobs live in ``processing_jobs`` (claimed with ``FOR UPDATE SKIP LOCKED``).
"""

from __future__ import annotations

from wanger_study.config.models import AppConfig
from wanger_study.db.repositories import Repositories
from wanger_study.domain.enums import ArticleStatus, Stage
from wanger_study.services.context import RunContext

BATCH = 200


class QueueService:
    def __init__(self, config: AppConfig, *, ai_active: bool) -> None:
        self._cfg = config
        self._ai = ai_active

    async def run(self, repos: Repositories, ctx: RunContext) -> dict[str, int]:
        counts: dict[str, int] = {}
        status, stage = (
            (ArticleStatus.AI_PENDING, Stage.AI)
            if self._ai
            else (ArticleStatus.QUEUED, Stage.PUBLISH)
        )
        if self._ai:
            for article in await repos.articles.held_without_text(BATCH):
                await repos.jobs.enqueue(
                    article.id, Stage.AI, ctx.now(), self._priority(article.source_id)
                )
        while True:
            batch = await repos.articles.by_status(ArticleStatus.NEW, BATCH)
            if not batch and not self._ai:  # the key was removed: these must not wait for ever
                batch = await repos.articles.by_status(ArticleStatus.AI_PENDING, BATCH)
            if not batch:
                break
            for article in batch:
                now = ctx.now()
                await repos.articles.set_status(article, status, now, status.value)
                await repos.jobs.enqueue(article.id, stage, now, self._priority(article.source_id))
                category = article.category or "none"
                counts[category] = counts.get(category, 0) + 1
            await repos.commit()
        await repos.commit()
        return counts

    def _priority(self, source_id: str) -> int:
        source = self._cfg.source(source_id)
        return source.priority if source else 50
