"""DIGEST stage (Phase 6, spec C10): "Wanger Sports Daily" at ``digest.daily_hour`` (Tehran)
and the weekly report on ``digest.weekly_weekday``, both through ``PublishService.publish_text``
(never twice: keys ``daily:<date>`` and ``weekly:<YYYY-Www>``). Built from the posts the channel
already sent (``domain/digest.py``); no AI call.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from wanger_sports.config.models import AppConfig
from wanger_sports.db.repositories import Repositories
from wanger_sports.domain import digest as dg
from wanger_sports.domain.chatref import post_url
from wanger_sports.domain.matches import fa
from wanger_sports.domain.text import truncate
from wanger_sports.formatting.templates_fa import render_daily_digest, render_weekly_digest
from wanger_sports.services.context import RunContext
from wanger_sports.services.publish import PublishService, Target

DONE_KEY = "digest.done:"  # + kind:period:target (a dry run's preview is shown once too)
WEEKDAYS_FA = ("دوشنبه", "سه‌شنبه", "چهارشنبه", "پنجشنبه", "جمعه", "شنبه", "یکشنبه")
FINAL = ("sent", "exists", "uncertain", "preview")


class DigestService:
    def __init__(self, config: AppConfig, publisher: PublishService) -> None:
        self._cfg = config
        self._d = config.pipeline.digest
        self._publisher = publisher

    async def run(self, repos: Repositories, ctx: RunContext, target: Target) -> dict[str, str]:
        done: dict[str, str] = {}
        tz = self._cfg.pipeline.timezone
        now = ctx.now()
        day = dg.daily_due(now, self._d, tz)
        if day is not None:
            outcome = await self._daily(repos, ctx, target, day)
            if outcome:
                done["daily"] = outcome
        week = dg.weekly_due(now, self._d, tz)
        if week is not None:
            outcome = await self._weekly(repos, ctx, target, week)
            if outcome:
                done["weekly"] = outcome
        return done

    async def items(
        self, repos: Repositories, target: Target, since: datetime, until: datetime
    ) -> list[dg.DigestItem]:
        channel = await repos.channels.by_key(target.key)
        if channel is None:
            return []
        out = []
        for post, article in await repos.posts.sent_articles(channel.id, since, until):
            summary = await repos.summaries.get(article.summary_id)
            title = summary.title if summary is not None else article.title_original
            url = post_url(target.key, post.message_ids[0] if post.message_ids else None)
            out.append(
                dg.DigestItem(
                    sport=article.sport or "other",
                    title=truncate(title, 110),
                    url=url or article.url,
                    importance=article.importance_score or 0,
                    sent_at=post.sent_at or until,
                )
            )
        return out

    async def _once(
        self, repos: Repositories, ctx: RunContext, target: Target, key: str, text: str
    ) -> str:
        marker = f"{DONE_KEY}{key}:{target.key}"
        outcome = await self._publisher.publish_text(repos, ctx, target, key, text)
        if outcome in FINAL:
            await repos.settings.set(marker, ctx.now().isoformat(), ctx.now())
            await repos.commit()
        return outcome

    async def _done(self, repos: Repositories, key: str, target: Target) -> bool:
        return bool(await repos.settings.get(f"{DONE_KEY}{key}:{target.key}"))

    async def _daily(
        self, repos: Repositories, ctx: RunContext, target: Target, day: date
    ) -> str | None:
        key = f"daily:{day.isoformat()}"
        if await self._done(repos, key, target):
            return None
        _, start, end = dg.local_day_bounds(ctx.now(), self._cfg.pipeline.timezone)
        items = await self.items(repos, target, start, min(end, ctx.now()))
        weights = {s.id: s.weight for s in self._cfg.sports.sports}
        sections = dg.daily_sections(items, self._d, weights)
        if not sections:
            await repos.settings.set(f"{DONE_KEY}{key}:{target.key}", "empty", ctx.now())
            await repos.commit()
            return "empty"
        rendered = []
        for section in sections:
            sport = self._cfg.sports.get(section.sport)
            rendered.append(
                (
                    dg.emoji(section.sport),
                    sport.name_fa if sport else section.sport,
                    [(i.title, i.url) for i in section.items],
                )
            )
        day_fa = f"{WEEKDAYS_FA[day.weekday()]} {fa(day.isoformat())}"
        text = render_daily_digest(day_fa, rendered, limit=self._cfg.pipeline.publish.message_limit)
        return await self._once(repos, ctx, target, key, text)

    async def _weekly(
        self, repos: Repositories, ctx: RunContext, target: Target, week: str
    ) -> str | None:
        key = f"weekly:{week}"
        if await self._done(repos, key, target):
            return None
        now = ctx.now()
        items = dg.weekly_top(
            await self.items(repos, target, now - timedelta(days=7), now), self._d
        )
        if not items:
            await repos.settings.set(f"{DONE_KEY}{key}:{target.key}", "empty", now)
            await repos.commit()
            return "empty"
        text = render_weekly_digest(
            fa(week),
            [(dg.emoji(i.sport), i.title, i.url) for i in items],
            self._cfg.pipeline.publish.message_limit,
        )
        return await self._once(repos, ctx, target, key, text)
