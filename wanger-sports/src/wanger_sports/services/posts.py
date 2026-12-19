"""The post an article would become, from its stored (guard-checked or human) Persian summary.
Shared by the publish stage and the review card, so the card shows exactly what goes out."""

from __future__ import annotations

from wanger_sports.config.models import AppConfig
from wanger_sports.db.repositories import Repositories
from wanger_sports.db.tables import Article, StoryCluster
from wanger_sports.domain.enums import EventType, StoryRole
from wanger_sports.domain.normalize import url_policy
from wanger_sports.domain.scoring import label
from wanger_sports.domain.summary import SummaryDraft
from wanger_sports.domain.urls import clean_link
from wanger_sports.formatting.templates_fa import FaPost, contradiction_line, render_fa_post
from wanger_sports.services.insights import InsightsService


class PostBuilder:
    def __init__(self, config: AppConfig) -> None:
        self._cfg = config

    def source_name(self, article: Article) -> str:
        source = self._cfg.source(article.source_id)
        return source.name if source else article.source_id

    def link(self, article: Article) -> str:
        return clean_link(article.url, url_policy(self._cfg.pipeline.dedup))

    def hashtags(self, article: Article, event_type: str | None) -> list[str]:
        tags = list((article.classification or {}).get("hashtags") or [])
        sport = self._cfg.sports.get(article.sport)
        if sport is not None and sport.hashtag not in tags:
            tags.insert(0, sport.hashtag)
        extra = None
        if event_type:
            try:
                extra = self._cfg.editorial.event_hashtags.get(EventType(event_type))
            except ValueError:
                extra = None
        if extra:
            tags.append(extra)
        return list(dict.fromkeys(tags))

    async def _related(
        self, repos: Repositories, article: Article, story: StoryCluster | None
    ) -> list[tuple[str, str]]:
        """Phase 5: up to 2 related published stories, for a story's first post only."""
        if story is None or article.story_role != StoryRole.LEAD.value:
            return []
        found = await InsightsService(self._cfg).related(repos, story, article.effective_at)
        return [
            (title, clean_link(url, url_policy(self._cfg.pipeline.dedup))) for title, url in found
        ]

    async def build(self, repos: Repositories, article: Article) -> str | None:
        """None when the article has no Persian text yet."""
        summary = await repos.summaries.get(article.summary_id)
        if summary is None:
            return None
        draft = SummaryDraft.model_validate(
            {
                **(summary.draft or {}),
                "title": summary.title,
                "summary": summary.summary,
                "key_points": summary.key_points or [],
            }
        )
        event_type = article.event_type or summary.event_type or draft.event_type
        competition = self._cfg.sports.competition(article.competition)
        scores = article.scores or {}
        story = await repos.stories.get(article.story_id)
        source = self._cfg.source(article.source_id)
        official = source is not None and source.source_type.value.startswith("official_")
        return render_fa_post(
            FaPost(
                title=draft.title,
                summary=draft.summary,
                key_points=draft.key_points,
                source_name=self.source_name(article),
                url=self.link(article),
                event_type=event_type,
                sport=article.sport,
                confidence_label=(
                    label(article.confidence_score, self._cfg.pipeline.scoring)
                    if article.confidence_score is not None
                    else None
                ),
                hashtags=self.hashtags(article, event_type),
                transfer_level=draft.transfer.level if draft.transfer else None,
                competition_fa=competition.name_fa if competition else None,
                injury_return=(
                    draft.injury.expected_return or None if draft.injury is not None else None
                ),
                breaking=bool(scores.get("breaking")),
                other_sources=max(0, story.independent_sources - 1) if story else 0,
                contradictions=(
                    [contradiction_line(c) for c in story.contradictions] if story else []
                ),
                lineup_official=official,
                update=article.story_role == StoryRole.UPDATE.value,
                related=await self._related(repos, article, story),
            ),
            self._cfg.pipeline.publish.message_limit,
        )
