"""One full pass (``run-once``): lock → seed (sports, sources, glossary) → inbox (admin taps and
commands) → sports data (Phase 4: fixtures, results, standings) → ingest (incl. sport
detection) → queue → AI (Persian summary, guard, stories, scores, route) → trending → review
cards → publish.

Every stage is isolated: a failure is recorded and the next stage still runs. Every stage is
resumable: its input is a status (or a pending job) in the database, so an interrupted run is
simply continued by the next one.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine

from wanger_sports.adapters.http.robots import RobotsChecker
from wanger_sports.ai.provider import AIProvider
from wanger_sports.config.models import AppConfig
from wanger_sports.db.engine import session_factory
from wanger_sports.db.repositories import Repositories
from wanger_sports.domain.admin_settings import (
    OVERRIDES_KEY,
    PAUSED_KEY,
    SOURCES_OFF_KEY,
    SPORTS_OFF_KEY,
    AdminState,
)
from wanger_sports.domain.admin_settings import apply as apply_admin
from wanger_sports.domain.chatref import ChatRef
from wanger_sports.domain.enums import RunStatus
from wanger_sports.domain.server import alive
from wanger_sports.ports import BotApi, Clock, FeedFetcher, RateLimiter, RunLock
from wanger_sports.services.ai_stage import AIStage
from wanger_sports.services.commands import CommandService
from wanger_sports.services.context import RunContext
from wanger_sports.services.dedup import DedupService
from wanger_sports.services.digest import DigestService
from wanger_sports.services.editions import EditionsService
from wanger_sports.services.inbox import InboxService
from wanger_sports.services.ingest import HealthSnapshot, IngestService
from wanger_sports.services.insights import InsightsService
from wanger_sports.services.mother import MotherNotifier, MotherSender
from wanger_sports.services.posts import PostBuilder
from wanger_sports.services.publish import PublishService, PublishSetupError, Target
from wanger_sports.services.queue import QueueService
from wanger_sports.services.review import ReviewService
from wanger_sports.services.server import STANDBY_TRIGGERS, read_heartbeat
from wanger_sports.services.sports_data import MatchSource, SportsDataStage

log = logging.getLogger("wanger_sports.pipeline")
LOCK_NAME = "pipeline"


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
    publish: dict[str, Any] = field(default_factory=dict)
    ai: dict[str, Any] = field(default_factory=dict)
    review: dict[str, Any] = field(default_factory=dict)
    data: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status.value,
            "dry_run": self.dry_run,
            "counters": self.counters,
            "sources": self.sources,
            "publish": self.publish,
            "ai": self.ai,
            "review": self.review,
            "data": self.data,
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
    ai: AIProvider | None = None  # Phase 2: None = no key (Phase 1 path, never the main channel)
    owner_id: int | None = None
    admin_ids: frozenset[int] = frozenset()
    sleep: Callable[[float], Any] | None = None  # spacing of AI calls (tests: no wait)
    sports_data: MatchSource | None = None  # Phase 4: None = no key (no data, no guessing)
    mother: MotherSender | None = None  # Phase 6: None = the mother-bot webhook is off
    edition_chats: dict[str, ChatRef] = field(default_factory=dict)  # Phase 7: channel → chat


async def seed(repos: Repositories, config: AppConfig, clock: Clock) -> dict[str, int]:
    """Mirror config/sports.yaml and config/sources.yaml into the database (idempotent)."""
    now = clock.now()
    sports = await repos.sports.sync(config.sports, now)
    sources = await repos.sources.sync(config.sources.sources, now)
    names = await repos.glossary.sync_config(config.glossary.names, now)
    return {"sports": sports, "sources": sources, "glossary": names}


async def admin_state(repos: Repositories) -> AdminState:
    keys = (OVERRIDES_KEY, PAUSED_KEY, SOURCES_OFF_KEY, SPORTS_OFF_KEY)
    return AdminState.of({k: await repos.settings.get(k) for k in keys})


class Pipeline:
    def __init__(self, deps: Deps) -> None:
        self.deps = deps
        self._sessions = session_factory(deps.engine)
        self.state = AdminState()
        self._configure(deps.config)

    def _configure(self, config: AppConfig) -> None:
        """Build the stages for this config (the files, or the files + the admin's settings)."""
        deps = self.deps
        self.config = config
        self.dedup = DedupService(config.pipeline.dedup)
        self.ingest = IngestService(config, deps.fetcher, deps.robots, self.dedup)
        self.ai = (
            AIStage(config, deps.ai, deps.sleep)
            if deps.sleep is not None
            else AIStage(config, deps.ai)
        )
        self.queue = QueueService(
            config, ai_active=self.ai.active, sports_off=frozenset(self.state.sports_off)
        )
        self.publisher = PublishService(config, deps.bot, deps.limiter)
        self.insights = InsightsService(config)
        self.sports_data = SportsDataStage(config, deps.sports_data, self.publisher)
        self.review = ReviewService(config, PostBuilder(config))
        self.digests = DigestService(config, self.publisher)
        self.editions = EditionsService(config, self.publisher, deps.ai, deps.edition_chats)
        self.mother = MotherNotifier(deps.mother) if deps.mother is not None else None
        self.commands = CommandService(
            config,
            self.review,
            base=deps.config,
            channel_info=f"{deps.target.mode.value} · {deps.target.key}",
        )
        self.inbox = InboxService(self.commands, self.review)

    async def _server_alive(self) -> bool:
        """Phase 7: is the always-on server running this bot? (Then a scheduled run stands by.)"""
        try:
            async with self._sessions() as session:
                beat = await read_heartbeat(Repositories(session))
        except Exception:  # no settings table yet, a database hiccup: run as usual
            return False
        worker = self.deps.config.pipeline.worker
        return alive(beat, self.deps.clock.now(), worker.fallback_after_minutes)

    async def _load_admin_state(self) -> None:
        """Phase 6: the admin's /settings, /pause, /sources, /sports apply from this run on."""
        try:
            async with self._sessions() as session:
                state = await admin_state(Repositories(session))
        except Exception:  # the settings table must never stop a run: the files still apply
            log.exception("admin_state_failed")
            return
        if state != self.state:
            self.state = state
            self._configure(apply_admin(self.deps.config, state))

    async def run_once(self, opts: RunOptions | None = None) -> RunSummary:
        opts = opts or RunOptions()
        deps = self.deps
        run_id = f"{deps.clock.now():%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}"
        dry_run = deps.target.mode.value == "dry_run"
        ctx = RunContext(
            run_id=run_id,
            config=deps.config,
            clock=deps.clock,
            dry_run=dry_run,
            out=deps.out,
            only_sources=opts.only_sources,
            owner_id=deps.owner_id,
            admin_ids=deps.admin_ids,
            bot=deps.bot,
        )
        ttl = timedelta(minutes=deps.config.pipeline.locks.run_ttl_minutes)
        if opts.trigger in STANDBY_TRIGGERS and await self._server_alive():
            log.info("run_standby", extra={"run_id": run_id})
            return RunSummary(run_id, RunStatus.STANDBY, dry_run)
        if not await deps.lock.acquire(LOCK_NAME, run_id, ttl):
            log.info("run_skipped_locked", extra={"run_id": run_id})
            return RunSummary(run_id, RunStatus.SKIPPED_LOCKED, dry_run)
        await self._load_admin_state()
        ctx.config = self.config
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

    async def _stages(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            repos = Repositories(session)
            counts = await seed(repos, ctx.config, ctx.clock)
            await repos.commit()
            ctx.count("sources_in_config", counts["sources"])
        await self._stage(ctx, "inbox", self._inbox_stage, summary)
        await self._stage(ctx, "sports_data", self._data_stage, summary)
        await self._stage(ctx, "ingest", self._ingest_stage, summary)
        await self._stage(ctx, "queue", self._queue_stage, summary)
        await self._stage(ctx, "ai", self._ai_stage, summary)
        await self._stage(ctx, "trending", self._trending_stage, summary)
        await self._stage(ctx, "review", self._review_stage, summary)
        await self._stage(ctx, "publish", self._publish_stage, summary)
        await self._stage(ctx, "editions", self._editions_stage, summary)
        await self._stage(ctx, "digest", self._digest_stage, summary)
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

    async def _ingest_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            repos = Repositories(session)
            health = await repos.sources.all_health()
            due, skipped = self.ingest.due_sources(ctx, health)
            snapshots = {sid: HealthSnapshot.of(row) for sid, row in health.items()}
            await self.dedup.prepare(repos, ctx.now())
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

    async def _inbox_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            repos = Repositories(session)
            stored = await self.inbox.poll(repos, ctx)
            counts = await self.inbox.process(repos, ctx)
        summary.review["updates"] = {"stored": stored, **counts}

    async def _ai_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            repos = Repositories(session)
            report = await self.ai.run(repos, ctx)
            if report.skipped == "no_api_key":
                await ctx.event(
                    repos,
                    "warning",
                    "ai_skipped_no_key",
                    hint="set WANGER_SPORTS_GEMINI_API_KEY for Persian posts (Phase 2)",
                )
                await repos.commit()
        summary.ai = report.as_dict()
        ctx.count("ai_calls", report.calls)
        if report.stopped and report.stopped.startswith("error"):
            ctx.error(f"ai: {report.stopped}")

    async def _data_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            report = await self.sports_data.run(Repositories(session), ctx, self.deps.target)
        summary.data = report.as_dict()
        ctx.count("data_requests", report.requests)

    async def _trending_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            report = await self.insights.run_trending(Repositories(session), ctx)
        summary.review["trending"] = report.as_dict()

    async def _review_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            sent = await self.review.send_cards(Repositories(session), ctx)
        summary.review["cards"] = sent

    async def _queue_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            counts = await self.queue.run(Repositories(session), ctx)
        for sport, n in counts.items():
            ctx.count(f"queued:{sport}", n)

    async def _editions_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        if not self.editions.active:
            return
        async with self._sessions() as session:
            report = await self.editions.run(
                Repositories(session), ctx, self.deps.target, paused=self.state.paused
            )
        summary.publish["editions"] = report.as_dict()
        ctx.count("ai_calls", report.calls)

    async def _digest_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            done = await self.digests.run(Repositories(session), ctx, self.deps.target)
        if done:
            summary.publish["digests"] = done

    async def _mother_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        if self.mother is None or ctx.dry_run:
            return
        async with self._sessions() as session:
            sent = await self.mother.run(Repositories(session), ctx, summary.as_dict())
        if sent:
            summary.publish["mother"] = sent

    async def _publish_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        if self.state.paused:
            summary.publish = {"skipped": "paused (/resume)"}
            return
        target = self.deps.target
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
