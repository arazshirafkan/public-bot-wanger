"""QUEUE stage: stored items → the next stage's job.

With the AI active (enabled and a key): ``new`` and ``held`` → ``ai_pending`` + an AI job. A held
item gets its Persian text too, so its review card shows a finished post; the hold itself stays in
``article.classification`` and the route never lets it through alone.
Without AI: ``new`` → ``queued`` (the original headline, test channel only) and ``held`` → a review
card without Persian text. Items of a market the owner switched off are ``skipped``.
"""

from __future__ import annotations

from wanger_trade.config.models import AppConfig
from wanger_trade.db.repositories import Repositories
from wanger_trade.db.tables import Article
from wanger_trade.domain.enums import ArticleStatus, Stage
from wanger_trade.domain.freshness import too_old
from wanger_trade.services.context import RunContext

BATCH = 200


class QueueService:
    def __init__(self, config: AppConfig, *, ai_active: bool = False) -> None:
        self._cfg = config
        self._ai = ai_active

    async def run(self, repos: Repositories, ctx: RunContext) -> dict[str, int]:
        counts: dict[str, int] = {}
        for status in (ArticleStatus.NEW, ArticleStatus.HELD):
            while batch := await repos.articles.by_status(status, BATCH):
                for article in batch:
                    if await self._one(repos, ctx, article):
                        market = article.market or "none"
                        counts[market] = counts.get(market, 0) + 1
                await repos.commit()
        return counts

    async def _one(self, repos: Repositories, ctx: RunContext, article: Article) -> bool:
        now = ctx.now()
        articles = repos.articles
        if too_old(article.effective_at, now, self._cfg.pipeline.publish.max_article_age_hours):
            await articles.set_status(article, ArticleStatus.EXPIRED, now, "too old to prepare")
            return False
        if ctx.admin.market_off(article.market):
            await articles.set_status(
                article, ArticleStatus.SKIPPED, now, f"market {article.market} is switched off"
            )
            return False
        source = self._cfg.source(article.source_id)
        priority = source.priority if source else 50
        if self._ai:
            await articles.set_status(article, ArticleStatus.AI_PENDING, now, "waiting for the AI")
            await repos.jobs.enqueue(article.id, Stage.AI, now, priority)
        elif article.status == ArticleStatus.HELD.value:
            reasons = list((article.classification or {}).get("verdict_reasons") or [])
            article.review_reason = ("sensitive:" + ";".join(reasons))[:300]
            await articles.set_status(
                article, ArticleStatus.PENDING_REVIEW, now, article.review_reason
            )
        else:
            await articles.set_status(article, ArticleStatus.QUEUED, now, "queued")
            await repos.jobs.enqueue(article.id, Stage.PUBLISH, now, priority)
        return True
