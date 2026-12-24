"""PUBLISH: publish jobs → the target channel, at most once per (article, channel).

Protocol per item (from the reference bots' core):
claim (unique keys in ``published_posts``, committed) → send → record (committed).
- definite failure → ``failed`` (retried in a later run while attempts remain)
- unknown outcome (timeout after sending, 5xx) → ``uncertain``: never re-sent automatically
- a claim left behind by a crashed run → ``uncertain`` as well
- channel-level errors (bot not admin, chat not found) stop publishing for the run

Phase 1 targets: ``dry_run`` (default; the post is printed and the slot is recorded as
``dry_run`` so it is never sent later) or ``test`` (the test channel only). ``main`` is refused.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from wanger_study.config.models import INTERNATIONAL, AppConfig
from wanger_study.core.chatref import ChatRef
from wanger_study.core.telegram.client import (
    TelegramError,
    TelegramNotSent,
    TelegramRateLimited,
    TelegramUncertain,
)
from wanger_study.core.telegram_html import split_html
from wanger_study.core.urls import clean_link
from wanger_study.db.repositories import Repositories, idempotency_key
from wanger_study.db.tables import Article, Channel, ProcessingJob, PublishedPost
from wanger_study.domain.deadlines import DeadlineSet
from wanger_study.domain.enums import (
    PUBLISHED_LIKE,
    ArticleStatus,
    ChannelRole,
    JobStatus,
    PostStatus,
    PublishMode,
    Stage,
)
from wanger_study.domain.facts import FactReader
from wanger_study.domain.freshness import too_old
from wanger_study.domain.normalize import url_policy
from wanger_study.formatting.post import (
    STATUS_EARLY,
    STATUS_OFFICIAL,
    PostContent,
    render_post,
    short_summary,
)
from wanger_study.ports import BotApi, RateLimiter
from wanger_study.services.context import RunContext
from wanger_study.services.ingest import deadline_passed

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
        return ChannelRole.PREVIEW if self.chat is None else ChannelRole.TEST


def resolve_target(
    mode: PublishMode, test: ChatRef | None, main: ChatRef | None, *, dry_run: bool
) -> Target:
    """Where Phase 1 may post. The main channel is never a target before Phase 2."""
    if dry_run or mode is PublishMode.DRY_RUN:
        return Target(PublishMode.DRY_RUN, test)
    if mode is PublishMode.MAIN:
        raise PublishSetupError(
            "PUBLISH_MODE=main is refused in Phase 1: the main channel opens only after the "
            "Persian texts (Phase 2) and the owner's approval. Use dry_run or test."
        )
    if test is None:
        raise PublishSetupError("PUBLISH_MODE=test needs WANGER_STUDY_TELEGRAM_TEST_CHANNEL_ID")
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
    held: int = 0
    skipped: str | None = None
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "sent": self.sent,
            "previewed": self.previewed,
            "failed": self.failed,
            "uncertain": self.uncertain,
            "expired": self.expired,
            "held": self.held,
            "skipped": self.skipped,
        }


class PublishService:
    def __init__(self, config: AppConfig, bot: BotApi | None, limiter: RateLimiter) -> None:
        self._cfg = config
        self._bot = bot
        self._limiter = limiter
        self._facts = FactReader(config.facts)

    # ---------------------------------------------------------------- setup checks
    async def check_channel(self, target: Target) -> None:
        """The bot must be an admin of the channel with the right to post."""
        if target.mode is PublishMode.DRY_RUN or target.chat is None:
            return
        if self._bot is None:
            raise PublishSetupError("PUBLISH_MODE=test needs WANGER_STUDY_BOT_TOKEN")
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
            deadlines = await repos.deadlines.current(article.id)
            blocked = self._blocked(article, deadlines, ctx.now())
            if blocked is not None:
                status, reason = blocked
                await repos.articles.set_status(article, status, ctx.now(), reason)
                await repos.jobs.finish(job, JobStatus.SKIPPED, ctx.now(), error=reason)
                await repos.commit()
                if status is ArticleStatus.EXPIRED:
                    report.expired += 1
                else:
                    report.held += 1
                continue
            handled += 1
            text = self.render(article, deadlines, ctx.now())
            if target.mode is PublishMode.DRY_RUN:
                await self._preview(repos, ctx, job, article, channel, text, report)
                continue
            stop = await self._publish_one(repos, ctx, target, job, article, channel, text, report)
            if stop:
                break
        return report

    def _blocked(
        self, article: Article, deadlines: DeadlineSet, now: datetime
    ) -> tuple[ArticleStatus, str] | None:
        """The last gate, right before sending. It repeats the rules that must never fail."""
        if too_old(article.effective_at, now, self._cfg.pipeline.publish.max_article_age_hours):
            return ArticleStatus.EXPIRED, "too old to publish"
        if deadline_passed(article.category, deadlines, now):
            return ArticleStatus.EXPIRED, "the deadline has passed"
        category = self._cfg.categories.get(article.category)
        source = self._cfg.source(article.source_id)
        if category is None or category.owner_approval:
            return ArticleStatus.HELD, "needs the owner's approval"
        if source is None or not source.is_official:
            return ArticleStatus.HELD, "unofficial_source"
        if deadlines.unclear:
            return ArticleStatus.HELD, "unclear deadline"
        return None

    def render(self, article: Article, deadlines: DeadlineSet, now: datetime) -> str:
        source = self._cfg.source(article.source_id)
        category = self._cfg.categories.get(article.category)
        body = "\n".join(
            part for part in (article.description_original, article.content_original) if part
        )
        summary = article.description_original if source is not None and source.excerpt else ""
        post = PostContent(
            icon=category.icon if category else "",
            title=article.title_original,
            countries=[self._country(c) for c in article.countries],
            levels=self._cfg.levels.names(article.levels),
            summary=short_summary(summary),
            opportunity=category is not None and category.opportunity,
            facts=self._facts.read(article.title_original, body),
            deadlines=deadlines,
            status=STATUS_OFFICIAL if source is not None and source.is_official else STATUS_EARLY,
            source_name=source.name if source else article.source_id,
            url=clean_link(article.url, url_policy(self._cfg.pipeline.dedup)),
            hashtags=list((article.classification or {}).get("hashtags") or []),
        )
        return render_post(post, now, self._cfg.pipeline.publish.message_limit)

    def _country(self, country_id: str) -> str:
        if country_id == INTERNATIONAL:
            return "🌐 چند کشور"
        country = self._cfg.countries.get(country_id)
        return f"{country.flag} {country.name_fa}" if country else country_id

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
        ctx.out(
            f"=== [dry-run] #{article.id} {article.source_id} category={article.category} "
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

        try:
            await self._limiter.wait(f"chat:{target.key}")
            message_ids = await self._send(target, text)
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

    async def _send(self, target: Target, text: str) -> list[int]:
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
            if article is not None and article.status not in {s.value for s in PUBLISHED_LIKE}:
                await repos.articles.set_status(
                    article, ArticleStatus.UNCERTAIN, now, "claim expired"
                )
            await ctx.event(repos, "error", "post_uncertain", post=post.idempotency_key)
            await repos.commit()
