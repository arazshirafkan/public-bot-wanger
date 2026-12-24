"""Wiring: real adapters from Settings + config (composition root). Tests build Deps directly."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import httpx

from wanger_gaming.adapters.http.fetcher import SafeFetcher
from wanger_gaming.adapters.http.robots import RobotsChecker
from wanger_gaming.adapters.http.ssrf import SystemResolver, UrlGuard
from wanger_gaming.adapters.igdb import IgdbCalendar
from wanger_gaming.adapters.mother import MotherWebhook
from wanger_gaming.adapters.telegram.client import TelegramClient
from wanger_gaming.ai.gemini import GeminiProvider
from wanger_gaming.ai.prompts import PromptLibrary
from wanger_gaming.config.models import AppConfig
from wanger_gaming.db.engine import MEMORY_URL, create_all, create_engine
from wanger_gaming.ports import SystemClock
from wanger_gaming.services.coordination import DbRunLock, IntervalRateLimiter
from wanger_gaming.services.pipeline import Deps
from wanger_gaming.services.targets import resolve_target
from wanger_gaming.settings import Settings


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


def calendar_source(
    settings: Settings, config: AppConfig, client: httpx.AsyncClient
) -> IgdbCalendar | None:
    """None without the owner's credentials or with the source switched off."""
    ident, secret = settings.igdb_client_id, settings.igdb_client_secret
    source = config.source("igdb")
    if ident is None or secret is None or source is None or not source.active:
        return None
    return IgdbCalendar(client, ident, secret, config.pipeline.calendar)


def mother_bot(
    settings: Settings, config: AppConfig, client: httpx.AsyncClient
) -> MotherWebhook | None:
    """None unless both the address and the signing secret are set."""
    if settings.mother_url is None or settings.mother_secret is None:
        return None
    guard = UrlGuard(SystemResolver(), config.pipeline.http.allowed_ports)
    try:
        return MotherWebhook(settings.mother_url, settings.mother_secret, client, guard)
    except ValueError as exc:
        raise SetupError(str(exc)) from None


def safe_fetcher(config: AppConfig, client: httpx.AsyncClient) -> SafeFetcher:
    http = config.pipeline.http
    return SafeFetcher(client, UrlGuard(SystemResolver(), http.allowed_ports), http)


@asynccontextmanager
async def build(
    settings: Settings,
    config: AppConfig,
    *,
    dry_run: bool,
    out: Callable[[str], None] = print,
) -> AsyncIterator[Deps]:
    config = effective_config(settings, config)
    ai_cfg = config.pipeline.ai
    use_ai = settings.gemini_api_key is not None and ai_cfg.enabled
    packs = config.languages.languages
    target = resolve_target(
        settings.publish_mode,
        settings.test_channel_ref,
        dry_run=dry_run,
        channels=settings.language_channels({c: p.chat_env for c, p in packs.items()}),
        ai=use_ai,
    )
    if settings.database_url is None:
        if target.mode.value != "dry_run":
            raise SetupError(
                "WANGER_GAMING_DATABASE_URL is not set (only a dry run works without it)"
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
            timeout=httpx.Timeout(ai_cfg.timeout_seconds, connect=10), follow_redirects=False
        ) as ai_http,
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
        if use_ai and settings.gemini_api_key is not None:
            prompts = PromptLibrary.load(settings.prompts_dir)
            ai = GeminiProvider(settings.gemini_api_key, ai_http, ai_cfg, prompts)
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
                mother=None if dry_run else mother_bot(settings, config, tg_http),
                calendar=calendar_source(settings, config, ai_http),
                owner_id=settings.owner_id,
                admin_ids=settings.admin_id_set,
            )
        finally:
            await engine.dispose()
