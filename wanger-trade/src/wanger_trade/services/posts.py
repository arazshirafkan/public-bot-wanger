"""The post an article becomes: from its stored (guard-checked or human) Persian summary, or from
the original headline when there is no AI. Shared by the publish stage and the review card, so the
card shows exactly what goes out."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from zoneinfo import ZoneInfo

from wanger_trade.config.models import AppConfig
from wanger_trade.db.repositories import Repositories
from wanger_trade.db.tables import Article, StoryCluster
from wanger_trade.domain.enums import StoryRole
from wanger_trade.domain.finance_guard import FIGURE_EVENTS
from wanger_trade.domain.normalize import url_policy
from wanger_trade.domain.urls import clean_link
from wanger_trade.formatting.post import render_post

BREAKING_NOTE = "🚨 فوری"
UPDATE_NOTE = "🔁 به‌روزرسانی خبر قبلی"
UPDATE_OFFICIAL_NOTE = "🔁 تأیید رسمی خبر قبلی"


class PostBuilder:
    def __init__(self, config: AppConfig) -> None:
        self._cfg = config

    def source_name(self, article: Article) -> str:
        source = self._cfg.source(article.source_id)
        return source.name if source else article.source_id

    def link(self, article: Article) -> str:
        return clean_link(article.url, url_policy(self._cfg.pipeline.dedup))

    async def persian(
        self,
        repos: Repositories,
        article: Article,
        prices: Sequence[str] = (),
        *,
        breaking: bool = False,
    ) -> str | None:
        """None when the article has no Persian text yet. ``prices``: ready lines (HTML)."""
        summary = await repos.summaries.get(article.summary_id)
        if summary is None:
            return None
        figures: dict[str, Any] = {}
        if article.event_type in FIGURE_EVENTS:
            figures = (summary.draft or {}).get("figures") or {}
        story = await repos.stories.get(article.story_id)
        return self._render(
            article, summary.title, summary.summary, figures, story, prices, breaking
        )

    def confirmed(self, article: Article) -> bool:
        """Independent sources (or the institution itself) say the same, and none disagrees. A
        rumour, an opinion or a "may" is never confirmed by repetition (domain/scoring.py)."""
        stored = (article.scores or {}).get("confidence") or {}
        backed = stored.get("official_confirmation") or stored.get("independent_sources", 1) > 1
        likely = self._cfg.pipeline.scoring.label_thresholds.get("likely", 70)
        return bool(
            backed
            and not stored.get("contradicted")
            and not stored.get("unverifiable")
            and (article.confidence_score or 0) >= likely
        )

    def original(self, article: Article) -> str:
        return self._render(article, article.title_original)

    def _render(
        self,
        article: Article,
        title: str,
        summary: str = "",
        figures: dict[str, Any] | None = None,
        story: StoryCluster | None = None,
        prices: Sequence[str] = (),
        breaking: bool = False,
    ) -> str:
        source = self._cfg.source(article.source_id)
        event = self._cfg.events.get(article.event_type)
        market = self._cfg.markets.get(article.market)
        official = source is not None and source.is_official
        contradictions = [
            c
            for c in (story.contradictions if story else [])
            if article.id in (c["a_article"], c["b_article"])
        ]
        note = ""
        if article.story_role == StoryRole.UPDATE.value:
            note = UPDATE_OFFICIAL_NOTE if official else UPDATE_NOTE
        if breaking:
            note = f"{BREAKING_NOTE} | {note}" if note else BREAKING_NOTE
        return render_post(
            icon=(event.icon if event else None) or (market.icon if market else ""),
            title=title,
            summary=summary,
            figures=figures,
            assets=article.assets,
            when=article.published_at or article.fetched_at,
            dated=article.published_at is not None,
            official=official,
            confirmed=self.confirmed(article),
            sources=story.independent_sources if story else 1,
            contradictions=contradictions,
            prices=prices,
            note=note,
            source_name=self.source_name(article),
            url=self.link(article),
            hashtags=list((article.classification or {}).get("hashtags") or []),
            tz=ZoneInfo(self._cfg.pipeline.timezone),
            limit=self._cfg.pipeline.publish.message_limit,
        )
