"""The post an article becomes: from its stored (guard-checked or human) Persian summary, or from
the original headline when there is no AI. Shared by the publish stage and the review card, so the
card shows exactly what goes out."""

from __future__ import annotations

from typing import Any
from zoneinfo import ZoneInfo

from wanger_trade.config.models import AppConfig
from wanger_trade.db.repositories import Repositories
from wanger_trade.db.tables import Article
from wanger_trade.domain.finance_guard import FIGURE_EVENTS
from wanger_trade.domain.normalize import url_policy
from wanger_trade.domain.urls import clean_link
from wanger_trade.formatting.post import render_post


class PostBuilder:
    def __init__(self, config: AppConfig) -> None:
        self._cfg = config

    def source_name(self, article: Article) -> str:
        source = self._cfg.source(article.source_id)
        return source.name if source else article.source_id

    def link(self, article: Article) -> str:
        return clean_link(article.url, url_policy(self._cfg.pipeline.dedup))

    async def persian(self, repos: Repositories, article: Article) -> str | None:
        """None when the article has no Persian text yet."""
        summary = await repos.summaries.get(article.summary_id)
        if summary is None:
            return None
        figures: dict[str, Any] = {}
        if article.event_type in FIGURE_EVENTS:
            figures = (summary.draft or {}).get("figures") or {}
        return self._render(article, summary.title, summary.summary, figures)

    def original(self, article: Article) -> str:
        return self._render(article, article.title_original)

    def _render(
        self,
        article: Article,
        title: str,
        summary: str = "",
        figures: dict[str, Any] | None = None,
    ) -> str:
        source = self._cfg.source(article.source_id)
        event = self._cfg.events.get(article.event_type)
        market = self._cfg.markets.get(article.market)
        return render_post(
            icon=(event.icon if event else None) or (market.icon if market else ""),
            title=title,
            summary=summary,
            figures=figures,
            assets=article.assets,
            when=article.published_at or article.fetched_at,
            dated=article.published_at is not None,
            official=source is not None and source.is_official,
            source_name=self.source_name(article),
            url=self.link(article),
            hashtags=list((article.classification or {}).get("hashtags") or []),
            tz=ZoneInfo(self._cfg.pipeline.timezone),
            limit=self._cfg.pipeline.publish.message_limit,
        )
