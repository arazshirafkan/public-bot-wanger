"""Wiring: real adapters from Settings + config (composition root). Tests build Deps directly."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager

import httpx

from wanger_sports.adapters.http.fetcher import SafeFetcher
from wanger_sports.adapters.http.robots import RobotsChecker
from wanger_sports.adapters.http.ssrf import SystemResolver, UrlGuard
from wanger_sports.adapters.mother.webhook import MotherWebhook
from wanger_sports.adapters.sportsdata.football_data import FootballDataProvider
from wanger_sports.adapters.telegram.client import TelegramClient
from wanger_sports.ai.gemini import GeminiProvider
from wanger_sports.ai.prompts import PromptLibrary
from wanger_sports.config.models import AppConfig
from wanger_sports.db.engine import MEMORY_URL, create_all, create_engine
from wanger_sports.domain.chatref import ChatRef
from wanger_sports.ports import SystemClock
from wanger_sports.services.coordination import DbRunLock, IntervalRateLimiter
from wanger_sports.services.pipeline import Deps
from wanger_sports.services.publish import resolve_target
from wanger_sports.settings import Settings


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


def edition_chats(config: AppConfig, env: Mapping[str, str] | None = None) -> dict[str, ChatRef]:
    """Phase 7: each extra channel's chat, from the variable its ``chat_env`` names (a chat id
    is never in git). A channel whose variable is empty is skipped."""
    env = os.environ if env is None else env
    out = {}
    for route in config.channels.channels:
        raw = (env.get(route.chat_env) or "").strip()
        if route.enabled and raw:
            out[route.id] = ChatRef.parse(raw)
    return out


@asynccontextmanager
async def build(
    settings: Settings,
    config: AppConfig,
    *,
    dry_run: bool,
    out: Callable[[str], None] = print,
) -> AsyncIterator[Deps]:
    config = effective_config(settings, config)
    ai_active = config.pipeline.ai.enabled and settings.gemini_api_key is not None
    target = resolve_target(
        settings.publish_mode,
        settings.test_channel_ref,
        settings.main_channel_ref,
        dry_run=dry_run,
        ai_active=ai_active,
    )
    prompts = PromptLibrary.load(settings.prompts_dir) if ai_active else None
    if settings.database_url is None:
        if target.mode.value != "dry_run":
            raise SetupError(
                "WANGER_SPORTS_DATABASE_URL is not set (only a dry run works without it)"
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
        sports_data = None
        if config.pipeline.sports_data.enabled and settings.football_data_key is not None:
            sports_data = FootballDataProvider(
                settings.football_data_key, ai_http, config.pipeline.sports_data
            )
        chats = edition_chats(config)
        mother = None
        if settings.mother_url is not None and settings.mother_secret is not None:
            mother = MotherWebhook(
                settings.mother_url,
                settings.mother_secret,
                tg_http,
                UrlGuard(SystemResolver(), [443]),
            )
        ai = None
        if ai_active and settings.gemini_api_key is not None and prompts is not None:
            ai = GeminiProvider(settings.gemini_api_key, ai_http, config.pipeline.ai, prompts)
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
                owner_id=settings.owner_id,
                admin_ids=settings.admin_id_set,
                sports_data=sports_data,
                mother=mother,
                edition_chats=chats,
            )
        finally:
            await engine.dispose()
