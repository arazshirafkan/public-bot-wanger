"""QUEUE stage: ``new`` (fresh, screened, not a duplicate) → ``queued`` + a pending publish job.

The publish job lives in ``processing_jobs`` (claimed with ``FOR UPDATE SKIP LOCKED``).
"""

from __future__ import annotations

from wanger_trade.config.models import AppConfig
from wanger_trade.db.repositories import Repositories
from wanger_trade.domain.enums import ArticleStatus, Stage
from wanger_trade.services.context import RunContext

BATCH = 200


class QueueService:
    def __init__(self, config: AppConfig) -> None:
        self._cfg = config

    async def run(self, repos: Repositories, ctx: RunContext) -> dict[str, int]:
        counts: dict[str, int] = {}
        while True:
            batch = await repos.articles.by_status(ArticleStatus.NEW, BATCH)
            if not batch:
                break
            for article in batch:
                now = ctx.now()
                source = self._cfg.source(article.source_id)
                await repos.articles.set_status(article, ArticleStatus.QUEUED, now, "queued")
                await repos.jobs.enqueue(
                    article.id, Stage.PUBLISH, now, source.priority if source else 50
                )
                market = article.market or "none"
                counts[market] = counts.get(market, 0) + 1
            await repos.commit()
        return counts
