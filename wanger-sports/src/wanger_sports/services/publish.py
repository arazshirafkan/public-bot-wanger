"""PUBLISH: publish jobs → the target channel, at most once per (article, channel).

Protocol per item (from the core, ADR-004 of Wanger News):
claim (unique keys in ``published_posts``, committed) → send → record (committed).
- definite failure → ``failed`` (retried in a later run while attempts remain)
- unknown outcome (timeout after sending, 5xx) → ``uncertain``: never re-sent automatically
- a claim left behind by a crashed run → ``uncertain`` as well
- channel-level errors (bot not admin, chat not found) stop publishing for the run

Targets (spec B2): ``dry_run`` (default; the post is printed and the slot is recorded as
``dry_run`` so it is never sent later), ``test`` (the test channel) or, from Phase 2, ``main``
(the main channel: only with the AI active, so only Persian posts; the owner sets it).
Posts: the Persian template (C14) from the article's summary; without one, the Phase 1 post
(original title) — never in the main channel. The slot is per channel, so a post in the test
channel never blocks, nor repeats, the same article in the main channel.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from wanger_sports.adapters.telegram.client import (
    TelegramError,
    TelegramNotSent,
    TelegramRateLimited,
    TelegramUncertain,
)
from wanger_sports.config.models import AppConfig
from wanger_sports.db.repositories import Repositories, idempotency_key
from wanger_sports.db.tables import Article, Channel, ProcessingJob, PublishedPost
from wanger_sports.domain.chatref import ChatRef
from wanger_sports.domain.enums import (
    PUBLISHED_LIKE,
    ArticleStatus,
    ChannelRole,
    JobStatus,
    PostStatus,
    PublishMode,
    Stage,
    StoryRole,
    StoryStatus,
)
from wanger_sports.domain.freshness import too_old
from wanger_sports.domain.normalize import url_policy
from wanger_sports.domain.urls import clean_link
from wanger_sports.formatting.post import render_post
from wanger_sports.formatting.telegram_html import split_html
from wanger_sports.ports import BotApi, RateLimiter
from wanger_sports.services.context import RunContext
from wanger_sports.services.posts import PostBuilder

PREVIEW_CHAT = "preview"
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


class PublishSetupError(Exception):
    """Publishing cannot run (wrong mode, no channel, bot not admin). Nothing was sent."""


@dataclass(frozen=True, slots=True)
class Target:
    mode: PublishMode
    chat: ChatRef | None  # None: the virtual preview channel (dry run without a channel)

    @property
    def key(self) -> str:
        return PREVIEW_CHAT if self.chat is None else str(self.chat.api_value).lower()

    @property
    def role(self) -> ChannelRole:
        if self.chat is None:
            return ChannelRole.PREVIEW
        return ChannelRole.MAIN if self.mode is PublishMode.MAIN else ChannelRole.TEST


def resolve_target(
    mode: PublishMode,
    test: ChatRef | None,
    main: ChatRef | None,
    *,
    dry_run: bool,
    ai_active: bool = False,
) -> Target:
    """Where this run may post. The main channel (spec B2) only with Persian posts: AI active."""
    if dry_run or mode is PublishMode.DRY_RUN:
        return Target(PublishMode.DRY_RUN, test)
    if mode is PublishMode.MAIN:
        if not ai_active:
            raise PublishSetupError(
                "PUBLISH_MODE=main needs the Persian summaries: set WANGER_SPORTS_GEMINI_API_KEY "
                "(and keep ai.enabled). Without them use dry_run or test."
            )
        if main is None:
            raise PublishSetupError(
                "PUBLISH_MODE=main needs WANGER_SPORTS_TELEGRAM_CHANNEL_ID (the main channel)"
            )
        if test is not None and test == main:
            raise PublishSetupError("the test channel must not be the main channel")
        return Target(PublishMode.MAIN, main)
    if test is None:
        raise PublishSetupError("PUBLISH_MODE=test needs WANGER_SPORTS_TELEGRAM_TEST_CHANNEL_ID")
    if main is not None and test == main:
        raise PublishSetupError("the test channel must not be the main channel")
    return Target(PublishMode.TEST, test)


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
        self._posts = PostBuilder(config)

    # ---------------------------------------------------------------- setup checks
    async def check_channel(self, target: Target) -> None:
        """The bot must be an admin of the channel with the right to post (spec B1.8)."""
        if target.mode is PublishMode.DRY_RUN or target.chat is None:
            return
        if self._bot is None:
            raise PublishSetupError(
                f"PUBLISH_MODE={target.mode.value} needs WANGER_SPORTS_BOT_TOKEN"
            )
        try:
            me = await self._bot.call("getMe", idempotent=True)
            member = await self._bot.call(
                "getChatMember",
                {"chat_id": target.chat.api_value, "user_id": int(me["id"])},
                idempotent=True,
            )
        except TelegramError as exc:
            raise PublishSetupError(
                f"cannot check the channel {target.chat}: {exc.description[:200]} "
                "(is the id right, and is the bot a member?)"
            ) from None
        status = str(member.get("status", ""))
        if status == "creator":
            return
        if status != "administrator":
            raise PublishSetupError(
                f"the bot is not an admin of {target.chat} (status: {status or 'unknown'}). "
                "Add it as an administrator with the 'Post messages' right."
            )
        if member.get("can_post_messages") is False:
            raise PublishSetupError(f"the bot is an admin of {target.chat} but cannot post")

    async def channel_row(self, repos: Repositories, ctx: RunContext, target: Target) -> Channel:
        name = (
            "dry-run preview"
            if target.chat is None
            else f"{target.role.value} channel {target.chat}"
        )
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
            text = await self.build(repos, article, target)
            if text is None:  # no Persian text: never a title-only post in the main channel
                article.review_reason = "no_persian_text"
                await repos.articles.set_status(
                    article, ArticleStatus.PENDING_REVIEW, ctx.now(), "no Persian text"
                )
                await repos.jobs.finish(job, JobStatus.SKIPPED, ctx.now(), error="no summary")
                await repos.commit()
                continue
            handled += 1
            if target.mode is PublishMode.DRY_RUN:
                await self._preview(repos, ctx, job, article, channel, text, report)
                continue
            stop = await self._publish_one(repos, ctx, target, job, article, channel, text, report)
            if stop:
                break
        return report

    async def build(self, repos: Repositories, article: Article, target: Target) -> str | None:
        """The Persian post (C14) when the article has a summary; the Phase 1 post otherwise,
        except in the main channel (None)."""
        persian = await self._posts.build(repos, article)
        if persian is not None:
            return persian
        if target.role is ChannelRole.MAIN:
            return None
        return self.render(article)

    def render(self, article: Article) -> str:
        source = self._cfg.source(article.source_id)
        hashtags = list((article.classification or {}).get("hashtags") or [])
        return render_post(
            title=article.title_original,
            source_name=source.name if source else article.source_id,
            url=clean_link(article.url, url_policy(self._cfg.pipeline.dedup)),
            hashtags=hashtags,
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
        sport = (article.classification or {}).get("sport")
        ctx.out(
            f"=== [dry-run] #{article.id} {article.source_id} sport={sport} "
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
        existing = await repos.posts.get(idempotency_key(article.id, channel.id))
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
            run_id=ctx.run_id,
            now=ctx.now(),
            max_attempts=cfg.max_attempts,
        )
        if post is None:
            await self._already(repos, ctx, job, article, channel)
            return False
        await repos.commit()  # the claim is durable BEFORE anything is sent
        reply_to = await self._reply_to(repos, article, channel)

        try:
            await self._limiter.wait(f"chat:{target.key}")
            message_ids = await self._send(target, text, reply_to)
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
        await repos.articles.set_status(
            article, ArticleStatus.PUBLISHED, now, f"sent to {target.role.value}"
        )
        await repos.jobs.finish(job, JobStatus.DONE, now, details={"message_ids": message_ids})
        await self._story_published(repos, article, now)
        await repos.commit()
        report.sent += 1
        return False

    async def _reply_to(
        self, repos: Repositories, article: Article, channel: Channel
    ) -> int | None:
        """Phase 3: an update of a published story is a reply to the story's post."""
        if article.story_role != StoryRole.UPDATE.value or article.story_id is None:
            return None
        story = await repos.stories.get(article.story_id)
        if story is None or story.lead_article_id is None:
            return None
        return await repos.stories.sent_message(story.lead_article_id, channel.id)

    @staticmethod
    async def _story_published(repos: Repositories, article: Article, now: datetime) -> None:
        if article.story_id is None:
            return
        story = await repos.stories.get(article.story_id)
        if story is None:
            return
        if story.status == StoryStatus.OPEN.value:
            story.status = StoryStatus.PUBLISHED.value
            story.published_at = now
        story.timeline = [
            *story.timeline,
            {"at": now.isoformat(), "kind": "published", "article": article.id},
        ]

    async def _send(self, target: Target, text: str, reply_to: int | None = None) -> list[int]:
        assert self._bot is not None
        assert target.chat is not None
        ids: list[int] = []
        for chunk in split_html(text, self._cfg.pipeline.publish.message_limit):
            payload: dict[str, Any] = {
                "chat_id": target.chat.api_value,
                "text": chunk,
                "parse_mode": "HTML",
                "link_preview_options": {
                    "is_disabled": not self._cfg.pipeline.publish.link_preview
                },
            }
            if ids:
                payload["reply_parameters"] = {"message_id": ids[0]}
            elif reply_to is not None:  # the story's post may be gone: send anyway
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

    async def publish_text(
        self, repos: Repositories, ctx: RunContext, target: Target, key: str, text: str
    ) -> str:
        """Phase 4: a post that is not an article (a match result, a day's fixtures), with the
        same claim → send → record protocol. Returns sent | exists | preview | failed |
        uncertain | rate_limited. A dry run prints it and records nothing."""
        if target.mode is PublishMode.DRY_RUN or self._bot is None or target.chat is None:
            ctx.out(f"--- [{key} → {target.key}] ---\n{text}\n")
            return "preview"
        channel = await self.channel_row(repos, ctx, target)
        post = await repos.posts.claim_key(
            key=f"{key}:{channel.id}", channel_id=channel.id, run_id=ctx.run_id, now=ctx.now()
        )
        if post is None:
            return "exists"
        await repos.commit()
        try:
            await self._limiter.wait(f"chat:{target.key}")
            ids = await self._send(target, text)
        except TelegramRateLimited as exc:
            await repos.posts.finish(post, PostStatus.FAILED, ctx.now(), error=str(exc))
            await repos.commit()
            return "rate_limited"
        except TelegramUncertain as exc:
            await repos.posts.finish(post, PostStatus.UNCERTAIN, ctx.now(), error=str(exc))
            await repos.commit()
            return "uncertain"
        except TelegramNotSent as exc:
            await repos.posts.finish(post, PostStatus.FAILED, ctx.now(), error=str(exc))
            await repos.commit()
            return "failed"
        await repos.posts.finish(post, PostStatus.SENT, ctx.now(), message_ids=ids, text=text)
        await repos.commit()
        return "sent"

    async def reconcile_stale_claims(self, repos: Repositories, ctx: RunContext) -> None:
        ttl = timedelta(minutes=self._cfg.pipeline.publish.claim_ttl_minutes)
        for post in await repos.posts.stale_claims(ctx.now() - ttl):
            now = ctx.now()
            await repos.posts.finish(
                post, PostStatus.UNCERTAIN, now, error="claim expired: a run stopped mid-send"
            )
            article = await repos.articles.get(post.article_id) if post.article_id else None
            if article is not None and article.status not in {s.value for s in PUBLISHED_LIKE}:
                await repos.articles.set_status(
                    article, ArticleStatus.UNCERTAIN, now, "claim expired"
                )
            await ctx.event(repos, "error", "post_uncertain", post=post.idempotency_key)
            await repos.commit()
