"""The owner's rules, daily limits and the breaking flag, applied to stored items."""

from __future__ import annotations

from datetime import datetime, timedelta

from wanger_gaming.config.models import AppConfig
from wanger_gaming.db.repositories import Repositories
from wanger_gaming.db.tables import Article
from wanger_gaming.domain.breaking import is_breaking
from wanger_gaming.domain.enums import EventType
from wanger_gaming.domain.rules import Verdict, judge
from wanger_gaming.domain.stories import StoryRole

#: a breaking item is translated and posted before everything but a "publish now"
BREAKING_PRIORITY = 100


def verdict(cfg: AppConfig, article: Article, event: EventType, extra: str = "") -> Verdict:
    return judge(
        cfg.editorial.rules,
        event=event,
        source=article.source_id,
        franchises=article.franchises or [],
        publishers=article.publishers or [],
        text=f"{article.title_original} {extra}",
    )


async def over_limit(
    repos: Repositories, cfg: AppConfig, event: EventType, importance: int, now: datetime
) -> bool:
    """Enough items of this kind in 24 hours. An important one is never left out by a limit."""
    limit = cfg.editorial.daily_limits.get(event)
    if limit is None or importance >= cfg.pipeline.breaking.min_importance:
        return False
    return await repos.articles.chosen(event.value, now - timedelta(hours=24)) >= limit


async def mark_breaking(
    repos: Repositories, cfg: AppConfig, article: Article, now: datetime
) -> bool:
    """Called when an item is approved, by the rules or by a human."""
    if article.breaking_at is not None:
        return True
    marked = await repos.articles.breaking_since(now - timedelta(hours=24))
    found = is_breaking(
        cfg.pipeline.breaking,
        event=EventType(article.event_type),
        importance=article.importance_score or 0,
        age_hours=(now - article.effective_at) / timedelta(hours=1),
        rumor=article.certainty == "rumor",
        leads=article.story_role in (None, StoryRole.LEAD.value),
        last_hour=sum(1 for t in marked if t >= now - timedelta(hours=1)),
        last_day=len(marked),
    )
    if found:
        article.breaking_at = now
    return found
