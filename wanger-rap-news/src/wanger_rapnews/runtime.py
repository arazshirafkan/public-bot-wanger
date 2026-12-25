"""The only composition root: settings + config → every service, wired to its ports. Tests call
``build`` with fakes (``api=FakeTelegram``, an in-memory database, ``FakeAIProvider``)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import socket
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from wanger_rapnews.adapters import redis as redis_adapter
from wanger_rapnews.ai.gemini import GeminiProvider
from wanger_rapnews.ai.prompts import PromptBook
from wanger_rapnews.ai.provider import AIProvider, NoAIProvider
from wanger_rapnews.ai.service import AIService
from wanger_rapnews.ai.terminology import TerminologyService
from wanger_rapnews.api.dashboard import Dashboard
from wanger_rapnews.bot.channels import ChannelService
from wanger_rapnews.bot.editorial import EditorialAdmin
from wanger_rapnews.bot.intel import IntelAdmin
from wanger_rapnews.bot.notify import Notifier
from wanger_rapnews.bot.rap import RapAdmin
from wanger_rapnews.bot.router import BotRouter
from wanger_rapnews.bot.routes import RouteAdmin
from wanger_rapnews.bot.sources import SourceAdmin
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.telegram_client import TelegramClient
from wanger_rapnews.ecosystem.mother import (
    MotherBotPort,
    MotherFeed,
    NullMotherBot,
    WebhookMotherBot,
)
from wanger_rapnews.enums import JobKind
from wanger_rapnews.ingestion.adapter import BotApiWebhook
from wanger_rapnews.ingestion.inbox import Poller
from wanger_rapnews.ingestion.ingest import IngestService
from wanger_rapnews.ingestion.processor import UpdateProcessor
from wanger_rapnews.intelligence.events import EventService
from wanger_rapnews.intelligence.facts import FactsService
from wanger_rapnews.intelligence.items import ItemRef
from wanger_rapnews.intelligence.rap import RapIntel, TrendService
from wanger_rapnews.intelligence.status import StatusService
from wanger_rapnews.observability.dashboard import DashboardData
from wanger_rapnews.observability.metrics import StatsService
from wanger_rapnews.observability.reports import ReportService
from wanger_rapnews.ports import (
    BotApi,
    Clock,
    LocalThrottle,
    LocalWakeBus,
    SendThrottle,
    SystemClock,
    WakeBus,
)
from wanger_rapnews.processing.article_review import ArticleReviewService
from wanger_rapnews.processing.articles import ArticlePipeline
from wanger_rapnews.processing.classify import Classifier
from wanger_rapnews.processing.deletions import DeletionService
from wanger_rapnews.processing.pipeline import Pipeline
from wanger_rapnews.processing.relevance import RelevanceFilter
from wanger_rapnews.processing.review import ReviewService
from wanger_rapnews.processing.transform import Transformer
from wanger_rapnews.publishing.corrections import CorrectionService
from wanger_rapnews.publishing.daily import DailyBriefService
from wanger_rapnews.publishing.edits import EditService
from wanger_rapnews.publishing.publisher import PublishService
from wanger_rapnews.publishing.render import Renderer
from wanger_rapnews.publishing.routing import RouteService
from wanger_rapnews.scheduler.scheduler import Scheduler
from wanger_rapnews.settings import Settings
from wanger_rapnews.sources.collector import Collector
from wanger_rapnews.sources.fetcher import SafeFetcher
from wanger_rapnews.sources.robots import RobotsChecker
from wanger_rapnews.sources.ssrf import Resolver, SystemResolver, UrlGuard
from wanger_rapnews.storage.db import Database
from wanger_rapnews.workers.jobs import JobHandler, JobRunner
from wanger_rapnews.workers.worker import Worker


class SetupError(Exception):
    """A deployment problem, explained in one line (no secret in it)."""


def new_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(3)}"


def ai_problem(settings: Settings, cfg: AppConfig) -> str | None:
    """Why there is no AI (None: Gemini can be used). Gemini needs ``ai.provider: gemini``,
    this bot's own key and every prompt file (D-21); ``/status`` and ``doctor`` show the
    reason."""
    if cfg.pipeline.ai.provider != "gemini":
        return "ai.provider is none"
    if settings.gemini_api_key is None:
        return "WANGER_RAPNEWS_GEMINI_API_KEY is not set"
    missing = PromptBook.load(settings.prompts_dir).missing()
    if missing:
        return f"prompt files missing: {', '.join(missing)}"
    return None


def choose_provider(
    settings: Settings, cfg: AppConfig, closers: list[Callable[[], Awaitable[Any]]]
) -> tuple[AIProvider, str | None]:
    """(the provider, why it is not the configured one, see ``ai_problem``)."""
    ai = cfg.pipeline.ai
    problem = ai_problem(settings, cfg)
    if problem is not None or settings.gemini_api_key is None:
        return NoAIProvider(), problem
    prompts = PromptBook.load(settings.prompts_dir)
    http = httpx.AsyncClient(timeout=ai.timeout_seconds)
    closers.append(http.aclose)
    return GeminiProvider(settings.gemini_api_key, http, ai, prompts, cfg.languages), None


@dataclass
class Runtime:
    settings: Settings
    cfg: AppConfig
    db: Database
    clock: Clock
    api: BotApi | None
    wake: WakeBus
    throttle: SendThrottle
    notifier: Notifier
    classifier: Classifier
    ai_provider: AIProvider
    ingest: IngestService
    pipeline: Pipeline
    publisher: PublishService
    edits: EditService
    review: ReviewService
    channels: ChannelService
    deletions: DeletionService
    stats: StatsService
    router: BotRouter
    processor: UpdateProcessor
    runner: JobRunner
    worker: Worker
    scheduler: Scheduler
    webhook: BotApiWebhook
    poller: Poller | None
    worker_id: str
    # ---- Phase 2: public sources
    ai: AIService
    terms: TerminologyService
    relevance: RelevanceFilter
    fetcher: SafeFetcher
    robots: RobotsChecker
    articles: ArticlePipeline
    article_review: ArticleReviewService
    collector: Collector
    redis: Any = None
    #: Phase 2: why there is no AI although the config asks for one (None: as configured)
    ai_note: str | None = None
    # ---- Phase 3: intelligence (D-29 … D-35)
    events: EventService | None = None
    facts: FactsService | None = None
    status: StatusService | None = None
    # Phase 4
    rap: RapIntel | None = None
    trends: TrendService | None = None
    # Phase 5
    corrections: CorrectionService | None = None
    daily: DailyBriefService | None = None
    reports: ReportService | None = None
    # Phase 6
    routing: RouteService | None = None
    mother: MotherFeed | None = None
    #: the read-only web dashboard (D-49): only with WANGER_RAPNEWS_DASHBOARD_TOKEN
    dashboard: Dashboard | None = None
    _closers: list[Callable[[], Awaitable[Any]]] = field(default_factory=list)

    async def start(self) -> None:
        """Before the first cycle: the ``admins`` table follows WANGER_RAPNEWS_ADMIN_IDS."""
        async with self.db.tx() as repos:
            await repos.admins.sync(self.settings.admin_list, self.clock.now())
        start = getattr(self.wake, "start", None)
        if start is not None:
            await start()

    async def close(self) -> None:
        stop = getattr(self.wake, "stop", None)
        if stop is not None:
            await stop()
        for closer in reversed(self._closers):
            with contextlib.suppress(Exception):  # closing is best effort
                await closer()


def build(
    settings: Settings,
    cfg: AppConfig,
    *,
    db: Database | None = None,
    api: BotApi | None = None,
    use_telegram: bool = True,
    clock: Clock | None = None,
    ai_provider: AIProvider | None = None,
    redis_client: Any = None,
    worker_id: str | None = None,
    separate_processes: bool = False,
    throttle: SendThrottle | None = None,
    sleep: Callable[[float], Awaitable[None]] | None = None,
    source_http: httpx.AsyncClient | None = None,
    resolver: Resolver | None = None,
    mother_http: httpx.AsyncClient | None = None,
) -> Runtime:
    """``api``: an injected Bot API (tests); otherwise one is made from the token, if any.
    ``separate_processes``: roles run in different processes (docker compose app/worker/
    scheduler) — without Redis the worker then polls for new updates every few seconds.
    ``throttle`` / ``sleep``: injected by tests (no real waiting). ``source_http`` /
    ``resolver`` (Phase 2): the HTTP client and DNS of public sources (tests: a mock transport
    and a fixed table — tests never touch the network). ``mother_http`` (Phase 6, D-50): the
    client of the mother bot's webhook (tests: a mock transport)."""
    clock = clock or SystemClock()
    worker_id = worker_id or new_worker_id()
    closers: list[Callable[[], Awaitable[Any]]] = []
    tg = cfg.pipeline.telegram

    if db is None:
        if settings.database_url is None:
            raise SetupError("WANGER_RAPNEWS_DATABASE_URL is not set")
        db = Database.from_url(settings.database_url.get_secret_value())
        closers.append(db.dispose)

    if api is None and use_telegram and settings.bot_token is not None:
        http = httpx.AsyncClient(timeout=tg.request_timeout_seconds)
        closers.append(http.aclose)
        api = TelegramClient(
            settings.bot_token,
            http,
            base_url=settings.telegram_api_base,
            rate_limit_max_wait=tg.rate_limit_max_wait_seconds,
        )

    wake: WakeBus
    pacing: SendThrottle
    if redis_client is None and settings.redis_url is not None:
        redis_client = redis_adapter.connect(settings.redis_url.get_secret_value())
        closers.append(redis_client.aclose)
    if redis_client is not None:
        wake = redis_adapter.RedisWakeBus(redis_client)
        pacing = redis_adapter.RedisThrottle(redis_client)

        async def redis_check() -> str:
            return "ok" if await redis_adapter.ping(redis_client) else "error"

        check: Callable[[], Awaitable[str]] | None = redis_check
    else:
        wake, pacing, check = LocalWakeBus(), LocalThrottle(), None
    if throttle is not None:
        pacing = throttle

    admins = settings.admin_list
    notifier = Notifier(api, admins, cfg.pipeline.notices.notify)
    classifier = Classifier(cfg.classification)
    ai_note: str | None = None
    if ai_provider is not None:
        provider: AIProvider = ai_provider
    else:
        provider, ai_note = choose_provider(settings, cfg, closers)
    ai = AIService(
        provider, cfg.pipeline.ai, db, clock, sleep=sleep or asyncio.sleep,
        embed_calls_per_day=cfg.pipeline.intelligence.max_embeddings_per_day,
    )  # fmt: skip
    transformer = Transformer(ai, cfg.pipeline.ai, cfg.languages)
    renderer = Renderer(settings.templates_dir, cfg.pipeline.templates, cfg.languages)
    terms = TerminologyService(db, cfg.terminology, clock)

    ingest = IngestService(cfg, clock)
    # Phase 3 (D-29 … D-35): events, semantic duplicates, facts and the six-state status
    events = EventService(db, cfg, clock, ai)
    pipeline = Pipeline(db, cfg, clock, classifier, transformer, terms, events=events)
    publisher = PublishService(db, api, cfg, renderer, pacing, notifier, clock)
    edits = EditService(db, cfg, renderer, publisher, classifier, transformer, notifier, clock)
    # Phase 4 (D-37 … D-41): importance, breaking news, trends, releases and disses
    rap = RapIntel(cfg, clock)
    trends = TrendService(db, cfg, clock)
    status = StatusService(db, cfg, clock, notifier, edits, rap=rap)
    publisher.gate = status
    facts = FactsService(db, cfg, clock, ai, status, rap=rap)
    review = ReviewService(db, cfg, notifier, clock, wake, classifier.labels)
    channels = ChannelService(db, api, cfg, clock, wake)
    deletions = DeletionService(db, api, cfg, clock)
    stats = StatsService(
        db, cfg, clock, telegram_mode=settings.telegram_mode, ai_provider=provider.name,
        redis_check=check, review=review, ai_calls_today=ai.calls_today, ai_note=ai_note,
    )  # fmt: skip
    # Phase 2: the admins' review of articles and their commands for public sources
    article_review = ArticleReviewService(db, cfg, notifier, clock, wake, classifier.labels)
    source_admin = SourceAdmin(db, cfg, clock, terms, ai)
    # Phase 5 (D-42 … D-46): corrections, the daily brief, the admins' reports
    corrections = CorrectionService(db, cfg, api, publisher, edits, renderer, clock)
    daily = DailyBriefService(db, cfg, renderer, publisher, clock)
    reports = ReportService(db, cfg, clock, notifier, publisher)
    # Phase 6 (D-47, D-48): copies of published news in routed channels
    routing = RouteService(
        db, cfg, renderer, publisher, api, transformer, ai, terms, notifier, clock
    )
    dashboard = None
    if settings.dashboard_enabled and cfg.pipeline.dashboard.enabled:
        assert settings.dashboard_token is not None  # dashboard_enabled says so
        dashboard = Dashboard(
            DashboardData(db, cfg, clock, stats, reports),
            cfg.pipeline.dashboard,
            settings.dashboard_token.get_secret_value(),
            clock,
            settings.templates_dir,
            languages=tuple(cfg.languages.codes),
        )
    router = BotRouter(
        db=db,
        api=api,
        admins=admins,
        access_denied_cooldown_seconds=cfg.pipeline.notices.access_denied_cooldown_minutes * 60,
        notifier=notifier,
        channels=channels,
        review=review,
        publisher=publisher,
        deletions=deletions,
        stats=stats,
        clock=clock,
        wake=wake,
        article_review=article_review,
        sources=source_admin,
        intel=IntelAdmin(db, cfg, clock, status, events=events),
        rap=RapAdmin(db, cfg, clock, trends),
        editorial=EditorialAdmin(db, cfg, clock, corrections, daily, reports),
        routes=RouteAdmin(db, cfg, clock, channels),
        routing=routing,
    )
    processor = UpdateProcessor(db, ingest, router, notifier, clock, wake)

    async def process(post_id: uuid.UUID, details: dict[str, Any]) -> str:
        return await pipeline.process(post_id)

    async def publish(post_id: uuid.UUID, details: dict[str, Any]) -> str:
        version = details.get("version")
        return await publisher.publish(post_id, int(version) if version is not None else None)

    async def edit(post_id: uuid.UUID, details: dict[str, Any]) -> str:
        return await edits.apply(
            post_id, int(details.get("version") or 0), approved=bool(details.get("approved"))
        )

    # ---- Phase 2: public sources (D-15 … D-25)
    http_cfg = cfg.pipeline.sources.http
    if source_http is None:
        source_http = SafeFetcher.client(http_cfg)
        closers.append(source_http.aclose)
    guard = UrlGuard(resolver or SystemResolver(), http_cfg.allowed_ports)
    fetcher = SafeFetcher(source_http, guard, http_cfg, sleep=sleep or asyncio.sleep)
    robots = RobotsChecker(
        fetcher, http_cfg.robots_user_agent, clock.now, http_cfg.robots_cache_hours
    )
    relevance = RelevanceFilter(cfg.classification, cfg.pipeline.relevance, cfg.languages)
    articles = ArticlePipeline(
        db, cfg, clock, classifier, transformer, ai, relevance, terms, events=events
    )

    async def article(article_id: uuid.UUID, details: dict[str, Any]) -> str:
        # an admin's /publish <url>: the collector reads the page first (D-22)
        outcome = await collector.read_manual(article_id)
        if outcome is None:
            outcome = await articles.process(article_id)
        await collector.tell_manual(article_id, outcome)
        return outcome

    async def article_publish(article_id: uuid.UUID, details: dict[str, Any]) -> str:
        return await publisher.publish_article(article_id)

    # ---- Phase 3: facts of an event member, or the edit of a raised «📌» line
    async def intel(post_id: uuid.UUID, details: dict[str, Any]) -> str:
        ref = ItemRef.post(post_id)
        if details.get("sync"):
            return await status.sync(ref, str(details["sync"]))
        if details.get("edit"):  # D-56: the facts of a source edit
            return await facts.run(ref, edit=str(details["edit"]))
        return await facts.run(ref)

    async def article_intel(article_id: uuid.UUID, details: dict[str, Any]) -> str:
        ref = ItemRef.article(article_id)
        if details.get("sync"):
            return await status.sync(ref, str(details["sync"]))
        return await facts.run(ref)

    handlers: dict[str, JobHandler] = {
        JobKind.PROCESS.value: process,
        JobKind.PUBLISH.value: publish,
        JobKind.EDIT.value: edit,
        JobKind.ARTICLE.value: article,
        JobKind.ARTICLE_PUBLISH.value: article_publish,
        JobKind.INTEL.value: intel,
        JobKind.ARTICLE_INTEL.value: article_intel,
    }
    runner = JobRunner(db, handlers, cfg.pipeline.publish, notifier, clock, worker_id)
    worker = Worker(
        db, processor, runner, review, cfg, clock, wake, worker_id,
        shared_wakeups=not separate_processes or redis_client is not None,
        article_review=article_review,
    )  # fmt: skip
    collector = Collector(
        db, cfg, clock, fetcher, robots, notifier, runner, wake, worker_id,
        sleep=sleep or asyncio.sleep,
    )  # fmt: skip
    collector.steps.append(("trending", trends.snapshot))  # Phase 4 (D-39)
    scheduler = Scheduler(db, api, settings, cfg, notifier, clock, worker_id)
    # Phase 5: the daily brief (D-44) and the weekly report (D-45), each due by its own clock
    # Phase 6: routed channels' copies first (withdrawals, new copies, their edits)
    scheduler.steps.append(("routes", routing.tick))
    # Phase 6 (D-50): what was published, to the mother bot (off unless its URL and key are set)
    port: MotherBotPort = NullMotherBot()
    if settings.mother_enabled and settings.mother_secret is not None:
        if mother_http is None:
            mother_http = WebhookMotherBot.client()
            closers.append(mother_http.aclose)
        port = WebhookMotherBot(
            settings.mother_url,
            settings.mother_secret.get_secret_value(),
            mother_http,
            clock,
            cfg.pipeline.mother.timeout_seconds,
        )
    mother = MotherFeed(db, cfg.pipeline.mother, clock, port, notifier)
    scheduler.steps.append(("mother", mother.tick))
    scheduler.steps.append(("daily", daily.tick))
    scheduler.steps.append(("weekly", reports.weekly_tick))
    webhook = BotApiWebhook(db, clock, wake)
    poller = Poller(db, api, tg, clock, wake) if api is not None else None
    return Runtime(
        settings=settings,
        cfg=cfg,
        db=db,
        clock=clock,
        api=api,
        wake=wake,
        throttle=pacing,
        notifier=notifier,
        classifier=classifier,
        ai_provider=provider,
        ingest=ingest,
        pipeline=pipeline,
        publisher=publisher,
        edits=edits,
        review=review,
        channels=channels,
        deletions=deletions,
        stats=stats,
        router=router,
        processor=processor,
        runner=runner,
        worker=worker,
        scheduler=scheduler,
        webhook=webhook,
        poller=poller,
        worker_id=worker_id,
        ai=ai,
        terms=terms,
        relevance=relevance,
        fetcher=fetcher,
        robots=robots,
        articles=articles,
        article_review=article_review,
        collector=collector,
        redis=redis_client,
        ai_note=ai_note,
        events=events,
        facts=facts,
        status=status,
        rap=rap,
        trends=trends,
        corrections=corrections,
        daily=daily,
        reports=reports,
        routing=routing,
        mother=mother,
        dashboard=dashboard,
        _closers=closers,
    )
