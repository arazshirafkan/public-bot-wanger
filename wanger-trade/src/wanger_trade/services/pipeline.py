"""One full pass (``run-once``): lock → seed → inbox (the owner's taps and commands) → ingest
(classify, screen, dedup) → queue → AI (Persian summary, guards, route) → review cards → calendar
(official schedules, the daily post) → publish → editions (extra channels and languages) → digest
→ trends → clean-up → mother bot.

Every stage is isolated: a failure is recorded and the next stage still runs. Every stage is
resumable: its input is a status (or a pending job) in the database, so an interrupted run is
simply continued by the next one.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine

from wanger_trade import __version__
from wanger_trade.adapters.http.robots import RobotsChecker
from wanger_trade.ai.provider import AIProvider
from wanger_trade.config.models import AppConfig
from wanger_trade.db.engine import session_factory
from wanger_trade.db.repositories import Repositories
from wanger_trade.domain.admin_state import apply
from wanger_trade.domain.chatref import ChatRef
from wanger_trade.domain.enums import RunStatus
from wanger_trade.domain.server import alive
from wanger_trade.ports import (
    BotApi,
    Clock,
    FeedFetcher,
    MarketDataProvider,
    MotherSender,
    RateLimiter,
    ReferenceRateProvider,
    RunLock,
)
from wanger_trade.services import maintenance, mother
from wanger_trade.services.admin_commands import admin_state
from wanger_trade.services.ai_stage import AIStage
from wanger_trade.services.calendar import CalendarService
from wanger_trade.services.commands import CommandService
from wanger_trade.services.context import RunContext
from wanger_trade.services.dedup import DedupService
from wanger_trade.services.digest import DigestService
from wanger_trade.services.editions import EditionService
from wanger_trade.services.inbox import InboxService
from wanger_trade.services.ingest import HealthSnapshot, IngestService
from wanger_trade.services.insights import InsightsService
from wanger_trade.services.market_data import MarketDataService
from wanger_trade.services.posts import PostBuilder
from wanger_trade.services.publish import PublishService, PublishSetupError, Target
from wanger_trade.services.queue import QueueService
from wanger_trade.services.review import ReviewService
from wanger_trade.services.server import STANDBY_TRIGGERS, read_heartbeat

log = logging.getLogger("wanger_trade.pipeline")
LOCK_NAME = "pipeline"
#: which version of the config files the database mirrors
SEEDED_KEY = "config.seeded"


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
    calendar: dict[str, Any] = field(default_factory=dict)
    editions: dict[str, Any] = field(default_factory=dict)
    digests: dict[str, str] = field(default_factory=dict)
    trending: list[str] = field(default_factory=list)
    cleaned: dict[str, int] = field(default_factory=dict)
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
            "calendar": self.calendar,
            "editions": self.editions,
            "digests": self.digests,
            "trending": self.trending,
            "cleaned": self.cleaned,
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
    ai: AIProvider | None = None  # None = no key: original headlines, never the main channel
    owner_id: int | None = None
    admin_ids: frozenset[int] = frozenset()
    sleep: Callable[[float], Any] | None = None  # spacing of AI calls (tests: no wait)
    #: channel id of config/channels.yaml → its chat (only the switched-on ones)
    edition_chats: Mapping[str, ChatRef] = field(default_factory=dict)
    prices: MarketDataProvider | None = None
    reference: ReferenceRateProvider | None = None
    mother: MotherSender | None = None


def seed_digest(config: AppConfig) -> str:
    parts = (config.markets, config.sources, config.glossary)
    text = __version__ + "".join(part.model_dump_json() for part in parts)
    return hashlib.sha256(text.encode()).hexdigest()


async def seed(repos: Repositories, config: AppConfig, clock: Clock) -> dict[str, int]:
    """Mirror the markets, sources and glossary of config/ into the database (idempotent)."""
    now = clock.now()
    markets = await repos.markets.sync(config.markets, now)
    sources = await repos.sources.sync(config.sources.sources, now)
    names = await repos.glossary.sync_config(config.glossary.names, now)
    return {"markets": markets, "sources": sources, "glossary": names}


class Pipeline:
    def __init__(self, deps: Deps) -> None:
        self.deps = deps
        self._sessions = session_factory(deps.engine)
        self.dedup = DedupService(deps.config.pipeline.dedup)
        self.market_data = MarketDataService(deps.config, deps.prices, deps.reference)
        self.calendar = CalendarService(deps.config, deps.fetcher, deps.robots)
        self._wire(deps.config)
        # the inbox sees the config files: it shows and changes what the owner laid over them
        self.commands = CommandService(
            deps.config,
            self.review,
            deps.target,
            self.calendar,
            self.market_data,
            deps.edition_chats,
        )
        self.inbox = InboxService(self.commands, self.review)

    def _wire(self, config: AppConfig) -> None:
        """The services whose settings the owner can change in the bot."""
        deps = self.deps
        self.ingest = IngestService(config, deps.fetcher, deps.robots, self.dedup)
        self.ai = (
            AIStage(config, deps.ai, deps.sleep)
            if deps.sleep is not None
            else AIStage(config, deps.ai)
        )
        self.queue = QueueService(config, ai_active=self.ai.active)
        self.publisher = PublishService(config, deps.bot, deps.limiter)
        self.review = ReviewService(config, PostBuilder(config))
        self.editions = EditionService(config, self.publisher, self.ai, deps.edition_chats)
        self.digests = DigestService(config, self.publisher)
        self.insights = InsightsService(config)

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
        if deps.mother is not None and not dry_run:
            await self._stage(ctx, "mother", self._mother_stage, summary)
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
            # the server runs every minute; writing the same rows again would only fill a free
            # database and its traffic
            digest = seed_digest(ctx.config)
            if await repos.settings.get(SEEDED_KEY) != digest:
                await seed(repos, ctx.config, ctx.clock)
                await repos.settings.set(SEEDED_KEY, digest, ctx.now())
                await repos.commit()
        ctx.count("sources_in_config", len(ctx.config.sources.sources))
        self.market_data.start()
        await self._stage(ctx, "inbox", self._inbox_stage, summary)
        async with self._sessions() as session:
            ctx.admin = await admin_state(Repositories(session))
        if ctx.admin.overrides or ctx.admin.sources_off:
            ctx.config = apply(self.deps.config, ctx.admin)
            self._wire(ctx.config)
        await self._stage(ctx, "ingest", self._ingest_stage, summary)
        await self._stage(ctx, "queue", self._queue_stage, summary)
        await self._stage(ctx, "ai", self._ai_stage, summary)
        await self._stage(ctx, "review", self._review_stage, summary)
        await self._stage(ctx, "schedules", self._schedules_stage, summary)
        await self._stage(ctx, "channel", self._channel_stage, summary)
        if not summary.publish.get("skipped"):  # paused, or the channel cannot be written to
            await self._stage(ctx, "calendar", self._calendar_stage, summary)
            await self._stage(ctx, "publish", self._publish_stage, summary)
            await self._stage(ctx, "editions", self._editions_stage, summary)
            await self._stage(ctx, "digest", self._digest_stage, summary)
        await self._stage(ctx, "trending", self._trending_stage, summary)
        await self._stage(ctx, "maintenance", self._maintenance_stage, summary)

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
            await repos.commit()
        self.dedup.prepare(ctx.now())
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
            report = await self.ai.run(Repositories(session), ctx)
        summary.ai = report.as_dict()
        ctx.count("ai_calls", report.calls)
        if report.stopped and report.stopped.startswith("error"):
            ctx.error(f"ai: {report.stopped}")

    async def _review_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            summary.review["cards"] = await self.review.send_cards(Repositories(session), ctx)

    async def _queue_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            counts = await self.queue.run(Repositories(session), ctx)
        for market, n in counts.items():
            ctx.count(f"queued:{market}", n)

    async def _schedules_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        if ctx.only_sources is not None:  # a run for some feeds only
            return
        async with self._sessions() as session:
            read = await self.calendar.refresh(Repositories(session), ctx)
        summary.calendar = {"read": read}

    async def _channel_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        target = self.deps.target
        if ctx.admin.paused:
            summary.publish = {"skipped": "paused by an admin (/resume)"}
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

    async def _calendar_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            summary.calendar["post"] = await self.calendar.post(
                Repositories(session), ctx, self.publisher, self.deps.target
            )

    async def _editions_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            report = await self.editions.run(Repositories(session), ctx, self.deps.target)
        if self.editions.enabled:
            summary.editions = report.as_dict()
        for problem in report.problems:
            ctx.error(f"editions: {problem}")

    async def _publish_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        target = self.deps.target
        async with self._sessions() as session:
            report = await self.publisher.run(
                Repositories(session), ctx, target, self.market_data.for_article
            )
        summary.publish = {"mode": target.mode.value, "channel": target.key, **report.as_dict()}
        for error in report.errors:
            ctx.error(f"publish: {error}")

    async def _digest_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            summary.digests = await self.digests.run(Repositories(session), ctx, self.deps.target)

    async def _trending_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            summary.trending = await self.insights.run(Repositories(session), ctx)

    async def _maintenance_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            summary.cleaned = await maintenance.clean(
                Repositories(session), ctx, ctx.config.pipeline.retention
            )

    async def _mother_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        assert self.deps.mother is not None
        async with self._sessions() as session:
            await mother.notify(self.deps.mother, Repositories(session), ctx, summary.as_dict())
