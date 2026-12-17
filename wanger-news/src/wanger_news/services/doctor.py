"""``doctor``: is the bot set up right? Token, webhook, channels and admin rights. Read-only."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx

from wanger_news.adapters.mother import HttpMotherBot, MotherBotError
from wanger_news.adapters.telegram.client import TelegramClient, TelegramError
from wanger_news.ai.prompts import PromptError, PromptLibrary
from wanger_news.config.models import AppConfig
from wanger_news.domain.chatref import ChatRef
from wanger_news.domain.enums import Transport
from wanger_news.runtime import telegram_client
from wanger_news.settings import Settings, token_problems


async def _chat_check(
    bot: TelegramClient,
    bot_id: int,
    label: str,
    ref: ChatRef,
    need_post: bool,
    out: Callable[[str], None],
) -> int:
    try:
        chat = await bot.call("getChat", {"chat_id": ref.api_value}, idempotent=True)
        member: dict[str, Any] = await bot.call(
            "getChatMember", {"chat_id": chat["id"], "user_id": bot_id}, idempotent=True
        )
    except TelegramError as exc:
        out(f"✖ {label} {ref}: {exc.description}")
        return 1
    status = member.get("status")
    if status not in ("administrator", "creator"):
        out(f"✖ {label} {ref} (id {chat['id']}): the bot is '{status}', it must be an admin")
        return 1
    if need_post and status == "administrator" and not member.get("can_post_messages", False):
        out(f"✖ {label} {ref}: the bot is admin but may not post messages")
        return 1
    out(f"✔ {label} {ref} → id {chat['id']} ({chat.get('title', '')}), bot is {status}")
    return 0


async def _ai_check(settings: Settings, config: AppConfig, out: Callable[[str], None]) -> int:
    ai = config.pipeline.ai
    try:
        PromptLibrary.load(settings.prompts_dir)
    except PromptError as exc:
        out(f"✖ prompts: {exc}")
        return 1
    if not ai.enabled:
        out("✖ ai.enabled is false: feed items will never be published (no Persian summary)")
        return 1
    if settings.gemini_api_key is None:
        out("✖ WANGER_NEWS_GEMINI_API_KEY is not set: feed items wait in ai_pending")
        return 1
    problems = 0
    async with httpx.AsyncClient(timeout=20) as http:
        for model in sorted({ai.model, ai.verifier, *ai.fallback_models}):
            try:  # model metadata: proves the key and the model name, uses no generation quota
                resp = await http.get(
                    f"{ai.api_base}/models/{model}",
                    headers={"x-goog-api-key": settings.gemini_api_key.get_secret_value()},
                )
            except httpx.HTTPError as exc:
                out(f"✖ Gemini {model}: {type(exc).__name__}")
                problems += 1
                continue
            if resp.status_code == 200:
                out(f"✔ Gemini model {model} is available to this key")
            else:
                out(f"✖ Gemini {model}: HTTP {resp.status_code} (key or model name)")
                problems += 1
    return problems


async def run_doctor(
    settings: Settings,
    config: AppConfig,
    out: Callable[[str], None],
    *,
    channels: tuple[ChatRef | None, ChatRef | None] | None = None,
) -> int:
    """``channels``: (test, main) as the bot panel set them, over the environment."""
    test, main = channels or (settings.test_channel_ref, settings.main_channel_ref)
    problems = await _ai_check(settings, config, out)
    out(f"config: {len(config.active_sources)} active sources")
    if settings.bot_token is None:
        out("✖ WANGER_NEWS_BOT_TOKEN is not set")
        return 1
    async with telegram_client(config) as http:
        bot = TelegramClient(settings.bot_token, http, base_url=settings.telegram_api_base)
        try:
            me = await bot.call("getMe", idempotent=True)
            out(f"✔ bot @{me.get('username')} (id {me['id']})")
            hook = await bot.call("getWebhookInfo", idempotent=True)
        except TelegramError as exc:
            out(f"✖ Bot API: {exc.description}")
            raw = settings.bot_token.get_secret_value()
            hints = token_problems(raw)
            if hints:
                out("  WANGER_NEWS_BOT_TOKEN is not a bot token: " + "; ".join(hints))
                out("  Put ONLY the token from @BotFather, like 123456789:AAH…, in the secret.")
            elif exc.code in (401, 404):
                out(
                    "  The token has the right shape but Telegram does not know it: it was "
                    "revoked or mistyped. Copy it again from @BotFather (/mybots → API Token)."
                )
            return problems + 1
        if hook.get("url"):
            out(
                "✖ a webhook is set, getUpdates cannot work while it is: remove it with "
                "deleteWebhook (or switch this deployment to webhook mode, a later phase)"
            )
            problems += 1
        else:
            out("✔ no webhook (getUpdates mode)")
        if test is None:
            out("✖ no test channel (WANGER_NEWS_TEST_CHANNEL or the bot panel): nothing is posted")
            problems += 1
        else:
            problems += await _chat_check(bot, int(me["id"]), "test channel", test, True, out)
        out(f"• publish target: {settings.publish_target} (/settings target can override)")
        if main is not None:
            problems += await _chat_check(bot, int(me["id"]), "main channel", main, True, out)
        targets = {
            str(c.api_value).lower(): label
            for c, label in ((test, "test"), (main, "main"))
            if c is not None
        }
        for source in config.sources.sources:
            if source.transport is not Transport.TELEGRAM_CHANNEL:
                continue
            if not source.active or source.telegram is None:
                out(f"• source {source.id}: inactive ({source.inactive_reason})")
                continue
            clash = targets.get(str(source.telegram.chat_ref.api_value).lower())
            if clash:
                out(
                    f"✖ source {source.id} is the same channel as the {clash} channel "
                    f"({source.telegram.chat}): posts there are treated as published, never as "
                    "source posts. Set the source channel to a different channel "
                    "(WANGER_NEWS_SOURCE_CHANNEL or /panel)."
                )
                problems += 1
                continue
            problems += await _chat_check(
                bot, int(me["id"]), f"source {source.id}", source.telegram.chat_ref, False, out
            )
        for edition in config.pipeline.editions.editions:  # Phase 6
            if not edition.active:
                out(f"• edition {edition.id}: switched off")
                continue
            problems += await _chat_check(
                bot, int(me["id"]), f"edition {edition.id}", edition.chat_ref, True, out
            )
    return (
        problems
        + await mother_check(settings, config, out)
        + await server_check(settings, config, out)
    )


async def server_check(settings: Settings, config: AppConfig, out: Callable[[str], None]) -> int:
    """Phase 7: is an always-on server running (its heartbeat), or do scheduled runs do it?"""
    if settings.database_url is None:
        return 0
    from sqlalchemy.ext.asyncio import AsyncSession

    from wanger_news.db.engine import create_engine
    from wanger_news.db.repositories import Repositories
    from wanger_news.ports import SystemClock
    from wanger_news.services.server import read_heartbeat, status_line

    engine = create_engine(settings.database_url.get_secret_value())
    try:
        async with AsyncSession(engine) as session:
            beat = await read_heartbeat(Repositories(session))
    except Exception as exc:  # the database check above already reports how it fails
        out(f"• server: unknown ({type(exc).__name__})")
        return 0
    finally:
        await engine.dispose()
    out("• " + status_line(beat, SystemClock().now(), config.pipeline.worker))
    return 0


async def mother_check(settings: Settings, config: AppConfig, out: Callable[[str], None]) -> int:
    """Phase 6: is the mother bot configured, and does it accept a signed ping?"""
    if not settings.mother_url.strip():
        out("• mother bot: not connected (WANGER_NEWS_MOTHER_URL is empty)")
        return 0
    if settings.mother_secret is None:
        out("✖ mother bot: WANGER_NEWS_MOTHER_SECRET is not set (reports must be signed)")
        return 1
    try:
        async with httpx.AsyncClient() as http:
            mother = HttpMotherBot(
                settings.mother_url, settings.mother_secret, http, config.pipeline.mother_bot
            )
            problem = await mother.ping()
    except MotherBotError as exc:
        out(f"✖ mother bot: {exc}")
        return 1
    if problem:
        out(f"✖ mother bot {mother.host}: signed ping not accepted ({problem})")
        return 1
    out(f"✔ mother bot {mother.host} accepted a signed ping")
    return 0
