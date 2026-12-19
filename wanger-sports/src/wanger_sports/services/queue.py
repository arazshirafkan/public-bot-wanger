"""QUEUE stage: ``new`` (fresh, classified, not a duplicate) → the next stage's job.

Phase 2 with AI active (enabled and a key): ``ai_pending`` + an AI job (Persian summary first).
Without AI (Phase 1 path): ``queued`` + a publish job (original title; the test channel only).
Jobs live in ``processing_jobs`` (claimed with ``FOR UPDATE SKIP LOCKED``).
"""

from __future__ import annotations

from wanger_sports.config.models import AppConfig
from wanger_sports.db.repositories import Repositories
from wanger_sports.domain.enums import ArticleStatus, Stage
from wanger_sports.services.context import RunContext

BATCH = 200


class QueueService:
    def __init__(
        self,
        config: AppConfig,
        *,
        ai_active: bool = False,
        sports_off: frozenset[str] = frozenset(),
    ) -> None:
        self._cfg = config
        self._ai = ai_active
        self._off = sports_off  # Phase 6: /sports off ID (no AI call, never published)

    async def run(self, repos: Repositories, ctx: RunContext) -> dict[str, int]:
        counts: dict[str, int] = {}
        while True:
            batch = await repos.articles.by_status(ArticleStatus.NEW, BATCH)
            if not batch:
                break
            for article in batch:
                now = ctx.now()
                source = self._cfg.source(article.source_id)
                priority = source.priority if source else 50
                if (article.sport or "other") in self._off:
                    await repos.articles.set_status(
                        article, ArticleStatus.SKIPPED, now, "sport switched off (/sports)"
                    )
                    counts["off"] = counts.get("off", 0) + 1
                    continue
                if self._ai:
                    await repos.articles.set_status(
                        article, ArticleStatus.AI_PENDING, now, "waiting for the AI"
                    )
                    await repos.jobs.enqueue(article.id, Stage.AI, now, priority)
                else:
                    await repos.articles.set_status(article, ArticleStatus.QUEUED, now, "queued")
                    await repos.jobs.enqueue(article.id, Stage.PUBLISH, now, priority)
                sport = article.sport or "other"
                counts[sport] = counts.get(sport, 0) + 1
            await repos.commit()
        return counts
