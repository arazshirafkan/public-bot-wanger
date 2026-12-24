"""The daily and weekly digests of the main target, once per window. Built only from what that
channel already got; claimed like every other post, so a second run never repeats one."""

from __future__ import annotations

from collections.abc import Callable
from zoneinfo import ZoneInfo

from wanger_trade.config.models import AppConfig
from wanger_trade.db.repositories import Repositories
from wanger_trade.db.tables import Channel
from wanger_trade.domain import digest
from wanger_trade.domain.chatref import post_url
from wanger_trade.domain.digest import DigestItem, Window
from wanger_trade.domain.enums import PostStatus, PublishMode
from wanger_trade.formatting.digest import render_daily, render_weekly
from wanger_trade.formatting.post import DEFAULT_ICON, status_line
from wanger_trade.services.context import RunContext
from wanger_trade.services.posts import PostBuilder
from wanger_trade.services.publish import PublishService, Target


class DigestService:
    def __init__(self, config: AppConfig, publisher: PublishService) -> None:
        self._cfg = config
        self._settings = config.pipeline.digest
        self._publisher = publisher
        self._posts = PostBuilder(config)
        self._tz = ZoneInfo(config.pipeline.timezone)

    async def run(self, repos: Repositories, ctx: RunContext, target: Target) -> dict[str, str]:
        """What happened to each digest that is due now (nothing due: empty)."""
        now, result = ctx.now(), {}
        due = (
            ("daily", digest.daily_due(now, self._settings, self._tz), self._daily),
            ("weekly", digest.weekly_due(now, self._settings, self._tz), self._weekly),
        )
        for kind, window, build in due:
            if window is not None:
                result[kind] = await self._one(repos, ctx, target, kind, window, build)
        return result

    async def _one(
        self,
        repos: Repositories,
        ctx: RunContext,
        target: Target,
        kind: str,
        window: Window,
        build: Callable[[Window, list[DigestItem]], str | None],
    ) -> str:
        channel = await self._publisher.channel_row(repos, ctx, target)
        key = f"digest:{kind}:{channel.id}:{window.day.isoformat()}"
        known = await repos.posts.get(key)
        if known is not None and known.status != PostStatus.FAILED.value:
            return "already"
        text = build(window, await self.items(repos, target, channel, window))
        if text is None:
            return "too_few"
        outcome = await self._publisher.post_text(repos, ctx, target, channel, key, text)
        return outcome.status.value if outcome.status else "already"

    async def items(
        self, repos: Repositories, target: Target, channel: Channel, window: Window
    ) -> list[DigestItem]:
        dry = target.mode is PublishMode.DRY_RUN
        status = PostStatus.DRY_RUN if dry else PostStatus.SENT
        found = []
        rows = await repos.posts.sent_articles(channel.id, window.start, window.end, status)
        for post, article in rows:
            summary = await repos.summaries.get(article.summary_id)
            confidence = (article.scores or {}).get("confidence") or {}
            # a rumour, an opinion or a "may" would sound like a fact as a bare headline
            if summary is None or confidence.get("unverifiable"):
                continue
            source = self._cfg.source(article.source_id)
            story = await repos.stories.get(article.story_id)
            message_id = int(post.message_ids[0]) if post.message_ids else None
            found.append(
                DigestItem(
                    market=article.market or "",
                    title=summary.title,
                    url=post_url(target.key, message_id) or self._posts.link(article),
                    importance=article.importance_score or 0,
                    at=article.effective_at,
                    status=status_line(
                        official=source is not None and source.is_official,
                        confirmed=self._posts.confirmed(article),
                        sources=story.independent_sources if story else 1,
                    ),
                    story=f"s{story.id}" if story else f"a{article.id}",
                    disputed=story is not None
                    and any(
                        article.id in (c["a_article"], c["b_article"]) for c in story.contradictions
                    ),
                )
            )
        return found

    def _daily(self, window: Window, items: list[DigestItem]) -> str | None:
        weights = {m.id: m.weight for m in self._cfg.markets.markets}
        sections = []
        for market_id, group in digest.daily(items, self._settings, weights):
            market = self._cfg.markets.get(market_id)
            sections.append(
                (
                    market.icon if market else DEFAULT_ICON,
                    market.name_fa if market else "خبرهای دیگر",
                    group,
                )
            )
        if not sections:
            return None
        limit = self._cfg.pipeline.publish.message_limit
        return render_daily(window.day, sections, self._tz, limit)

    def _weekly(self, window: Window, items: list[DigestItem]) -> str | None:
        top = digest.weekly(items, self._settings)
        limit = self._cfg.pipeline.publish.message_limit
        return render_weekly(window.day, top, self._tz, limit) if top else None
