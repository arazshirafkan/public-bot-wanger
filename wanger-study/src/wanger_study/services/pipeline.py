"""One full pass (``run-once``): lock → seed → inbox (the owner's taps and commands) → ingest
(classify, screen, dedup) → queue → AI (Persian text, guard) → review cards → publish → notices
(deadline reminders, the calendar, the weekly report) → personal (users' saved opportunities) →
mother bot (what the channel shows).

Every stage is isolated: a failure is recorded and the next stage still runs. Every stage is
resumable: its input is a status (or a pending job) in the database, so an interrupted run is
simply continued by the next one.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine

from wanger_study.config.models import AppConfig
from wanger_study.core.ai.provider import AIProvider
from wanger_study.core.db_engine import session_factory
from wanger_study.core.heartbeat import alive
from wanger_study.core.http.robots import RobotsChecker
from wanger_study.core.mother import MotherBot
from wanger_study.db.repositories import Repositories
from wanger_study.domain.admin_state import PAUSED_KEY
from wanger_study.domain.enums import RunStatus
from wanger_study.domain.guard import StudyGuard
from wanger_study.ports import BotApi, Clock, FeedFetcher, RateLimiter, RunLock
from wanger_study.services.ai_stage import AIStage
from wanger_study.services.broadcast import BroadcastService
from wanger_study.services.calls import CallService
from wanger_study.services.commands import CommandService
from wanger_study.services.context import RunContext
from wanger_study.services.dedup import DedupService
from wanger_study.services.inbox import InboxService
from wanger_study.services.ingest import HealthSnapshot, IngestService
from wanger_study.services.membership import MembershipService
from wanger_study.services.mother import MotherFeed
from wanger_study.services.notices import NoticeSender, NoticeService
from wanger_study.services.opportunities import OpportunityService
from wanger_study.services.personal import PersonalService
from wanger_study.services.posts import PostBuilder
from wanger_study.services.publish import PublishService, PublishSetupError, Target
from wanger_study.services.queue import QueueService
from wanger_study.services.review import ReviewService
from wanger_study.services.server import STANDBY_TRIGGERS, read_heartbeat
from wanger_study.services.users import UserService

log = logging.getLogger("wanger_study.pipeline")
LOCK_NAME = "pipeline"
#: whoever holds it reads Telegram (getUpdates allows one reader)
INBOX_LOCK = "inbox"
INBOX_LEASE_MINUTES = 3


@dataclass(frozen=True, slots=True)
class RunOptions:
    trigger: str = "manual"
    only_sources: frozenset[str] | None = None


@dataclass(slots=True)
class RunSummary:
    run_id: str
    status: RunStatus
    dry_run: bool
    counters: dict[str, int] = field(default_factory=dict)
    sources: dict[str, Any] = field(default_factory=dict)
    ai: dict[str, Any] = field(default_factory=dict)
    review: dict[str, Any] = field(default_factory=dict)
    publish: dict[str, Any] = field(default_factory=dict)
    notices: dict[str, Any] = field(default_factory=dict)
    users: dict[str, Any] = field(default_factory=dict)
    mother: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status.value,
            "dry_run": self.dry_run,
            "counters": self.counters,
            "sources": self.sources,
            "ai": self.ai,
            "review": self.review,
            "publish": self.publish,
            "notices": self.notices,
            "users": self.users,
            "mother": self.mother,
            "errors": self.errors,
        }


@dataclass(slots=True)
class Deps:
    config: AppConfig
    engine: AsyncEngine
    clock: Clock
    fetcher: FeedFetcher
    robots: RobotsChecker | None
    bot: BotApi | None
    target: Target
    lock: RunLock
    limiter: RateLimiter
    out: Callable[[str], None] = print
    ai: AIProvider | None = None  # None: no key, posts keep the source's own words
    mother: MotherBot | None = None  # None: no mother bot is set
    owner_id: int | None = None
    admin_ids: frozenset[int] = frozenset()
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep  # spacing of the AI calls


async def seed(repos: Repositories, config: AppConfig, clock: Clock) -> dict[str, int]:
    """Mirror the taxonomy files and config/sources.yaml into the database (idempotent)."""
    now = clock.now()
    terms = await repos.taxonomy.sync(config, now)
    sources = await repos.sources.sync(config.sources.sources, now)
    return {"terms": terms, "sources": sources}


class Pipeline:
    def __init__(self, deps: Deps) -> None:
        self.deps = deps
        self._sessions = session_factory(deps.engine)
        self.dedup = DedupService(deps.config.pipeline.dedup)
        self.opportunities = OpportunityService(deps.config)
        self.ingest = IngestService(
            deps.config, deps.fetcher, deps.robots, self.dedup, self.opportunities
        )
        self.mother = MotherFeed(deps.config, deps.mother)
        guard = StudyGuard(deps.config)
        self.ai = AIStage(deps.config, deps.ai, guard, deps.sleep)
        active = self.ai.active
        self.queue = QueueService(deps.config, ai_active=active)
        posts = PostBuilder(deps.config, self.opportunities)
        self.review = ReviewService(deps.config, posts, self.opportunities, guard, ai_active=active)
        self.calls = CallService(deps.config, posts)
        sender = NoticeSender(deps.config, deps.bot, deps.limiter)
        self.notices = NoticeService(deps.config, sender, self.calls, posts)
        members = MembershipService(deps.config)
        self.broadcasts = BroadcastService(deps.config, deps.sleep)
        users = UserService(deps.config, self.calls, posts, members, deps.target)
        self.personal = PersonalService(deps.config, sender, self.calls, posts, users)
        commands = CommandService(
            deps.config,
            self.review,
            deps.target,
            self.notices,
            members,
            self.broadcasts,
            ai_active=active,
        )
        self.inbox = InboxService(commands, self.review, users)
        self.publisher = PublishService(
            deps.config, deps.bot, deps.limiter, posts, self.opportunities
        )

    def _context(self, run_id: str, only_sources: frozenset[str] | None = None) -> RunContext:
        deps = self.deps
        return RunContext(
            run_id=run_id,
            config=deps.config,
            clock=deps.clock,
            dry_run=deps.target.mode.value == "dry_run",
            out=deps.out,
            only_sources=only_sources,
            bot=deps.bot,
            owner_id=deps.owner_id,
            admin_ids=deps.admin_ids,
        )

    async def run_once(self, opts: RunOptions | None = None) -> RunSummary:
        opts = opts or RunOptions()
        deps = self.deps
        run_id = f"{deps.clock.now():%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}"
        dry_run = deps.target.mode.value == "dry_run"
        ctx = self._context(run_id, opts.only_sources)
        if opts.trigger in STANDBY_TRIGGERS and await self._server_alive():
            log.info("run_standby", extra={"run_id": run_id})
            return RunSummary(run_id, RunStatus.STANDBY, dry_run)
        ttl = timedelta(minutes=deps.config.pipeline.locks.run_ttl_minutes)
        if not await deps.lock.acquire(LOCK_NAME, run_id, ttl):
            log.info("run_skipped_locked", extra={"run_id": run_id})
            return RunSummary(run_id, RunStatus.SKIPPED_LOCKED, dry_run)
        summary = RunSummary(run_id, RunStatus.OK, dry_run)
        try:
            await self._stages(ctx, summary)
        finally:
            await deps.lock.release(LOCK_NAME, run_id)
        summary.counters = dict(ctx.counters)
        summary.errors = ctx.errors
        if summary.status is RunStatus.OK and ctx.errors:
            summary.status = RunStatus.PARTIAL
        async with self._sessions() as session:
            repos = Repositories(session)
            await repos.logs.add(
                "info",
                "run_finished",
                deps.clock.now(),
                run_id,
                {**summary.as_dict(), "trigger": opts.trigger},
            )
            await repos.commit()
        log.info("run_finished", extra=summary.as_dict())
        return summary

    async def _server_alive(self) -> bool:
        """The always-on server does the work: a scheduled Actions run has nothing to do."""
        async with self._sessions() as session:
            beat = await read_heartbeat(Repositories(session))
        fallback = self.deps.config.pipeline.worker.fallback_after_minutes
        return alive(beat, self.deps.clock.now(), fallback)

    async def _stages(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            repos = Repositories(session)
            counts = await seed(repos, ctx.config, ctx.clock)
            await repos.commit()
            ctx.count("sources_in_config", counts["sources"])
        await self._stage(ctx, "inbox", self._inbox_stage, summary)
        await self._stage(ctx, "broadcast", self._broadcast_stage, summary)
        await self._stage(ctx, "ingest", self._ingest_stage, summary)
        await self._stage(ctx, "queue", self._queue_stage, summary)
        await self._stage(ctx, "ai", self._ai_stage, summary)
        await self._stage(ctx, "review", self._review_stage, summary)
        await self._stage(ctx, "publish", self._publish_stage, summary)
        await self._stage(ctx, "notices", self._notice_stage, summary)
        await self._stage(ctx, "personal", self._personal_stage, summary)
        await self._stage(ctx, "mother", self._mother_stage, summary)

    async def _stage(
        self, ctx: RunContext, name: str, fn: Callable[..., Any], summary: RunSummary
    ) -> None:
        try:
            await fn(ctx, summary)
        except Exception as exc:  # stage isolation: record and continue with the next stage
            log.exception("stage_failed", extra={"run_id": ctx.run_id, "stage": name})
            ctx.error(f"{name}: {type(exc).__name__}: {str(exc)[:200]}")
            summary.status = RunStatus.PARTIAL
            async with self._sessions() as session:
                repos = Repositories(session)
                await ctx.event(repos, "error", "stage_failed", stage=name, error=str(exc)[:300])
                await repos.commit()

    async def _inbox_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        lease = timedelta(minutes=INBOX_LEASE_MINUTES)
        alone = await self.deps.lock.acquire(INBOX_LOCK, ctx.run_id, lease)
        try:
            async with self._sessions() as session:
                repos = Repositories(session)
                # while the server's loop reads Telegram and answers users, a run must not
                stored = await self.inbox.poll(repos, ctx) if alone else 0
                counts = await self.inbox.process(repos, ctx, "all" if alone else "admins")
        finally:
            await self.deps.lock.release(INBOX_LOCK, ctx.run_id)
        summary.review["updates"] = {"stored": stored, **counts}

    async def _broadcast_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            summary.users["broadcast"] = await self.broadcasts.run(Repositories(session), ctx)

    async def _personal_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            repos = Repositories(session)
            if await repos.settings.get(PAUSED_KEY) is True:
                return
            report = await self.personal.run(repos, ctx, self.deps.target)
        summary.users["reminders"] = report.as_dict()

    async def _mother_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            summary.mother = await self.mother.run(Repositories(session), ctx, self.deps.target.key)

    async def listen(self, seconds: float, busy: asyncio.Lock) -> None:
        """The server's loop between the runs: answer users at once, and the admins whenever no
        run is working (``busy``: a run of this process; the run lock: one elsewhere)."""
        deps = self.deps
        ctx = self._context(f"listen-{uuid.uuid4().hex[:12]}")
        lease = timedelta(minutes=INBOX_LEASE_MINUTES)
        if (
            ctx.bot is None
            or ctx.dry_run
            or not await deps.lock.acquire(INBOX_LOCK, ctx.run_id, lease)
        ):
            await asyncio.sleep(min(seconds, 60))
            return
        started = renewed = time.monotonic()
        wait = deps.config.pipeline.worker.listen_timeout_seconds
        look, left = True, 0  # updates may be waiting from before
        try:
            while time.monotonic() - started < seconds:
                asked = time.monotonic()
                if asked - renewed > INBOX_LEASE_MINUTES * 20:  # a third of the lease
                    if not await deps.lock.acquire(INBOX_LOCK, ctx.run_id, lease):
                        return
                    renewed = asked
                async with self._sessions() as session:
                    repos = Repositories(session)
                    stored = await self.inbox.poll(repos, ctx, wait)
                    if stored or look:
                        left = (await self.inbox.process(repos, ctx, "users")).get("left", 0)
                        look = False
                if left and not busy.locked():
                    async with busy:
                        left = 0 if await self._admin_turn(ctx) else left
                if time.monotonic() - asked < 1:
                    await asyncio.sleep(0.2)
        finally:
            await deps.lock.release(INBOX_LOCK, ctx.run_id)

    async def _admin_turn(self, ctx: RunContext) -> bool:
        lease = timedelta(minutes=self.deps.config.pipeline.locks.run_ttl_minutes)
        if not await self.deps.lock.acquire(LOCK_NAME, ctx.run_id, lease):
            return False
        try:
            async with self._sessions() as session:
                repos = Repositories(session)
                await self.inbox.process(repos, ctx, "admins")
                await self.broadcasts.run(repos, ctx)
        finally:
            await self.deps.lock.release(LOCK_NAME, ctx.run_id)
        return True

    async def _ai_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            report = await self.ai.run(Repositories(session), ctx)
        summary.ai = report.as_dict()
        if report.stopped and report.stopped.startswith("error"):
            ctx.error(f"ai: {report.stopped}")

    async def _review_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            summary.review["cards"] = await self.review.send_cards(Repositories(session), ctx)

    async def _ingest_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            repos = Repositories(session)
            health = await repos.sources.all_health()
            due, skipped = self.ingest.due_sources(ctx, health)
            snapshots = {sid: HealthSnapshot.of(row) for sid, row in health.items()}
            await self.dedup.prepare(repos, ctx.now())
            await self.opportunities.prepare(repos, ctx.now())
            await repos.commit()
        for source_id, reason in skipped.items():
            summary.sources[source_id] = {"skipped": reason}
        fetches = await self.ingest.fetch_all(ctx, due, snapshots)  # network only, no DB
        for fetch in fetches:
            async with self._sessions() as session:
                repos = Repositories(session)
                try:
                    report = await self.ingest.store(repos, ctx, fetch)
                    await repos.commit()
                except Exception as exc:  # one source's data problem never stops the others
                    await repos.rollback()
                    log.exception("source_store_failed", extra={"source": fetch.source.id})
                    ctx.error(f"{fetch.source.id}: store failed: {type(exc).__name__}")
                    summary.sources[fetch.source.id] = {"ok": False, "error": "store failed"}
                    continue
            summary.sources[fetch.source.id] = {
                "ok": report.ok,
                "entries": report.entries,
                "new": report.new,
                **({"error": report.error[:200]} if report.error else {}),
                **report.counts,
            }
            ctx.count("sources_ok" if report.ok else "sources_failed")
            ctx.count("articles_new", report.new)
            if not report.ok:
                ctx.error(f"source {fetch.source.id}: {(report.error or '')[:150]}")

    async def _queue_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            counts = await self.queue.run(Repositories(session), ctx)
        for category, n in counts.items():
            ctx.count(f"queued:{category}", n)

    async def _notice_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        if "mode" not in summary.publish:  # paused, or the channel cannot be written to
            return
        async with self._sessions() as session:
            report = await self.notices.run(Repositories(session), ctx, self.deps.target)
        summary.notices = report.as_dict()

    async def _publish_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        target = self.deps.target
        async with self._sessions() as session:
            if await Repositories(session).settings.get(PAUSED_KEY) is True:
                summary.publish = {"skipped": "paused by the owner (/resume)"}
                return
        try:
            await self.publisher.check_channel(target)
        except PublishSetupError as exc:
            summary.publish = {"skipped": str(exc)}
            ctx.error(f"publish: {exc}")
            async with self._sessions() as session:
                repos = Repositories(session)
                await ctx.event(repos, "error", "publish_setup_failed", error=str(exc))
                await repos.commit()
            return
        async with self._sessions() as session:
            report = await self.publisher.run(Repositories(session), ctx, target)
        summary.publish = {"mode": target.mode.value, "channel": target.key, **report.as_dict()}
        for error in report.errors:
            ctx.error(f"publish: {error}")
