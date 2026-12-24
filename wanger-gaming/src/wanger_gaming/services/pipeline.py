"""One full pass (``run-once``): lock → seed → inbox (admins) → ingest (incl. the gaming rules)
→ queue → AI (translate what is approved, new base texts, translate) → review cards → publish.

Every stage is isolated: a failure is recorded and the next stage still runs. Every stage is
resumable: its input is a status (or a pending job) in the database, so an interrupted run is
simply continued by the next one.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine

from wanger_gaming import PHASE
from wanger_gaming.adapters.http.robots import RobotsChecker
from wanger_gaming.adapters.telegram.client import TelegramError
from wanger_gaming.ai.provider import AIProvider
from wanger_gaming.config.models import AppConfig
from wanger_gaming.db.engine import session_factory
from wanger_gaming.db.repositories import Repositories
from wanger_gaming.domain import admin_settings
from wanger_gaming.domain.admin_settings import AdminState
from wanger_gaming.domain.enums import PublishMode, RunStatus
from wanger_gaming.domain.server import alive
from wanger_gaming.ports import (
    BotApi,
    CalendarSource,
    Clock,
    FeedFetcher,
    MotherSender,
    RateLimiter,
    RunLock,
)
from wanger_gaming.services.ai_stage import BaseTextStage
from wanger_gaming.services.budget import AICaller
from wanger_gaming.services.calendar import CalendarService
from wanger_gaming.services.commands import CommandService
from wanger_gaming.services.context import RunContext
from wanger_gaming.services.dedup import DedupService
from wanger_gaming.services.deliver import DeliveryService
from wanger_gaming.services.digest import DigestService
from wanger_gaming.services.inbox import InboxService
from wanger_gaming.services.ingest import HealthSnapshot, IngestService
from wanger_gaming.services.languages import Rules, active_languages
from wanger_gaming.services.publish import PublishService
from wanger_gaming.services.queue import QueueService
from wanger_gaming.services.review import ReviewService
from wanger_gaming.services.server import STANDBY_TRIGGERS, read_heartbeat
from wanger_gaming.services.targets import PublishSetupError, Target
from wanger_gaming.services.translate import TranslateReport, TranslateStage

log = logging.getLogger("wanger_gaming.pipeline")
LOCK_NAME = "pipeline"
RETENTION_KEY = "retention.last_run"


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
    ai: AIProvider | None = None
    ai_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    owner_id: int | None = None
    admin_ids: frozenset[int] = frozenset()
    calendar: CalendarSource | None = None
    mother: MotherSender | None = None


async def seed(repos: Repositories, config: AppConfig, clock: Clock) -> dict[str, int]:
    """Mirror config/sources.yaml and glossary.yaml into the database (idempotent)."""
    now = clock.now()
    sources = await repos.sources.sync(config.sources.sources, now)
    await repos.glossary.sync(config.glossary.names, now)
    return {"sources": sources}


class Pipeline:
    def __init__(self, deps: Deps) -> None:
        self.deps = deps
        self._sessions = session_factory(deps.engine)
        self._wire(AdminState())

    def _wire(self, state: AdminState) -> None:
        """The services of this run: the config files plus what the admins changed."""
        deps = self.deps
        self._state = state
        self.config = config = admin_settings.apply(deps.config, state)
        self.languages = active_languages(config, deps.target)
        rules = Rules(config)
        self.dedup = DedupService(config.pipeline.dedup)
        self.ingest = IngestService(config, deps.fetcher, deps.robots, self.dedup)
        self.queue = QueueService(config)
        self.publisher = PublishService(config, deps.bot, deps.limiter)
        self.delivery = DeliveryService(config, self.publisher, deps.limiter, rules)
        self.base_texts = BaseTextStage(config, rules)
        self.translator = TranslateStage(config, rules)
        self.calendar = CalendarService(config, deps.calendar, rules)
        self.digest = DigestService(config, self.publisher, deps.limiter, rules)
        self.review = ReviewService(config, self.base_texts, self.delivery, rules, self.languages)
        commands = CommandService(
            config, deps.config, self.review, deps.target, rules, self.languages
        )
        self.inbox = InboxService(commands, self.review)

    @property
    def ai_on(self) -> bool:
        return self.deps.ai is not None and self.config.pipeline.ai.enabled

    async def _load_state(self, repos: Repositories, ctx: RunContext) -> None:
        keys = (
            admin_settings.OVERRIDES_KEY,
            admin_settings.PAUSED_KEY,
            admin_settings.SOURCES_OFF_KEY,
            admin_settings.LANGUAGES_KEY,
        )
        state = AdminState.of({key: await repos.settings.get(key) for key in keys})
        if state != self._state:
            self._wire(state)
        ctx.config = self.config

    async def _server_alive(self) -> bool:
        """Is the always-on server running this bot? (Then a scheduled run stands by.)"""
        try:
            async with self._sessions() as session:
                beat = await read_heartbeat(Repositories(session))
        except Exception:  # a database hiccup: run as usual (the lock still protects)
            return False
        worker = self.deps.config.pipeline.worker
        return alive(beat, self.deps.clock.now(), worker.fallback_after_minutes)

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
            bot=deps.bot,
            owner_id=deps.owner_id,
            admin_ids=deps.admin_ids,
        )
        ttl = timedelta(minutes=deps.config.pipeline.locks.run_ttl_minutes)
        if opts.trigger in STANDBY_TRIGGERS and await self._server_alive():
            log.info("run_standby", extra={"run_id": run_id})
            return RunSummary(run_id, RunStatus.STANDBY, dry_run)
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
        if opts.trigger == "server" and self._idle(summary):
            return summary  # the server runs every minute: a run with nothing to do is not logged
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
        await self._tell_mother(summary)
        return summary

    async def _tell_mother(self, summary: RunSummary) -> None:
        """Counts and ids only, when something happened; a failure never stops the bot."""
        publish, mother = summary.publish, self.deps.mother
        sent, cards = int(publish.get("sent") or 0), int(summary.review.get("cards") or 0)
        digests = publish.get("digests") or {}
        if mother is None or summary.dry_run or not (sent or cards or digests or summary.errors):
            return
        try:
            async with self._sessions() as session:
                counts = await Repositories(session).articles.status_counts()
            await mother.send(
                "run",
                {
                    "phase": PHASE,
                    "run_id": summary.run_id,
                    "status": summary.status.value,
                    "published": sent,
                    "languages": publish.get("languages") or {},
                    "review_cards": cards,
                    "pending_review": counts.get("pending_review", 0),
                    "digests": digests,
                    "errors": len(summary.errors),
                },
            )
        except Exception:
            log.exception("mother_report_failed", extra={"run_id": summary.run_id})

    async def _stages(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            repos = Repositories(session)
            counts = await seed(repos, ctx.config, ctx.clock)
            await repos.commit()
            ctx.count("sources_in_config", counts["sources"])
            await self._load_state(repos, ctx)
        await self._stage(ctx, "inbox", self._inbox_stage, summary)
        await self._stage(ctx, "ingest", self._ingest_stage, summary)
        await self._stage(ctx, "calendar", self._calendar_stage, summary)
        await self._stage(ctx, "queue", self._queue_stage, summary)
        if self.ai_on:
            await self._stage(ctx, "ai", self._ai_stage, summary)
        await self._stage(ctx, "review", self._review_stage, summary)
        await self._stage(ctx, "publish", self._publish_stage, summary)
        await self._stage(ctx, "retention", self._retention_stage, summary)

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

    @staticmethod
    def _idle(summary: RunSummary) -> bool:
        fetched = any("skipped" not in source for source in summary.sources.values())
        done = any(summary.publish.get(key) for key in ("sent", "previewed", "failed", "digests"))
        asked = summary.ai.get("calls") or summary.review
        return not (fetched or done or asked or summary.errors)

    async def _retention_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        cfg = ctx.config.pipeline.retention
        now = ctx.now()
        async with self._sessions() as session:
            repos = Repositories(session)
            today = now.date().isoformat()
            if await repos.settings.get(RETENTION_KEY) == today:
                return
            await repos.logs.delete_before(now - timedelta(days=cfg.log_days))
            texts = now - timedelta(days=cfg.text_days)
            await repos.articles.empty_texts_before(texts)
            await repos.texts.forget_before(texts)
            await repos.posts.empty_texts_before(texts)
            await repos.ai_runs.delete_before(texts)
            await repos.stories.forget_before(texts)
            await repos.offers.delete_before(texts)
            await repos.updates.delete_before(now - timedelta(days=cfg.log_days))
            await repos.settings.set(RETENTION_KEY, today, now)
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
            for status in ("held", "filtered", "irrelevant", "duplicate"):
                if report.counts.get(status):
                    ctx.count(status, report.counts[status])
            if not report.ok:
                ctx.error(f"source {fetch.source.id}: {(report.error or '')[:150]}")

    async def _calendar_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            repos = Repositories(session)
            entries = await self.calendar.refresh(repos, ctx)
            if entries is not None:
                ctx.count("calendar_entries", entries)
            if self.ai_on and await self.calendar.weekly(repos, ctx, self.languages):
                ctx.count("weekly_calendar")

    async def _inbox_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        """Buttons and commands first: a decision or a changed setting counts in this run."""
        if ctx.bot is None or ctx.dry_run or not ctx.admin_ids:
            return
        async with self._sessions() as session:
            repos = Repositories(session)
            try:
                await self.inbox.poll(repos, ctx)
            except TelegramError as exc:  # what is already stored is still processed
                await repos.rollback()
                ctx.error(f"inbox: {str(exc)[:200]}")
            handled = await self.inbox.process(repos, ctx)
            if handled:
                summary.review["inbox"] = handled
            await self._load_state(repos, ctx)

    async def _queue_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            repos = Repositories(session)
            counts = await self.queue.run(repos, ctx, ai=self.ai_on)
            expired = await self.delivery.prepare(repos, ctx, self.languages)
        for event, n in counts.items():
            ctx.count(f"queued:{event}", n)
        if expired:
            ctx.count("deliveries_expired", expired)

    async def _ai_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        """Approved items are translated first, then new base texts are written."""
        assert self.deps.ai is not None
        if not self.languages:
            return
        caller = AICaller(self.deps.ai, self.config.pipeline.ai, self.deps.ai_sleep)
        translations = TranslateReport()
        async with self._sessions() as session:
            repos = Repositories(session)
            await caller.start(repos, ctx)
            await self.translator.run(repos, ctx, caller, self.languages, translations)
            base = await self.base_texts.run(repos, ctx, caller, self.languages)
            await self.translator.run(repos, ctx, caller, self.languages, translations)
        summary.ai = {
            "calls": caller.calls,
            "stopped": caller.stopped,
            "base_texts": base.as_dict(),
            **translations.as_dict(),
        }
        if caller.stopped and caller.stopped != "budget":
            ctx.error(f"ai: {caller.stopped}")

    async def _review_stage(self, ctx: RunContext, summary: RunSummary) -> None:
        async with self._sessions() as session:
            cards = await self.review.send_cards(Repositories(session), ctx)
        if cards:
            summary.review["cards"] = cards

    async def _publish_stage(self, ctx: RunContext, summary: RunSummary) -> None:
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
            repos = Repositories(session)
            await self.publisher.reconcile_stale_claims(repos, ctx)
            report = await self.delivery.run(repos, ctx, target, self.languages)
            totals = {k: report.total(k) for k in ("sent", "previewed", "failed", "uncertain")}
            errors = report.errors
            if not self.ai_on and target.mode is not PublishMode.MAIN:
                plain = await self.publisher.run(repos, ctx, target)  # Phase 1: no AI key
                found = plain.as_dict()
                totals = {k: n + found[k] for k, n in totals.items()}
                totals["expired"] = plain.expired
                errors = errors + plain.errors
        digests: dict[str, str] = {}
        if self.ai_on:
            async with self._sessions() as session:
                digests = await self.digest.run(Repositories(session), ctx, target, self.languages)
        summary.publish = {
            "mode": target.mode.value,
            "channel": target.key,
            **totals,
            "languages": report.languages,
            **({"digests": digests} if digests else {}),
        }
        for error in errors:
            ctx.error(f"publish: {error}")
