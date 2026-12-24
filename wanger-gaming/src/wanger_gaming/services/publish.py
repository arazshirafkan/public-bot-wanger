"""PUBLISH without the AI (Phase 1): publish jobs → the test channel, the source's own title.

Used only while no AI key exists; services/deliver.py publishes the checked language texts with
the same protocol, at most once per (article, channel, language).

Protocol per item (from the core, ADR-004 of Wanger News):
claim (unique keys in ``published_posts``, committed) → send → record (committed).
- definite failure → ``failed`` (retried in a later run while attempts remain)
- unknown outcome (timeout after sending, 5xx) → ``uncertain``: never re-sent automatically
- a claim left behind by a crashed run → ``uncertain`` as well
- channel-level errors (bot not admin, chat not found) stop publishing for the run

A dry run prints the post and records the slot as ``dry_run``, so it is never sent later.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from wanger_gaming.adapters.telegram.client import (
    TelegramError,
    TelegramNotSent,
    TelegramRateLimited,
    TelegramUncertain,
)
from wanger_gaming.config.models import AppConfig
from wanger_gaming.db.repositories import ORIGINAL_LANGUAGE, Repositories, idempotency_key
from wanger_gaming.db.tables import Article, Channel, ProcessingJob, PublishedPost
from wanger_gaming.domain.chatref import ChatRef
from wanger_gaming.domain.enums import (
    OPEN_DELIVERIES,
    PUBLISHED_LIKE,
    ArticleStatus,
    DeliveryStatus,
    EventType,
    JobStatus,
    PostStatus,
    PublishMode,
    Stage,
)
from wanger_gaming.domain.freshness import too_old
from wanger_gaming.domain.normalize import url_policy
from wanger_gaming.domain.urls import clean_link
from wanger_gaming.formatting.post import render_post
from wanger_gaming.formatting.telegram_html import split_html
from wanger_gaming.ports import BotApi, RateLimiter
from wanger_gaming.services.context import RunContext
from wanger_gaming.services.targets import PublishSetupError, Target

#: Telegram error descriptions that concern the channel, not the post: stop, don't burn attempts.
CHAT_LEVEL_ERRORS = (
    "chat not found",
    "not enough rights",
    "need administrator rights",
    "bot is not a member",
    "bot was kicked",
    "have no rights",
    "chat_admin_required",
    "channel_private",
    "peer_id_invalid",
)


def is_chat_level(exc: TelegramNotSent) -> bool:
    if exc.code == 403:
        return True
    description = (exc.description or "").lower()
    return any(marker in description for marker in CHAT_LEVEL_ERRORS)


#: how the article ends when no language is open any more: the first match wins
_ENDINGS = (
    (DeliveryStatus.SENT, ArticleStatus.PUBLISHED, "sent"),
    (DeliveryStatus.PREVIEWED, ArticleStatus.PREVIEWED, "dry run"),
    (DeliveryStatus.UNCERTAIN, ArticleStatus.UNCERTAIN, "unknown outcome"),
    (DeliveryStatus.FAILED, ArticleStatus.FAILED, "Telegram refused it"),
    (DeliveryStatus.REJECTED, ArticleStatus.FAILED, "no translation passed the checks"),
    (DeliveryStatus.EXPIRED, ArticleStatus.EXPIRED, "too old to publish"),
)


async def settle(repos: Repositories, article: Article, now: datetime) -> None:
    """Close an item once no language of it is open any more."""
    found = {row.status for row in await repos.deliveries.of(article.id)}
    if article.status != ArticleStatus.QUEUED.value or found & {s.value for s in OPEN_DELIVERIES}:
        return
    for delivery, status, reason in _ENDINGS:
        if delivery.value in found:
            await repos.articles.set_status(article, status, now, reason)
            return


@dataclass(slots=True)
class PublishReport:
    sent: int = 0
    previewed: int = 0
    failed: int = 0
    uncertain: int = 0
    expired: int = 0
    skipped: str | None = None
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "sent": self.sent,
            "previewed": self.previewed,
            "failed": self.failed,
            "uncertain": self.uncertain,
            "expired": self.expired,
            "skipped": self.skipped,
        }


class PublishService:
    def __init__(self, config: AppConfig, bot: BotApi | None, limiter: RateLimiter) -> None:
        self._cfg = config
        self._bot = bot
        self._limiter = limiter

    # ---------------------------------------------------------------- setup checks
    async def check_channel(self, target: Target) -> None:
        """The bot must be an admin of the channel with the right to post."""
        if target.mode is not PublishMode.DRY_RUN and target.chat is not None:
            await self.check_chat(target.chat)

    async def check_chat(self, chat: ChatRef) -> None:
        if self._bot is None:
            raise PublishSetupError("publishing needs WANGER_GAMING_BOT_TOKEN")
        try:
            me = await self._bot.call("getMe", idempotent=True)
            member = await self._bot.call(
                "getChatMember",
                {"chat_id": chat.api_value, "user_id": int(me["id"])},
                idempotent=True,
            )
        except TelegramError as exc:
            raise PublishSetupError(
                f"cannot check the channel {chat}: {exc.description[:200]} "
                "(is the id right, and is the bot a member?)"
            ) from None
        status = str(member.get("status", ""))
        if status == "creator":
            return
        if status != "administrator":
            raise PublishSetupError(
                f"the bot is not an admin of {chat} (status: {status or 'unknown'}). "
                "Add it as an administrator with the 'Post messages' right."
            )
        if member.get("can_post_messages") is False:
            raise PublishSetupError(f"the bot is an admin of {chat} but cannot post")

    async def channel_row(self, repos: Repositories, ctx: RunContext, target: Target) -> Channel:
        name = "dry-run preview" if target.chat is None else f"test channel {target.chat}"
        return await repos.channels.ensure(target.key, target.role, name, ctx.now())

    # ---------------------------------------------------------------- the stage
    async def run(self, repos: Repositories, ctx: RunContext, target: Target) -> PublishReport:
        report = PublishReport()
        cfg = self._cfg.pipeline.publish
        await self.reconcile_stale_claims(repos, ctx)
        channel = await self.channel_row(repos, ctx, target)
        await repos.commit()
        limit = cfg.max_posts_per_run
        lease = timedelta(minutes=cfg.claim_ttl_minutes)
        handled = 0
        while handled < limit:
            jobs = await repos.jobs.claim(Stage.PUBLISH, ctx.run_id, ctx.now(), lease, 1)
            await repos.commit()
            if not jobs:
                break
            job = jobs[0]
            article = await repos.articles.get(job.article_id)
            if article is None or article.status != ArticleStatus.QUEUED.value:
                await repos.jobs.finish(job, JobStatus.SKIPPED, ctx.now(), error="not queued")
                await repos.commit()
                continue
            if too_old(article.effective_at, ctx.now(), cfg.max_article_age_hours):
                await repos.articles.set_status(
                    article, ArticleStatus.EXPIRED, ctx.now(), "too old to publish"
                )
                await repos.jobs.finish(job, JobStatus.SKIPPED, ctx.now(), error="expired")
                await repos.commit()
                report.expired += 1
                continue
            handled += 1
            text = self.render(article)
            if target.mode is PublishMode.DRY_RUN:
                await self._preview(repos, ctx, job, article, channel, text, report)
                continue
            stop = await self._publish_one(repos, ctx, target, job, article, channel, text, report)
            if stop:
                break
        return report

    def render(self, article: Article) -> str:
        source = self._cfg.source(article.source_id)
        found = article.classification or {}
        return render_post(
            title=article.title_original,
            source_name=source.name if source else article.source_id,
            url=clean_link(article.url, url_policy(self._cfg.pipeline.dedup)),
            event_type=EventType(article.event_type),
            official=source is not None and source.official,
            platforms=list(found.get("platform_names") or []),
            hashtags=list(found.get("hashtags") or []),
            limit=self._cfg.pipeline.publish.message_limit,
        )

    async def _preview(
        self,
        repos: Repositories,
        ctx: RunContext,
        job: ProcessingJob,
        article: Article,
        channel: Channel,
        text: str,
        report: PublishReport,
    ) -> None:
        now = ctx.now()
        post = await repos.posts.claim(
            article_id=article.id,
            channel_id=channel.id,
            language=ORIGINAL_LANGUAGE,
            run_id=ctx.run_id,
            now=now,
            max_attempts=self._cfg.pipeline.publish.max_attempts,
        )
        if post is None:
            await self._already(repos, ctx, job, article, channel)
            return
        await repos.posts.finish(post, PostStatus.DRY_RUN, now, text=text)
        await repos.articles.set_status(article, ArticleStatus.PREVIEWED, now, "dry run")
        await repos.jobs.finish(job, JobStatus.DONE, now, details={"dry_run": True})
        await repos.commit()
        ctx.out(
            f"=== [dry-run] #{article.id} {article.source_id} event={article.event_type} "
            f"→ {channel.telegram_chat_id}\n{text}\n"
        )
        report.previewed += 1

    async def _already(
        self,
        repos: Repositories,
        ctx: RunContext,
        job: ProcessingJob,
        article: Article,
        channel: Channel,
    ) -> None:
        """The slot is taken (sent, uncertain, previewed or claimed elsewhere): never resend."""
        existing = await repos.posts.get(idempotency_key(article.id, channel.id, ORIGINAL_LANGUAGE))
        status = {
            PostStatus.SENT.value: ArticleStatus.PUBLISHED,
            PostStatus.UNCERTAIN.value: ArticleStatus.UNCERTAIN,
            PostStatus.DRY_RUN.value: ArticleStatus.PREVIEWED,
        }.get(existing.status if existing else "")
        if status is not None:
            await repos.articles.set_status(article, status, ctx.now(), "already posted")
        await repos.jobs.finish(job, JobStatus.SKIPPED, ctx.now(), error="already claimed")
        await repos.commit()
        ctx.count("already_claimed")

    async def _publish_one(
        self,
        repos: Repositories,
        ctx: RunContext,
        target: Target,
        job: ProcessingJob,
        article: Article,
        channel: Channel,
        text: str,
        report: PublishReport,
    ) -> bool:
        """Returns True when publishing must stop for this run."""
        cfg = self._cfg.pipeline.publish
        post = await repos.posts.claim(
            article_id=article.id,
            channel_id=channel.id,
            language=ORIGINAL_LANGUAGE,
            run_id=ctx.run_id,
            now=ctx.now(),
            max_attempts=cfg.max_attempts,
        )
        if post is None:
            await self._already(repos, ctx, job, article, channel)
            return False
        await repos.commit()  # the claim is durable BEFORE anything is sent

        try:
            await self._limiter.wait(f"chat:{target.key}")
            assert target.chat is not None
            message_ids = await self.send(target.chat, text)
        except TelegramRateLimited as exc:
            await self._failed(repos, ctx, post, job, article, exc, count_attempt=False)
            report.errors.append(f"rate limited {exc.retry_after}s")
            return True
        except TelegramUncertain as exc:
            now = ctx.now()
            await repos.posts.finish(post, PostStatus.UNCERTAIN, now, error=str(exc))
            await repos.articles.set_status(article, ArticleStatus.UNCERTAIN, now, str(exc))
            await repos.jobs.finish(job, JobStatus.FAILED, now, error=f"uncertain: {exc}")
            await ctx.event(
                repos, "error", "post_uncertain", article=article.id, error=str(exc)[:200]
            )
            await repos.commit()
            report.uncertain += 1
            return False
        except TelegramNotSent as exc:
            chat_level = is_chat_level(exc)
            await self._failed(repos, ctx, post, job, article, exc, count_attempt=not chat_level)
            report.failed += 1
            report.errors.append(str(exc)[:200])
            if chat_level:
                await ctx.event(
                    repos,
                    "error",
                    "channel_not_writable",
                    channel=str(target.chat),
                    error=exc.description[:200],
                    hint="the bot must be an admin of the channel with the right to post",
                )
                await repos.commit()
                return True
            return False

        now = ctx.now()
        await repos.posts.finish(post, PostStatus.SENT, now, message_ids=message_ids, text=text)
        await repos.articles.set_status(article, ArticleStatus.PUBLISHED, now, "sent to test")
        await repos.jobs.finish(job, JobStatus.DONE, now, details={"message_ids": message_ids})
        await repos.commit()
        report.sent += 1
        return False

    async def send(
        self, chat: ChatRef, text: str, *, reply_to: int | None = None, silent: bool = False
    ) -> list[int]:
        assert self._bot is not None
        ids: list[int] = []
        for chunk in split_html(text, self._cfg.pipeline.publish.message_limit):
            payload: dict[str, Any] = {
                "chat_id": chat.api_value,
                "text": chunk,
                "parse_mode": "HTML",
                "link_preview_options": {
                    "is_disabled": not self._cfg.pipeline.publish.link_preview
                },
            }
            if silent:
                payload["disable_notification"] = True
            if ids:
                payload["reply_parameters"] = {"message_id": ids[0]}
            elif reply_to is not None:  # the story's post may have been deleted since
                payload["reply_parameters"] = {
                    "message_id": reply_to,
                    "allow_sending_without_reply": True,
                }
            try:
                result = await self._bot.call("sendMessage", payload)
            except TelegramNotSent as exc:
                if ids:  # part of the post is out: a retry would repeat it
                    raise TelegramUncertain(f"partially sent ({len(ids)} parts): {exc}") from exc
                raise
            ids.append(int(result["message_id"]))
        return ids

    async def _failed(
        self,
        repos: Repositories,
        ctx: RunContext,
        post: PublishedPost,
        job: ProcessingJob,
        article: Article,
        exc: TelegramNotSent,
        *,
        count_attempt: bool,
    ) -> None:
        now = ctx.now()
        if not count_attempt:
            post.attempts = max(0, post.attempts - 1)
        await repos.posts.finish(post, PostStatus.FAILED, now, error=str(exc))
        exhausted = post.attempts >= self._cfg.pipeline.publish.max_attempts
        permanent = count_attempt and exc.code == 400
        if count_attempt and (exhausted or permanent):
            await repos.articles.set_status(article, ArticleStatus.FAILED, now, str(exc))
            await repos.jobs.finish(job, JobStatus.FAILED, now, error=str(exc))
        else:
            wait = exc.retry_after if isinstance(exc, TelegramRateLimited) else 0.0
            await repos.jobs.finish(
                job, JobStatus.PENDING, now, error=str(exc), retry_at=now + timedelta(seconds=wait)
            )
        await ctx.event(repos, "warning", "post_failed", article=article.id, error=str(exc)[:200])
        await repos.commit()

    async def reconcile_stale_claims(self, repos: Repositories, ctx: RunContext) -> None:
        ttl = timedelta(minutes=self._cfg.pipeline.publish.claim_ttl_minutes)
        for post in await repos.posts.stale_claims(ctx.now() - ttl):
            now = ctx.now()
            await repos.posts.finish(
                post, PostStatus.UNCERTAIN, now, error="claim expired: a run stopped mid-send"
            )
            article = await repos.articles.get(post.article_id) if post.article_id else None
            if article is not None and post.language != ORIGINAL_LANGUAGE:
                for row in await repos.deliveries.of(article.id):
                    if row.language == post.language:
                        await repos.deliveries.set(
                            row, DeliveryStatus.UNCERTAIN, now, "claim expired"
                        )
                await settle(repos, article, now)
            elif article is not None and article.status not in {s.value for s in PUBLISHED_LIKE}:
                await repos.articles.set_status(
                    article, ArticleStatus.UNCERTAIN, now, "claim expired"
                )
            await ctx.event(repos, "error", "post_uncertain", post=post.idempotency_key)
            await repos.commit()
