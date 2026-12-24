"""Wiring: real adapters from Settings + config (composition root). Tests build Deps directly."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import httpx

from wanger_study.config.models import AppConfig
from wanger_study.core.ai.gemini import GeminiProvider
from wanger_study.core.ai.prompts import PromptLibrary
from wanger_study.core.db_engine import MEMORY_URL, create_all, create_engine
from wanger_study.core.http.fetcher import SafeFetcher
from wanger_study.core.http.robots import RobotsChecker
from wanger_study.core.http.ssrf import SystemResolver, UrlGuard
from wanger_study.core.mother import WebhookMotherBot
from wanger_study.core.telegram.client import TelegramClient
from wanger_study.ports import SystemClock
from wanger_study.services.coordination import DbRunLock, IntervalRateLimiter
from wanger_study.services.pipeline import Deps
from wanger_study.services.publish import resolve_target
from wanger_study.settings import Settings


class SetupError(Exception):
    pass


def effective_config(settings: Settings, config: AppConfig) -> AppConfig:
    """config/pipeline.yaml with the environment's overrides (MAX_POSTS_PER_RUN …)."""
    changes: dict[str, float | int] = {}
    if settings.max_posts_per_run is not None:
        changes["max_posts_per_run"] = settings.max_posts_per_run
    if settings.max_article_age_hours is not None:
        changes["max_article_age_hours"] = settings.max_article_age_hours
    return config.with_publish(**changes) if changes else config


def feed_client(config: AppConfig) -> httpx.AsyncClient:
    http = config.pipeline.http
    timeout = httpx.Timeout(http.timeout_seconds, connect=http.connect_timeout_seconds)
    return httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,  # every redirect hop goes through the SSRF guard
        limits=httpx.Limits(max_connections=http.concurrency * 2),
    )


def safe_fetcher(config: AppConfig, client: httpx.AsyncClient) -> SafeFetcher:
    http = config.pipeline.http
    return SafeFetcher(client, UrlGuard(SystemResolver(), http.allowed_ports), http)


def mother_bot(
    settings: Settings, config: AppConfig, client: httpx.AsyncClient
) -> WebhookMotherBot | None:
    url, secret = settings.mother_url, settings.mother_secret
    if url is None and secret is None:
        return None
    if url is None or secret is None:
        raise SetupError("WANGER_STUDY_MOTHER_URL and WANGER_STUDY_MOTHER_SECRET go together")
    timeout = config.pipeline.mother.timeout_seconds
    try:
        return WebhookMotherBot("wanger-study", url.get_secret_value(), secret, client, timeout)
    except ValueError as exc:
        raise SetupError(f"WANGER_STUDY_MOTHER_…: {exc}") from None


@asynccontextmanager
async def build(
    settings: Settings,
    config: AppConfig,
    *,
    dry_run: bool,
    out: Callable[[str], None] = print,
) -> AsyncIterator[Deps]:
    config = effective_config(settings, config)
    target = resolve_target(
        settings.publish_mode,
        settings.test_channel_ref,
        settings.main_channel_ref,
        dry_run=dry_run,
    )
    if settings.database_url is None:
        if target.mode.value != "dry_run":
            raise SetupError(
                "WANGER_STUDY_DATABASE_URL is not set (only a dry run works without it)"
            )
        out(
            "ℹ no database configured: dry run on an empty in-memory database "
            "(nothing is kept; every source is on its first fetch)\n"
        )
        engine = create_engine(MEMORY_URL)
        await create_all(engine)
    else:
        engine = create_engine(settings.database_url.get_secret_value())
    clock = SystemClock()
    tg_timeout = config.pipeline.telegram.request_timeout_seconds
    async with (
        feed_client(config) as feeds,
        httpx.AsyncClient(
            timeout=httpx.Timeout(tg_timeout, connect=5), follow_redirects=False
        ) as tg_http,
        httpx.AsyncClient(
            timeout=httpx.Timeout(config.pipeline.ai.timeout_seconds, connect=10),
            follow_redirects=False,
        ) as ai_http,
        # nothing from the environment (proxies): the address may be secret
        httpx.AsyncClient(trust_env=False, follow_redirects=False) as mother_http,
    ):
        fetcher = safe_fetcher(config, feeds)
        http = config.pipeline.http
        robots = RobotsChecker(fetcher, http.robots_user_agent) if http.respect_robots_txt else None
        bot = None
        if settings.bot_token is not None and target.mode.value != "dry_run":
            bot = TelegramClient(
                settings.bot_token,
                tg_http,
                base_url=settings.telegram_api_base,
                rate_limit_max_wait=config.pipeline.telegram.rate_limit_max_wait_seconds,
            )
        ai = None
        if settings.gemini_api_key is not None and config.pipeline.ai.enabled:
            prompts = PromptLibrary.load(settings.prompts_dir)
            ai = GeminiProvider(settings.gemini_api_key, ai_http, config.pipeline.ai, prompts)
        mother = mother_bot(settings, config, mother_http)
        try:
            yield Deps(
                config=config,
                engine=engine,
                clock=clock,
                fetcher=fetcher,
                robots=robots,
                bot=bot,
                target=target,
                lock=DbRunLock(engine, clock),
                limiter=IntervalRateLimiter(config.pipeline.publish.min_interval_seconds),
                out=out,
                ai=ai,
                mother=mother,
                owner_id=settings.owner_id,
                admin_ids=settings.admin_id_set,
            )
        finally:
            await engine.dispose()
