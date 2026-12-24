"""Private messages about saved opportunities: reminders, and a deadline that changed."""

from __future__ import annotations

import hashlib
from zoneinfo import ZoneInfo

from wanger_study.config.models import AppConfig
from wanger_study.db.repositories import Repositories
from wanger_study.db.tables import SavedCall, User
from wanger_study.domain.deadlines import DeadlineSet
from wanger_study.domain.enums import NoticeKind
from wanger_study.domain.schedule import reminder_stage
from wanger_study.formatting.users import Keyboard, button, notice
from wanger_study.services.calls import Call, CallService
from wanger_study.services.context import RunContext
from wanger_study.services.notices import Notice, NoticeReport, NoticeSender
from wanger_study.services.posts import PostBuilder
from wanger_study.services.publish import Target
from wanger_study.services.users import UserService


class PersonalService:
    def __init__(
        self,
        config: AppConfig,
        sender: NoticeSender,
        calls: CallService,
        posts: PostBuilder,
        users: UserService,
    ) -> None:
        self._cfg = config
        self._sender = sender
        self._calls = calls
        self._posts = posts
        self._users = users

    async def run(self, repos: Repositories, ctx: RunContext, target: Target) -> NoticeReport:
        report = NoticeReport()
        cfg, hours = self._cfg.pipeline.users, self._cfg.pipeline.reminders
        now = ctx.now()
        if ctx.dry_run or ctx.bot is None or not cfg.enabled:
            return report
        await repos.users.delete_blocked(now, cfg.delete_blocked_after_days)
        await repos.commit()
        hour = now.astimezone(ZoneInfo(self._cfg.pipeline.timezone)).hour
        if not hours.from_hour <= hour < hours.to_hour:
            return report
        calls = {c.key: c for c in await self._calls.published(repos, target.key)}
        blocked: set[int] = set()
        for user, saved in await repos.users.all_saved():
            call = calls.get(saved.call_key)
            if call is None or call.disputed or user.id in blocked:
                continue
            outcomes = [
                await self._changed(repos, ctx, user, saved, call, report),
                *await self._reminders(repos, ctx, user, call, report),
            ]
            if "blocked" in outcomes:
                blocked.add(user.id)
                await repos.users.block(user.id, now)
                await repos.commit()
            if report.stopped or sum(report.sent.values()) >= cfg.max_notices_per_run:
                break
        await repos.users.drop_saved([c.key for c in calls.values() if not c.available(now)])
        await repos.commit()
        return report

    async def _changed(
        self,
        repos: Repositories,
        ctx: RunContext,
        user: User,
        saved: SavedCall,
        call: Call,
        report: NoticeReport,
    ) -> str:
        current = call.deadlines.signature
        if saved.deadline_key == current:
            return "same"
        digest = hashlib.sha256(current.encode()).hexdigest()[:12]
        key = f"changed:{call.key}:{saved.changes}:{digest}"
        kind = NoticeKind.PERSONAL_CHANGE
        outcome = await self._send(
            repos, ctx, user, call, call.deadlines, kind, key, "changed", report
        )
        if outcome in ("sent", "uncertain", "exists"):
            saved.deadline_key = current
            saved.changes += 1
            await repos.commit()
        return outcome

    async def _reminders(
        self, repos: Repositories, ctx: RunContext, user: User, call: Call, report: NoticeReport
    ) -> list[str]:
        out = []
        now = ctx.now()
        grace = self._cfg.pipeline.reminders.grace_days
        for deadline in call.open(now):
            left = deadline.days_left(now)
            stage = None if left is None else reminder_stage(left, user.remind_days, grace)
            if stage is None:
                continue
            key = f"personal:{call.key}:{deadline.date}:{stage}"
            only = DeadlineSet([deadline])
            kind = NoticeKind.PERSONAL
            out.append(
                await self._send(repos, ctx, user, call, only, kind, key, "reminder", report)
            )
        return out

    async def _send(
        self,
        repos: Repositories,
        ctx: RunContext,
        user: User,
        call: Call,
        deadlines: DeadlineSet,
        kind: NoticeKind,
        key: str,
        head: str,
        report: NoticeReport,
    ) -> str:
        if report.stopped or await repos.notices.done(f"{key}:chat:{user.id}"):
            return "exists"
        loc = self._users.locale(user.language)
        now = ctx.now()
        left = loc.left(deadlines.items[0], now) if deadlines.items else ""
        text = notice(
            loc,
            loc(head, left=left) if head == "reminder" else loc(head),
            self._users.title(loc, call),
            deadlines,
            await self._posts.status_key(repos, call.article),
            self._posts.source_name(call.article),
            self._posts.link(call.article),
            now,
        )
        message = Notice(kind, key, user.id, text, call.article.id, keyboard=self._keys(user, call))
        return await self._sender.send(repos, ctx, message, report)

    def _keys(self, user: User, call: Call) -> Keyboard:
        loc = self._users.locale(user.language)
        rows: Keyboard = [[button(loc("btn_unsave"), "rm", call.article.id)]]
        if call.channel_url:
            rows.insert(0, [{"text": loc("btn_channel"), "url": call.channel_url}])
        return rows
