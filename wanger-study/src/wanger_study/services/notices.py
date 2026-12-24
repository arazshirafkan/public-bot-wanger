"""Messages that are not news items: deadline reminders, the calendar and the weekly report.

The same promise as for posts: claim (unique key, committed) → send → record. An unknown outcome is
never repeated; a definite failure is retried in a later run while attempts remain and it is still
due. A dry run prints what would go out and claims nothing.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from wanger_study.config.models import AppConfig
from wanger_study.core.telegram.client import (
    TelegramNotSent,
    TelegramRateLimited,
    TelegramUncertain,
)
from wanger_study.db.repositories import Repositories
from wanger_study.domain.enums import NoticeKind, PostStatus, PublishMode
from wanger_study.domain.schedule import reminder_stage, weekly_slot
from wanger_study.formatting.notices import (
    Entry,
    render_calendar,
    render_owner_report,
    render_reminder,
    render_weekly,
)
from wanger_study.ports import BotApi, RateLimiter
from wanger_study.services.calls import Call, CallService
from wanger_study.services.context import RunContext
from wanger_study.services.posts import PostBuilder
from wanger_study.services.publish import Target, is_chat_level
from wanger_study.services.sending import send_html

WEEK = timedelta(days=7)


@dataclass(slots=True)
class NoticeReport:
    sent: Counter[str] = field(default_factory=Counter)
    failed: int = 0
    uncertain: int = 0
    #: the chat cannot be written to, or Telegram asked us to wait
    stopped: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"sent": dict(self.sent), "failed": self.failed, "uncertain": self.uncertain}


@dataclass(frozen=True, slots=True)
class Notice:
    kind: NoticeKind
    key: str
    chat: int | str
    text: str
    article_id: int | None = None
    reply_to: int | None = None
    keyboard: list[list[dict[str, Any]]] | None = None


class NoticeSender:
    """Claim → send → record for one message."""

    def __init__(self, config: AppConfig, bot: BotApi | None, limiter: RateLimiter) -> None:
        self._cfg = config.pipeline.publish
        self._bot = bot
        self._limiter = limiter

    async def send(
        self, repos: Repositories, ctx: RunContext, notice: Notice, report: NoticeReport
    ) -> str:
        """sent | preview | exists | failed | blocked | uncertain"""
        chat = str(notice.chat).lower()
        key = f"{notice.key}:chat:{chat}"
        if ctx.dry_run or self._bot is None:
            ctx.out(f"=== [dry-run] {key}\n{notice.text}\n")
            report.sent[f"preview:{notice.kind.value}"] += 1
            return "preview"
        row = await repos.notices.claim(
            key=key,
            kind=notice.kind,
            chat=chat,
            article_id=notice.article_id,
            now=ctx.now(),
            max_attempts=self._cfg.max_attempts,
        )
        await repos.commit()  # the claim is durable BEFORE anything is sent
        if row is None:
            return "exists"
        try:
            await self._limiter.wait(f"chat:{chat}")
            ids = await send_html(
                self._bot,
                notice.chat,
                notice.text,
                limit=self._cfg.message_limit,
                reply_to=notice.reply_to,
                keyboard=notice.keyboard,
            )
        except TelegramUncertain as exc:
            await repos.notices.finish(row, PostStatus.UNCERTAIN, ctx.now(), error=str(exc))
            await ctx.event(repos, "error", "notice_uncertain", kind=notice.kind.value)
            await repos.commit()
            report.uncertain += 1
            return "uncertain"
        except TelegramNotSent as exc:
            chat_level = is_chat_level(exc)
            if isinstance(exc, TelegramRateLimited) or chat_level:
                row.attempts = max(0, row.attempts - 1)
            await repos.notices.finish(row, PostStatus.FAILED, ctx.now(), error=str(exc))
            await repos.commit()
            report.failed += 1
            report.stopped = report.stopped or isinstance(exc, TelegramRateLimited)
            return "blocked" if chat_level else "failed"
        # the text of a private message is not kept
        kept = None if isinstance(notice.chat, int) and notice.chat > 0 else notice.text
        await repos.notices.finish(row, PostStatus.SENT, ctx.now(), message_ids=ids, text=kept)
        await repos.commit()
        report.sent[notice.kind.value] += 1
        return "sent"

    async def reconcile(self, repos: Repositories, ctx: RunContext) -> None:
        """A claim left behind by a crash may be out: never sent again."""
        ttl = timedelta(minutes=self._cfg.claim_ttl_minutes)
        if await repos.notices.expire_claims(ctx.now() - ttl, ctx.now()):
            await ctx.event(repos, "error", "notice_uncertain", kind="stale claims")
        await repos.commit()


class NoticeService:
    def __init__(
        self, config: AppConfig, sender: NoticeSender, calls: CallService, posts: PostBuilder
    ) -> None:
        self._cfg = config
        self._sender = sender
        self._calls = calls
        self._posts = posts
        self._zone = ZoneInfo(config.pipeline.timezone)

    async def run(self, repos: Repositories, ctx: RunContext, target: Target) -> NoticeReport:
        report = NoticeReport()
        if target.chat is None:
            return report
        if target.mode is not PublishMode.DRY_RUN:
            await self._sender.reconcile(repos, ctx)
        calls = await self._calls.published(repos, target.key)
        for notice in [
            *await self._reminders(repos, ctx, target, calls),
            *await self._weekly(repos, ctx, target, calls),
        ]:
            outcome = await self._sender.send(repos, ctx, notice, report)
            if report.stopped or (outcome == "blocked" and notice.chat == target.chat.api_value):
                break
        return report

    # ---------------------------------------------------------------- reminders
    async def _reminders(
        self, repos: Repositories, ctx: RunContext, target: Target, calls: list[Call]
    ) -> list[Notice]:
        cfg = self._cfg.pipeline.reminders
        now = ctx.now()
        assert target.chat is not None
        if not cfg.enabled or not cfg.from_hour <= now.astimezone(self._zone).hour < cfg.to_hour:
            return []
        quiet = timedelta(days=cfg.quiet_days_after_post)
        found: list[tuple[int, Notice]] = []
        for call in calls:
            posted = call.post.sent_at
            if call.disputed or (posted is not None and now - posted < quiet):
                continue
            for deadline in call.open(now):
                left = deadline.days_left(now)
                stage = None if left is None else reminder_stage(left, cfg.days, cfg.grace_days)
                if left is None or stage is None:
                    continue
                key = f"reminder:{call.key}:{deadline.date}:{stage}"
                if await repos.notices.done(f"{key}:chat:{target.key}"):
                    continue
                text = render_reminder(
                    call.title,
                    deadline,
                    await self._posts.status(repos, call.article),
                    self._posts.source_name(call.article),
                    self._posts.link(call.article),
                    now,
                )
                ids = call.post.message_ids
                notice = Notice(
                    NoticeKind.REMINDER,
                    key,
                    target.chat.api_value,
                    text,
                    call.article.id,
                    ids[0] if ids else None,
                )
                found.append((left, notice))
        found.sort(key=lambda pair: pair[0])  # the most urgent first; the rest at the next run
        return [notice for _, notice in found[: cfg.max_per_run]]

    # ---------------------------------------------------------------- weekly
    async def _weekly(
        self, repos: Repositories, ctx: RunContext, target: Target, calls: list[Call]
    ) -> list[Notice]:
        assert target.chat is not None
        now = ctx.now()
        local = now.astimezone(self._zone)
        chat = target.chat.api_value
        out: list[Notice] = []
        cfg = self._cfg.pipeline.calendar
        slot = weekly_slot(local, cfg.weekday, cfg.hour, cfg.catch_up_hours)
        if cfg.enabled and slot is not None:
            text = self.calendar(calls, now)
            if text is not None:
                out.append(Notice(NoticeKind.CALENDAR, f"calendar:{slot.date()}", chat, text))
        report = self._cfg.pipeline.weekly_report
        slot = weekly_slot(local, report.weekday, report.hour, report.catch_up_hours)
        if report.enabled and slot is not None:
            text = await self._channel_week(repos, target, calls, slot, now)
            if text is not None:
                out.append(Notice(NoticeKind.WEEKLY, f"weekly:{slot.date()}", chat, text))
            if ctx.owner_id is not None:
                text = await self.owner_week(repos, slot)
                key = f"owner_report:{slot.date()}"
                out.append(Notice(NoticeKind.OWNER_REPORT, key, ctx.owner_id, text))
        return out

    def calendar(self, calls: list[Call], now: datetime) -> str | None:
        """None: no deadline is coming."""
        cfg = self._cfg.pipeline.calendar
        entries = [
            self._entry(call, deadline)
            for call in calls
            if not call.disputed
            for deadline in call.open(now)
            if (deadline.days_left(now) or 0) <= cfg.horizon_days
        ]
        if not entries:
            return None
        entries.sort(key=lambda e: (str(e.deadline.date) if e.deadline else "", e.title))
        shown = entries[: cfg.max_entries]
        limit = self._cfg.pipeline.publish.message_limit
        return render_calendar(shown, len(entries) - len(shown), now, limit)

    async def current_calendar(
        self, repos: Repositories, target: Target, now: datetime
    ) -> str | None:
        return self.calendar(await self._calls.published(repos, target.key), now)

    def _entry(self, call: Call, deadline: Any) -> Entry:
        countries = [self._cfg.countries.get(c) for c in call.article.countries]
        return Entry(
            title=call.title,
            flags="".join(c.flag for c in countries if c),
            url=call.channel_url or self._posts.link(call.article),
            deadline=deadline,
        )

    async def _channel_week(
        self,
        repos: Repositories,
        target: Target,
        calls: list[Call],
        until: datetime,
        now: datetime,
    ) -> str | None:
        since = until - WEEK
        by_category, corrections = await repos.posts.week(target.key, since, until)
        if not by_category and not corrections:
            return None
        counts = [
            (f"{c.icon} {c.name_fa}", by_category[c.id])
            for c in self._cfg.categories.categories
            if by_category.get(c.id)
        ]
        entries = [
            self._entry(call, next(iter(call.open(now)), None))
            for call in calls
            if call.post.sent_at is not None
            and since <= call.post.sent_at < until
            and call.available(now)
            and not call.disputed
        ]
        limit = self._cfg.pipeline.publish.message_limit
        return render_weekly(entries, counts, corrections, now, limit)

    async def owner_week(self, repos: Repositories, until: datetime) -> str:
        since = until - WEEK
        counts = await repos.articles.week_counts(since, until)
        health = await repos.sources.all_health()
        failing = [
            s.name
            for s in self._cfg.active_sources
            if (row := health.get(s.id)) is not None and row.consecutive_failures
        ]
        rows = [
            ("خبر تازه", sum(counts.values())),
            ("منتشرشده", counts.get("published", 0)),
            ("منتظر تصمیم شما (کل)", (await repos.articles.status_counts()).get("held", 0)),
            ("تکراری", counts.get("duplicate", 0)),
            ("ردشده", counts.get("rejected", 0)),
            ("منقضی", counts.get("expired", 0)),
            ("یادآوری ددلاین", await repos.notices.count(NoticeKind.REMINDER, since, until)),
            ("درخواست AI", await repos.ai_runs.count_since(since)),
        ]
        return render_owner_report(rows, failing)
