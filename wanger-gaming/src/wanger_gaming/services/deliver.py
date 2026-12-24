"""DELIVER: every language's queue → its own channel. No language waits for another.

The text is the checked translation (English: the base text itself). The protocol per post is the
one of services/publish.py: claim (unique per article, channel and language, committed) → send →
record; an unknown outcome is ``uncertain`` and never sent again. A channel that refuses the bot
stops only the languages of that channel.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from wanger_gaming.adapters.telegram.client import (
    TelegramNotSent,
    TelegramRateLimited,
    TelegramUncertain,
)
from wanger_gaming.config.models import AppConfig
from wanger_gaming.db.repositories import Repositories, idempotency_key
from wanger_gaming.db.tables import Article, BaseTextRow, Channel, Delivery
from wanger_gaming.domain.base_text import Certainty
from wanger_gaming.domain.enums import (
    ArticleStatus,
    DeliveryStatus,
    EventType,
    PostStatus,
    PublishMode,
)
from wanger_gaming.domain.freshness import too_old
from wanger_gaming.domain.languages import PartialDate
from wanger_gaming.domain.normalize import url_policy
from wanger_gaming.domain.stories import StoryRole
from wanger_gaming.domain.urls import clean_link
from wanger_gaming.formatting.post import render_language_post
from wanger_gaming.ports import RateLimiter
from wanger_gaming.services.context import RunContext
from wanger_gaming.services.languages import Rules
from wanger_gaming.services.publish import PublishService, is_chat_level, settle
from wanger_gaming.services.stories import StoryService
from wanger_gaming.services.targets import PublishSetupError, Target, chat_key

_AFTER_CLAIM = {
    PostStatus.SENT.value: DeliveryStatus.SENT,
    PostStatus.UNCERTAIN.value: DeliveryStatus.UNCERTAIN,
    PostStatus.DRY_RUN.value: DeliveryStatus.PREVIEWED,
    PostStatus.FAILED.value: DeliveryStatus.FAILED,
}


@dataclass(slots=True)
class DeliveryReport:
    languages: dict[str, dict[str, int]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def add(self, language: str, what: str) -> None:
        row = self.languages.setdefault(language, {})
        row[what] = row.get(what, 0) + 1

    def total(self, what: str) -> int:
        return sum(row.get(what, 0) for row in self.languages.values())


def release_of(base: BaseTextRow) -> PartialDate | None:
    r = base.release
    return PartialDate(r.get("year"), r.get("month"), r.get("day"), r.get("quarter")) if r else None


class DeliveryService:
    def __init__(
        self, config: AppConfig, publisher: PublishService, limiter: RateLimiter, rules: Rules
    ) -> None:
        self._cfg = config
        self._publisher = publisher
        self._limiter = limiter
        self._rules = rules
        self._stories = StoryService(config)

    # ---------------------------------------------------------------- the queues
    async def prepare(self, repos: Repositories, ctx: RunContext, languages: Sequence[str]) -> int:
        """Expire what became too old; give languages switched on since then their rows."""
        now = ctx.now()
        max_age = self._cfg.pipeline.publish.max_article_age_hours
        expired = 0
        for row, article in await repos.deliveries.outdated(now - timedelta(hours=max_age)):
            await repos.deliveries.set(row, DeliveryStatus.EXPIRED, now, "too old")
            await settle(repos, article, now)
            expired += 1
        for article in await repos.articles.by_status(ArticleStatus.QUEUED, 500):
            if article.base_text_id is None:
                continue
            if too_old(article.effective_at, now, max_age):
                await repos.articles.set_status(
                    article, ArticleStatus.EXPIRED, now, "too old to publish"
                )
                continue
            existing = await repos.deliveries.of(article.id)
            priority = max((d.priority for d in existing), default=article.importance_score or 50)
            await repos.deliveries.open(article, languages, now, priority)
        await repos.commit()
        return expired

    # ---------------------------------------------------------------- the text
    async def render(
        self,
        repos: Repositories,
        article: Article,
        language: str,
        *,
        tag: bool = False,
        limit: int | None = None,
    ) -> str | None:
        """The exact post, or None while the language has no checked text."""
        base = await repos.texts.base(article.base_text_id)
        if base is None:
            return None
        title, summary = base.title, base.summary
        if language != "en":
            translation = await repos.texts.approved(base.id, language)
            if translation is None:
                return None
            title, summary = translation.title, translation.summary
        source = self._cfg.source(article.source_id)
        story = await repos.stories.get(article.story_id)
        return render_language_post(
            rules=self._rules[language],
            title=title,
            summary=summary,
            certainty=Certainty(article.certainty or Certainty.REPORT.value),
            event_type=EventType(article.event_type),
            source_name=source.name if source else article.source_id,
            url=clean_link(article.url, url_policy(self._cfg.pipeline.dedup)),
            platforms=list(base.platforms or []),
            release=release_of(base),
            hashtags=list((article.classification or {}).get("hashtags") or []),
            tag=tag,
            breaking=article.breaking_at is not None,
            more_sources=self._stories.sources_of(article, story)[1:],
            differs=self._stories.disputes_of(article, story),
            limit=limit or self._cfg.pipeline.publish.message_limit,
        )

    def quiet(self, article: Article, language: str, now: datetime) -> bool:
        """Night in the channel's own time zone: the post arrives without a sound."""
        cfg = self._cfg.pipeline.publish
        if cfg.quiet_from is None or article.breaking_at is not None:
            return False
        hour = now.astimezone(ZoneInfo(self._rules[language].cfg.timezone)).hour
        if cfg.quiet_from <= cfg.quiet_to:
            return cfg.quiet_from <= hour < cfg.quiet_to
        return hour >= cfg.quiet_from or hour < cfg.quiet_to

    # ---------------------------------------------------------------- the stage
    async def run(
        self, repos: Repositories, ctx: RunContext, target: Target, languages: Sequence[str]
    ) -> DeliveryReport:
        report = DeliveryReport()
        closed: set[str] = set()  # chats that take nothing more in this run
        limit = self._cfg.pipeline.publish.max_posts_per_run
        for language in languages:
            chat = target.chat_for(language)
            if limit == 0 or chat_key(chat) in closed:
                continue
            due = await repos.deliveries.due(DeliveryStatus.READY, [language], ctx.now(), limit)
            if not due:
                continue
            if target.mode is PublishMode.MAIN and chat is not None:
                try:
                    await self._publisher.check_chat(chat)
                except PublishSetupError as exc:
                    closed.add(chat_key(chat))
                    report.errors.append(f"{language}: {exc}"[:300])
                    await ctx.event(
                        repos, "error", "publish_setup_failed", language=language, error=str(exc)
                    )
                    await repos.commit()
                    continue
            name = "dry-run preview" if chat is None else f"{target.role.value} channel {chat}"
            channel = await repos.channels.ensure(
                chat_key(chat),
                target.role,
                name,
                ctx.now(),
                language if target.mode is PublishMode.MAIN else None,
            )
            await repos.commit()
            for row, article in due:
                if not await self._one(repos, ctx, target, channel, row, article, report):
                    closed.add(chat_key(chat))
                    break
        return report

    async def _one(
        self,
        repos: Repositories,
        ctx: RunContext,
        target: Target,
        channel: Channel,
        row: Delivery,
        article: Article,
        report: DeliveryReport,
    ) -> bool:
        """False: nothing more may go to this chat in this run."""
        cfg = self._cfg.pipeline.publish
        language, chat = row.language, target.chat_for(row.language)
        text = await self.render(repos, article, language, tag=target.mode is not PublishMode.MAIN)
        if text is None:  # no checked text (cannot normally happen): never send anything else
            await repos.deliveries.set(row, DeliveryStatus.TRANSLATE, ctx.now(), "no checked text")
            await repos.commit()
            return True
        post = await repos.posts.claim(
            article_id=article.id,
            channel_id=channel.id,
            language=language,
            run_id=ctx.run_id,
            now=ctx.now(),
            max_attempts=cfg.max_attempts,
        )
        if post is None:  # sent, uncertain, previewed or claimed elsewhere: never resend
            existing = await repos.posts.get(idempotency_key(article.id, channel.id, language))
            status = _AFTER_CLAIM.get(existing.status if existing else "")
            if status is not None:
                await self._close(repos, ctx, row, article, status, "already posted")
            ctx.count("already_claimed")
            await repos.commit()
            return True
        if target.mode is PublishMode.DRY_RUN or chat is None:
            await repos.posts.finish(post, PostStatus.DRY_RUN, ctx.now(), text=text)
            await self._close(repos, ctx, row, article, DeliveryStatus.PREVIEWED)
            ctx.out(
                f"=== [dry-run] #{article.id} {article.source_id} event={article.event_type} "
                f"language={language}\n{text}\n"
            )
            report.add(language, "previewed")
            return True
        await repos.commit()  # the claim is durable BEFORE anything is sent

        try:
            await self._limiter.wait(f"chat:{chat_key(chat)}")
            reply_to = await self._reply_to(repos, article, channel, language)
            message_ids = await self._publisher.send(
                chat, text, reply_to=reply_to, silent=self.quiet(article, language, ctx.now())
            )
        except TelegramUncertain as exc:
            await repos.posts.finish(post, PostStatus.UNCERTAIN, ctx.now(), error=str(exc))
            await self._close(repos, ctx, row, article, DeliveryStatus.UNCERTAIN, str(exc))
            await self._warn(repos, ctx, "error", "post_uncertain", article, language, exc)
            report.add(language, "uncertain")
            return True
        except TelegramNotSent as exc:
            limited = isinstance(exc, TelegramRateLimited)
            stop = limited or is_chat_level(exc)
            if stop:
                post.attempts = max(0, post.attempts - 1)
            await repos.posts.finish(post, PostStatus.FAILED, ctx.now(), error=str(exc))
            if not stop and (exc.code == 400 or post.attempts >= cfg.max_attempts):
                await self._close(repos, ctx, row, article, DeliveryStatus.FAILED, str(exc))
            elif isinstance(exc, TelegramRateLimited):
                row.available_at = ctx.now() + timedelta(seconds=exc.retry_after)
            event = "channel_not_writable" if stop and not limited else "post_failed"
            level = "error" if stop and not limited else "warning"
            await self._warn(repos, ctx, level, event, article, language, exc)
            report.errors.append(f"{language}: {exc}"[:300])
            report.add(language, "failed")
            return not stop
        await repos.posts.finish(
            post, PostStatus.SENT, ctx.now(), message_ids=message_ids, text=text
        )
        await self._close(repos, ctx, row, article, DeliveryStatus.SENT)
        report.add(language, "sent")
        return True

    @staticmethod
    async def _reply_to(
        repos: Repositories, article: Article, channel: Channel, language: str
    ) -> int | None:
        """An update answers the story's post in the same channel and language, if it has one."""
        if article.story_role not in (StoryRole.UPDATE.value, StoryRole.CONTRADICTION.value):
            return None
        story = await repos.stories.get(article.story_id)
        if story is None:
            return None
        return await repos.posts.message_of(story.lead_article_id, channel.id, language)

    async def _close(
        self,
        repos: Repositories,
        ctx: RunContext,
        row: Delivery,
        article: Article,
        status: DeliveryStatus,
        reason: str | None = None,
    ) -> None:
        await repos.deliveries.set(row, status, ctx.now(), reason)
        await settle(repos, article, ctx.now())
        await repos.commit()

    @staticmethod
    async def _warn(
        repos: Repositories,
        ctx: RunContext,
        level: str,
        event: str,
        article: Article,
        language: str,
        exc: Exception,
    ) -> None:
        context: dict[str, Any] = {"article": article.id, "language": language}
        await ctx.event(repos, level, event, **context, error=str(exc)[:200])
        await repos.commit()
