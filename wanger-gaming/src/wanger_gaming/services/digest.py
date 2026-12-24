"""DIGEST: the day's and the week's most important news of every language channel.

It repeats only what that channel already published: the checked titles, each linked to its post. No
AI and nothing new is claimed. On the day of the weekly digest there is no daily one. The hours are
those of the language's own time zone. The same protocol as every post: claim → send → record.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from wanger_gaming.adapters.telegram.client import TelegramNotSent, TelegramUncertain
from wanger_gaming.config.models import AppConfig
from wanger_gaming.db.repositories import Repositories
from wanger_gaming.db.tables import Channel
from wanger_gaming.domain.chatref import post_url
from wanger_gaming.domain.enums import EventType, PostStatus, PublishMode
from wanger_gaming.domain.languages import PartialDate
from wanger_gaming.formatting.post import DigestLine, icon_of, render_digest
from wanger_gaming.ports import RateLimiter
from wanger_gaming.services.calendar import SOURCE_ID as CALENDAR
from wanger_gaming.services.context import RunContext
from wanger_gaming.services.insights import InsightsService
from wanger_gaming.services.languages import Rules
from wanger_gaming.services.publish import PublishService
from wanger_gaming.services.targets import Target, chat_key


class DigestService:
    def __init__(
        self, config: AppConfig, publisher: PublishService, limiter: RateLimiter, rules: Rules
    ) -> None:
        self._cfg = config
        self._d = config.pipeline.digest
        self._publisher = publisher
        self._limiter = limiter
        self._rules = rules
        self._insights = InsightsService(config)

    def due(self, now: datetime, language: str) -> tuple[str, str] | None:
        """(daily | weekly, the period's name), or None."""
        local = now.astimezone(ZoneInfo(self._rules[language].cfg.timezone))
        if self._d.weekly and local.isoweekday() == self._d.weekly_weekday:
            week = local.isocalendar()
            name = f"{week.year}-W{week.week:02d}"
            return ("weekly", name) if local.hour >= self._d.weekly_hour else None
        if self._d.daily and local.hour >= self._d.daily_hour:
            return "daily", local.date().isoformat()
        return None

    async def run(
        self, repos: Repositories, ctx: RunContext, target: Target, languages: Sequence[str]
    ) -> dict[str, str]:
        done: dict[str, str] = {}
        if self._cfg.pipeline.publish.max_posts_per_run == 0:  # paused
            return done
        for language in languages:
            due = self.due(ctx.now(), language)
            if due is None:
                continue
            chat = target.chat_for(language)
            channel = await repos.channels.ensure(
                chat_key(chat),
                target.role,
                "dry-run preview" if chat is None else f"{target.role.value} channel {chat}",
                ctx.now(),
                language if target.mode is PublishMode.MAIN else None,
            )
            await repos.commit()
            outcome = await self._one(repos, ctx, target, channel, language, *due)
            if outcome:
                done[language] = f"{due[0]}:{outcome}"
        return done

    async def _text(
        self,
        repos: Repositories,
        ctx: RunContext,
        channel: Channel,
        language: str,
        kind: str,
        *,
        tag: bool,
    ) -> str | None:
        window = timedelta(days=7 if kind == "weekly" else 1)
        found = await repos.posts.digest_items(channel.id, language, ctx.now() - window, CALENDAR)
        found = [(p, a) for p, a in found if (a.importance_score or 0) >= self._d.min_importance]
        found.sort(key=lambda pair: (-(pair[1].importance_score or 0), pair[0].id))
        lines: list[DigestLine] = []
        stories: set[int] = set()
        for post, article in found:
            if article.story_id is not None and article.story_id in stories:
                continue
            base = await repos.texts.base(article.base_text_id)
            shown = base.title if base else None
            if base is not None and language != "en":
                translation = await repos.texts.approved(base.id, language)
                shown = translation.title if translation else None
            if shown is None:
                continue
            if article.story_id is not None:
                stories.add(article.story_id)
            message = post.message_ids[0] if post.message_ids else None
            url = post_url(channel.telegram_chat_id, message) or article.url
            event = EventType(article.event_type)
            icon = icon_of(event, rumor=article.certainty == "rumor")
            lines.append(DigestLine(icon, shown, url))
        if len(lines) < (self._d.weekly_min_items if kind == "weekly" else self._d.daily_min_items):
            return None
        limit = self._d.weekly_items if kind == "weekly" else self._d.daily_items
        rules = self._rules[language]
        local = ctx.now().astimezone(ZoneInfo(rules.cfg.timezone))
        first = local - timedelta(days=6)
        when = rules.format_date(PartialDate(local.year, local.month, local.day))
        if kind == "weekly":
            when = f"{rules.format_date(PartialDate(None, first.month, first.day))} – {when}"
        trending = await self._insights.trends(repos, ctx.now(), window)
        return render_digest(
            rules=rules,
            kind=kind,
            when=when,
            lines=lines[:limit],
            trending=[t.name for t in trending],
            tag=tag,
            limit=self._cfg.pipeline.publish.message_limit,
        )

    async def _one(
        self,
        repos: Repositories,
        ctx: RunContext,
        target: Target,
        channel: Channel,
        language: str,
        kind: str,
        period: str,
    ) -> str | None:
        key = f"digest:{kind}:{period}:channel:{channel.id}:lang:{language}"
        attempts = self._cfg.pipeline.publish.max_attempts
        existing = await repos.posts.get(key)
        if existing is not None and (
            existing.status != PostStatus.FAILED.value or existing.attempts >= attempts
        ):
            return None
        text = await self._text(
            repos, ctx, channel, language, kind, tag=target.mode is not PublishMode.MAIN
        )
        if text is None:  # too little news; it is looked at again until the day ends
            return None
        post = await repos.posts.claim(
            article_id=None,
            channel_id=channel.id,
            language=language,
            run_id=ctx.run_id,
            now=ctx.now(),
            max_attempts=attempts,
            key=key,
        )
        await repos.commit()  # the claim is durable BEFORE anything is sent
        if post is None:
            return None
        chat = target.chat_for(language)
        if target.mode is PublishMode.DRY_RUN or chat is None:
            await repos.posts.finish(post, PostStatus.DRY_RUN, ctx.now(), text=text)
            await repos.commit()
            ctx.out(f"=== [dry-run] {kind} digest language={language}\n{text}\n")
            return "previewed"
        status, ids, error = PostStatus.SENT, None, None
        try:
            await self._limiter.wait(f"chat:{chat_key(chat)}")
            ids = await self._publisher.send(chat, text)
        except TelegramUncertain as exc:
            status, error = PostStatus.UNCERTAIN, str(exc)
        except TelegramNotSent as exc:
            status, error = PostStatus.FAILED, str(exc)
        await repos.posts.finish(post, status, ctx.now(), message_ids=ids, text=text, error=error)
        if error is not None:
            ctx.error(f"digest {language}: {error[:200]}")
            await ctx.event(repos, "warning", "digest_failed", language=language, error=error[:200])
        await repos.commit()
        return status.value
