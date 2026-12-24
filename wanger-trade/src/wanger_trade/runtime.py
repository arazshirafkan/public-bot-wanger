"""Wiring: real adapters from Settings + config (composition root). Tests build Deps directly."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from typing import Any

import httpx

from wanger_trade.adapters.http.fetcher import SafeFetcher
from wanger_trade.adapters.http.robots import RobotsChecker
from wanger_trade.adapters.http.ssrf import SystemResolver, UrlGuard
from wanger_trade.adapters.market_data import CoinGecko, EcbReference
from wanger_trade.adapters.mother import MotherWebhook
from wanger_trade.adapters.telegram.client import TelegramClient
from wanger_trade.ai.gemini import GeminiProvider
from wanger_trade.ai.prompts import PromptLibrary
from wanger_trade.config.loader import environment
from wanger_trade.config.models import AppConfig
from wanger_trade.db.engine import MEMORY_URL, create_all, create_engine
from wanger_trade.domain.chatref import ChatRef, ChatRefError
from wanger_trade.ports import SystemClock
from wanger_trade.services.coordination import DbRunLock, IntervalRateLimiter
from wanger_trade.services.pipeline import Deps
from wanger_trade.services.publish import resolve_target
from wanger_trade.settings import Settings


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


def edition_chats(config: AppConfig, env: Mapping[str, str]) -> dict[str, ChatRef]:
    """The chats of the switched-on extra channels (config/channels.yaml → ``chat_env``)."""
    chats: dict[str, ChatRef] = {}
    for channel in config.channels.channels:
        raw = (env.get(channel.chat_env) or "").strip()
        if not channel.enabled or not raw:
            continue
        # a wrong value counts as missing: the run reports it and the other channels go on
        with suppress(ChatRefError):
            chats[channel.id] = ChatRef.parse(raw)
    return chats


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
    chats = edition_chats(config, environment())
    prompts = PromptLibrary.load(settings.prompts_dir) if ai_active else None
    if settings.database_url is None:
        if target.mode.value != "dry_run":
            raise SetupError(
                "WANGER_TRADE_DATABASE_URL is not set (only a dry run works without it)"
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
        ai = None
        if settings.gemini_api_key is not None and prompts is not None:
            ai = GeminiProvider(settings.gemini_api_key, ai_http, config.pipeline.ai, prompts)
        market: dict[str, Any] = {}
        if config.market_data.coingecko.enabled:
            # tg_http: no redirects, a short timeout; the key goes only to the configured host
            market["prices"] = CoinGecko(
                config.market_data.coingecko, tg_http, settings.coingecko_api_key
            )
        if config.market_data.ecb_reference.enabled:
            market["reference"] = EcbReference(config.market_data.ecb_reference, fetcher, robots)
        mother = None
        if settings.mother_url is not None and settings.mother_secret is not None:
            guard = UrlGuard(SystemResolver(), http.allowed_ports)
            mother = MotherWebhook(settings.mother_url, settings.mother_secret, tg_http, guard)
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
                edition_chats=chats,
                mother=mother,
                **market,
            )
        finally:
            await engine.dispose()
