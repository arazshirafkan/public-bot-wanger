"""Admin commands and buttons (spec §8). Every private message and button press goes through
the middleware chain (private chat → admin check) before a handler runs.

Phase 2: public sources (``/sources``, ``/addsource``, ``/source``, ``/removesource``,
``/fetch``), ``/publish <url>``, the terminology (``/terms``, ``/addterm``, ``/removeterm``) and
``/settings`` (``bot/sources.py``); ``/approve``, ``/reject``, ``/retry`` and ``/post`` take the
id of a channel post or of an article (``article_review.resolve``), and an article's review card
has the buttons ``ar:a:<id>`` / ``ar:r:<id>``.

Phase 3: the artist registry (``/artists``, ``/artist``) and events (``/events``, ``/event``) —
``bot/intel.py``.

Phase 5: ``/review``, ``/correct``, ``/corrections``, ``/daily``, ``/weekly``, ``/analytics``,
``/sourcehealth`` — ``bot/editorial.py``.

Phase 6: routed channels (``/route``, ``/routes`` — ``bot/routes.py``) and a translated copy's
review card (``rc:a:<id>`` / ``rc:r:<id>`` — ``publishing/routing.py``); D-53: a translated note's
card (``rn:a:<copy>.<note>`` / ``rn:r:<copy>.<note>``)."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from wanger_rapnews.bot import texts
from wanger_rapnews.bot.channels import ChannelError, ChannelService, Reply
from wanger_rapnews.bot.editorial import EditorialAdmin
from wanger_rapnews.bot.intel import IntelAdmin
from wanger_rapnews.bot.middlewares import (
    AdminOnly,
    Event,
    Middleware,
    PrivateChatOnly,
    run_chain,
)
from wanger_rapnews.bot.notify import Notifier
from wanger_rapnews.bot.parsing import chat_ref, parse_command, split_args
from wanger_rapnews.bot.rap import RapAdmin
from wanger_rapnews.bot.routes import RouteAdmin
from wanger_rapnews.bot.sources import SourceAdmin
from wanger_rapnews.channel_settings import SettingError, parse_language
from wanger_rapnews.core.chatref import ChatRef
from wanger_rapnews.core.telegram_client import TelegramError
from wanger_rapnews.core.telegram_html import esc
from wanger_rapnews.core.telegram_types import CallbackQuery, Message
from wanger_rapnews.observability.metrics import StatsService
from wanger_rapnews.ports import WORK_TOPIC, BotApi, Clock, WakeBus
from wanger_rapnews.processing.article_review import ArticleReviewService, resolve
from wanger_rapnews.processing.deletions import DeletionService
from wanger_rapnews.processing.review import ReviewService
from wanger_rapnews.publishing.fit import visible_text
from wanger_rapnews.publishing.publisher import PAUSED_KEY, PublishService
from wanger_rapnews.publishing.routing import RouteService
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Article, TelegramPost

log = logging.getLogger("wanger_rapnews.bot")

#: when the router was built without the Phase 2 services (some tests)
NOT_AVAILABLE = "این بخش در این نسخه فعال نیست."


@dataclass(frozen=True, slots=True)
class Command:
    user_id: int
    chat_id: int
    args: str
    update_id: int


CommandHandler = Callable[[Command], Awaitable[Reply]]


class BotRouter:
    def __init__(
        self,
        *,
        db: Database,
        api: BotApi | None,
        admins: list[int],
        access_denied_cooldown_seconds: float,
        notifier: Notifier,
        channels: ChannelService,
        review: ReviewService,
        publisher: PublishService,
        deletions: DeletionService,
        stats: StatsService,
        clock: Clock,
        wake: WakeBus,
        article_review: ArticleReviewService | None = None,
        sources: SourceAdmin | None = None,
        intel: IntelAdmin | None = None,
        rap: RapAdmin | None = None,
        editorial: EditorialAdmin | None = None,
        routes: RouteAdmin | None = None,
        routing: RouteService | None = None,
    ) -> None:
        self._db = db
        # Phase 6: routed channels and their translated copies' cards
        self._routes = routes
        self._routing = routing
        # Phase 5: review levels, corrections and reports
        self._editorial = editorial
        # Phase 4: trends, timelines, releases and disses
        self._rap = rap
        # Phase 2: public sources and their articles
        self._article_review = article_review
        self._sources = sources
        # Phase 3: artists and events
        self._intel = intel
        self._api = api
        self._notifier = notifier
        self._channels = channels
        self._review = review
        self._publisher = publisher
        self._deletions = deletions
        self._stats = stats
        self._clock = clock
        self._wake = wake
        self.admin_check = AdminOnly(admins, api, access_denied_cooldown_seconds)
        self._middlewares: list[Middleware] = [PrivateChatOnly(), self.admin_check]
        self._commands: dict[str, CommandHandler] = {
            "start": self._help,
            "help": self._help,
            "status": self._status,
            "addsourcechannel": self._add_source,
            "removesourcechannel": self._remove_source,
            "sourceschannels": self._list_sources,
            "sourcechannels": self._list_sources,
            "testsourcechannel": self._test_source,
            "sourcesettings": self._source_settings,
            "setdestination": self._set_destination,
            "destination": self._destination,
            "removedestination": self._remove_destination,
            "pending": self._pending,
            "approve": self._approve,
            "reject": self._reject,
            "pause": self._pause,
            "resume": self._resume,
            "stats": self._stats_cmd,
            "test": self._test,
            "markdeleted": self._mark_deleted,
            "failed": self._failed,
            "post": self._post,
            "retry": self._retry,
            # ---- Phase 2: public sources (sites and RSS), terminology and switches
            "sources": self._public_sources,
            "addsource": self._add_public_source,
            "source": self._public_source,
            "removesource": self._remove_public_source,
            "fetch": self._fetch,
            "publish": self._publish,
            "terms": self._terms,
            "addterm": self._add_term,
            "removeterm": self._remove_term,
            "settings": self._settings,
            # ---- Phase 3: the artist registry and events (D-29 … D-35)
            "artists": self._artists,
            "artist": self._artist,
            "events": self._events,
            "event": self._event,
            # ---- Phase 4: rap intelligence (D-37 … D-41)
            "trending": self._trending,
            "timeline": self._timeline,
            "releases": self._releases,
            "release": self._release,
            "disses": self._disses,
            "beef": self._beef,
            # ---- Phase 5: review levels, corrections, reports (D-42 … D-46)
            "review": self._review_levels,
            "correct": self._correct,
            "corrections": self._corrections,
            "daily": self._daily,
            "weekly": self._weekly,
            "analytics": self._analytics,
            "sourcehealth": self._source_health,
            # ---- Phase 6: routed channels (D-47, D-48)
            "route": self._route,
            "routes": self._route_list,
        }

    @property
    def commands(self) -> list[str]:
        return list(self._commands)

    # ---------------------------------------------------------------- entry points
    async def on_message(self, msg: Message, update_id: int) -> str:
        return await run_chain(self._middlewares, Event.of_message(msg, update_id), self._message)

    async def on_callback(self, cq: CallbackQuery, update_id: int) -> str:
        return await run_chain(self._middlewares, Event.of_callback(cq, update_id), self._callback)

    async def _send(self, chat_id: int, reply: Reply) -> None:
        extra: dict[str, Any] = {}
        if reply.keyboard is not None:
            extra["reply_markup"] = reply.keyboard
        await self._notifier.reply(chat_id, reply.text, **extra)

    async def _message(self, event: Event) -> str:
        msg = event.message
        assert msg is not None
        assert event.chat_id is not None
        assert event.user_id is not None
        origin = msg.forward_origin
        if origin is not None and origin.type == "channel" and origin.chat is not None:
            chat = origin.chat
            name = f"@{chat.username}" if chat.username else (chat.title or "")
            await self._send(
                event.chat_id,
                Reply(
                    f"شناسهٔ کانال {esc(name)}: <code>{chat.id}</code>\n"
                    f"افزودن به‌عنوان منبع: <code>/addsourcechannel {chat.id}</code>"
                ),
            )
            return "forward_info"
        parsed = parse_command(msg.text or "")
        if parsed is None:
            await self._send(event.chat_id, Reply(texts.NOT_A_COMMAND))
            return "chat"
        name, args = parsed
        handler = self._commands.get(name)
        if handler is None:
            await self._send(event.chat_id, Reply(texts.UNKNOWN_COMMAND))
            return "unknown_command"
        command = Command(event.user_id, event.chat_id, args, event.update_id)
        try:
            reply = await handler(command)
        except ChannelError as exc:
            reply = Reply(f"❌ {exc}")
        except TelegramError as exc:
            reply = Reply(f"❌ خطای تلگرام: {esc(exc.description)}")
        await self._send(event.chat_id, reply)
        async with self._db.tx() as repos:
            await repos.logs.add("admin_command", self._clock.now(), command=name, by=event.user_id)
        return f"command:{name}"

    async def _callback(self, event: Event) -> str:
        cq = event.callback
        assert cq is not None
        assert event.user_id is not None
        data = cq.data or ""
        answer = ""
        reply: Reply | None = None
        edit_markup = False
        parts = data.split(":")
        try:
            if len(parts) == 3 and parts[0] in ("rv", "ed") and parts[1] in ("a", "r"):
                action = self._review.approve if parts[1] == "a" else self._review.reject
                text = await action(parts[2], event.user_id)
                reply = Reply(text)
                answer = visible_text(text)[:190]
                edit_markup = True
            elif len(parts) == 3 and parts[0] == "ar" and parts[1] in ("a", "r"):
                text = await self._article_button(parts[1], parts[2], event.user_id)
                reply = Reply(text)
                answer = visible_text(text)[:190]
                edit_markup = True
            elif len(parts) == 3 and parts[0] == "rc" and parts[1] in ("a", "r"):
                # Phase 6 (D-48): a translated copy for a routed channel
                if self._routing is None:
                    text = NOT_AVAILABLE
                else:
                    text = await self._routing.decide(parts[1], parts[2], event.user_id)
                reply = Reply(text)
                answer = visible_text(text)[:190]
                edit_markup = True
            elif len(parts) == 3 and parts[0] == "rn" and parts[1] in ("a", "r"):
                # D-53: an admin's note translated for a routed channel
                if self._routing is None:
                    text = NOT_AVAILABLE
                else:
                    text = await self._routing.decide_note(parts[1], parts[2], event.user_id)
                reply = Reply(text)
                answer = visible_text(text)[:190]
                edit_markup = True
            elif len(parts) == 3 and parts[0] == "ss" and parts[1].isdigit():
                reply = await self._channels.source_button(int(parts[1]), parts[2], event.user_id)
                answer = "ذخیره شد"
            elif len(parts) == 3 and parts[0] == "ds" and parts[1].isdigit():
                # Phase 2 (D-26): the button names its channel; Phase 1's "ds:<key>" is invalid
                reply = await self._channels.destination_button(
                    int(parts[1]), parts[2], event.user_id
                )
                answer = "ذخیره شد"
            else:
                answer = "این دکمه دیگر معتبر نیست."
        except ChannelError as exc:
            answer = visible_text(str(exc))[:190]
        await self._answer(cq.id, answer)
        if cq.message is not None and reply is not None:
            chat_id, message_id = cq.message.chat.id, cq.message.message_id
            if edit_markup:
                await self._safe("editMessageReplyMarkup", {
                    "chat_id": chat_id, "message_id": message_id,
                    "reply_markup": {"inline_keyboard": []},
                })  # fmt: skip
                await self._send(chat_id, reply)
            else:
                payload: dict[str, Any] = {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": reply.text,
                    "parse_mode": "HTML",
                    "link_preview_options": {"is_disabled": True},
                }
                if reply.keyboard is not None:
                    payload["reply_markup"] = reply.keyboard
                await self._safe("editMessageText", payload)
        return f"callback:{parts[0] if parts else '-'}"

    async def _answer(self, callback_id: str, text: str) -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text
        await self._safe("answerCallbackQuery", payload)

    async def _safe(self, method: str, payload: dict[str, Any]) -> None:
        if self._api is None:
            return
        try:
            await self._api.call(method, payload)
        except TelegramError as exc:
            if "not modified" not in exc.description.lower():
                log.warning("bot_call_failed", extra={"method": method, "error": exc.description})

    # ---------------------------------------------------------------- handlers
    async def _help(self, cmd: Command) -> Reply:
        return Reply(texts.HELP)

    async def _status(self, cmd: Command) -> Reply:
        return Reply(await self._stats.status_text(own_update=cmd.update_id))

    async def _stats_cmd(self, cmd: Command) -> Reply:
        return Reply(await self._stats.stats_text())

    async def _failed(self, cmd: Command) -> Reply:
        return Reply(await self._stats.failed_text())

    async def _post(self, cmd: Command) -> Reply:
        if not cmd.args:
            return Reply("شناسهٔ پست یا خبر را بنویسید: <code>/post 1a2b3c4d</code>")
        found = await self._target(cmd.args.split()[0])
        if isinstance(found, Article):
            return Reply(await self._stats.article_report(found.id))
        if isinstance(found, str) and self._article_review is not None:
            return Reply(found)
        return Reply(await self._stats.post_report(cmd.args.split()[0]))

    async def _target(self, raw: str) -> TelegramPost | Article | str | None:
        """The post or article an id names (Phase 2: both tables); None without Phase 2 (the
        Phase 1 lookup of posts answers then)."""
        if self._article_review is None:
            return None
        async with self._db.tx() as repos:
            return await resolve(repos, raw)

    async def _article_button(self, action: str, raw: str, admin_id: int) -> str:
        if self._article_review is None:
            return NOT_AVAILABLE
        try:
            article_id = uuid.UUID(hex=raw)
        except ValueError:
            return "این دکمه دیگر معتبر نیست."
        if action == "a":
            return await self._article_review.approve(article_id, admin_id)
        return await self._article_review.reject(article_id, admin_id)

    def _ref(self, cmd: Command) -> ChatRef | Reply:
        ref = chat_ref(cmd.args)
        return Reply(ref) if isinstance(ref, str) else ref

    def _ref_and_language(self, cmd: Command) -> tuple[ChatRef, str | None] | Reply:
        """``@channel [language]`` (D-26): the language is optional and must be configured."""
        parts = split_args(cmd.args, 3)
        ref = chat_ref(parts[0] if parts else "")
        if isinstance(ref, str):
            return Reply(ref)
        if len(parts) > 2:
            return Reply("فقط کانال و زبان را بنویسید، مثل <code>@channel ru</code>")
        if len(parts) == 1:
            return ref, None
        try:
            return ref, parse_language(parts[1], self._channels.languages.codes)
        except SettingError as exc:
            return Reply(f"❌ {esc(str(exc))}")

    async def _add_source(self, cmd: Command) -> Reply:
        parsed = self._ref_and_language(cmd)
        if isinstance(parsed, Reply):
            return parsed
        ref, language = parsed
        return await self._channels.add_source(ref, cmd.user_id, language)

    async def _remove_source(self, cmd: Command) -> Reply:
        ref = self._ref(cmd)
        if isinstance(ref, Reply):
            return ref
        return await self._channels.remove_source(ref, cmd.user_id)

    async def _list_sources(self, cmd: Command) -> Reply:
        return await self._channels.list_sources()

    async def _test_source(self, cmd: Command) -> Reply:
        ref = self._ref(cmd)
        return ref if isinstance(ref, Reply) else await self._channels.test_source(ref)

    async def _source_settings(self, cmd: Command) -> Reply:
        parts = split_args(cmd.args, 3)
        ref = chat_ref(parts[0] if parts else "")
        if isinstance(ref, str):
            return Reply(ref)
        key = parts[1].lower() if len(parts) > 1 else None
        value = parts[2] if len(parts) > 2 else None
        return await self._channels.source_settings(ref, key, value, cmd.user_id)

    async def _set_destination(self, cmd: Command) -> Reply:
        parsed = self._ref_and_language(cmd)
        if isinstance(parsed, Reply):
            return parsed
        ref, language = parsed
        return await self._channels.set_destination(ref, cmd.user_id, language)

    async def _remove_destination(self, cmd: Command) -> Reply:
        ref = self._ref(cmd)
        if isinstance(ref, Reply):
            return ref
        return await self._channels.remove_destination(ref, cmd.user_id)

    async def _destination(self, cmd: Command) -> Reply:
        """``/destination [ru | @channel] [key value]`` — Phase 1's ``/destination key value``
        still works while there is one destination (no setting key looks like a language)."""
        head = cmd.args.split(maxsplit=1)
        first, rest = (head[0], head[1] if len(head) > 1 else "") if head else ("", "")
        target: str | ChatRef | None = None
        args = cmd.args
        if first.lower() in self._channels.languages.codes:
            target, args = first.lower(), rest
        elif first.startswith(("@", "-100", "https://", "t.me/")):
            ref = chat_ref(first)
            if isinstance(ref, str):
                return Reply(ref)
            target, args = ref, rest
        parts = split_args(args, 2)
        key = parts[0].lower() if parts else None
        value = parts[1] if len(parts) > 1 else None
        return await self._channels.destination(target, key, value, cmd.user_id)

    async def _pending(self, cmd: Command) -> Reply:
        text = await self._review.pending_text()
        if self._article_review is None:
            return Reply(text)
        total, lines = await self._article_review.pending_lines(self._review.pending_limit)
        if not total:
            return Reply(text)
        block = "\n".join([f"<b>📰 خبرهای سایت‌ها منتظر تأیید: {total}</b>", *lines])
        if text.startswith("✅"):  # no channel post waits
            return Reply(f"{block}\n\nتأیید: /approve &lt;id&gt; · رد: /reject &lt;id&gt;")
        return Reply(f"{text}\n\n{block}")

    async def _decide(self, cmd: Command, action: str) -> Reply:
        """``/approve``, ``/reject``, ``/retry``: a channel post or an article (Phase 2)."""
        if not cmd.args:
            return Reply(
                f"شناسهٔ پست یا خبر را بنویسید: <code>/{action} 1a2b3c4d</code> (فهرست: /pending)"
            )
        raw = cmd.args.split()[0]
        found = await self._target(raw)
        if isinstance(found, str):
            return Reply(found)
        if isinstance(found, Article):
            assert self._article_review is not None
            article_action = {
                "approve": self._article_review.approve,
                "reject": self._article_review.reject,
                "retry": self._article_review.retry,
            }[action]
            return Reply(await article_action(found.id, cmd.user_id))
        post_action = {
            "approve": self._review.approve,
            "reject": self._review.reject,
            "retry": self._review.retry,
        }[action]
        return Reply(await post_action(found.id.hex if found else raw, cmd.user_id))

    async def _approve(self, cmd: Command) -> Reply:
        return await self._decide(cmd, "approve")

    async def _reject(self, cmd: Command) -> Reply:
        return await self._decide(cmd, "reject")

    async def _retry(self, cmd: Command) -> Reply:
        return await self._decide(cmd, "retry")

    async def _pause(self, cmd: Command) -> Reply:
        now = self._clock.now()
        async with self._db.tx() as repos:
            await repos.settings.set(PAUSED_KEY, True, now)
            await repos.settings.set(
                "publish.paused_by", {"by": cmd.user_id, "at": now.isoformat()}, now
            )
            await repos.logs.add("paused", now, by=cmd.user_id)
        return Reply(
            "⏸ انتشار متوقف شد. پست‌ها همچنان دریافت و پردازش می‌شوند و در صف می‌مانند. ادامه: /resume"
        )

    async def _resume(self, cmd: Command) -> Reply:
        now = self._clock.now()
        async with self._db.tx() as repos:
            await repos.settings.set(PAUSED_KEY, False, now)
            await repos.jobs.wake("publish", now)
            waiting = await repos.jobs.waiting_publish()
            await repos.logs.add("resumed", now, by=cmd.user_id)
        await self._wake.notify(WORK_TOPIC)
        return Reply(f"▶️ انتشار ادامه پیدا کرد. در صف: {waiting} پست.")

    async def _test(self, cmd: Command) -> Reply:
        """``/test [language]``: a test message in each channel's own language (D-26)."""
        language: str | None = None
        if cmd.args.strip():
            try:
                language = parse_language(cmd.args.split()[0], self._channels.languages.codes)
            except SettingError as exc:
                return Reply(f"❌ {esc(str(exc))}")
        results = await self._publisher.send_tests(f"{cmd.update_id}", language)
        if not results:
            if language is None:
                return Reply(self._test_text("no_destination"))
            return Reply(
                f"برای زبان {esc(self._channels.languages.describe(language))} کانال مقصدی "
                f"تعیین نشده. <code>/setdestination @channel {esc(language)}</code>"
            )
        if len(results) == 1:
            return Reply(self._test_text(results[0][1]))
        return Reply(
            "\n".join(f"{esc(label)}: {self._test_text(outcome)}" for label, outcome in results)
        )

    @staticmethod
    def _test_text(outcome: str) -> str:
        messages = {
            "sent": "✅ پیام آزمایشی در کانال مقصد منتشر شد.",
            "paused": "⏸ انتشار متوقف است؛ پیام آزمایشی فرستاده نشد. (/resume)",
            "no_destination": "هنوز کانال مقصدی تعیین نشده. /setdestination @channel",
            "no_bot_token": "توکن ربات تنظیم نشده است.",
            "uncertain": "⚠️ معلوم نیست پیام آزمایشی رسید یا نه (پاسخ تلگرام نرسید).",
            "busy": "⏳ تلگرام فعلاً اجازهٔ ارسال نمی‌دهد (محدودیت سرعت). کمی بعد دوباره /test.",
        }
        return messages.get(
            outcome,
            "❌ پیام آزمایشی فرستاده نشد. دسترسی ربات در مقصد را "
            "بررسی کنید (ادمین با اجازهٔ ارسال).",
        )

    async def _mark_deleted(self, cmd: Command) -> Reply:
        if not cmd.args:
            return Reply(
                "لینک پست حذف‌شده را بنویسید: <code>/markdeleted https://t.me/channel/123</code>"
            )
        return Reply(await self._deletions.mark_deleted(cmd.args.split()[0], cmd.user_id))

    # ---------------------------------------------------------------- Phase 2: public sources
    @staticmethod
    def _first(cmd: Command) -> str:
        words = cmd.args.split()
        return words[0] if words else ""

    async def _public_sources(self, cmd: Command) -> Reply:
        if self._sources is None:
            return Reply(NOT_AVAILABLE)
        return await self._sources.list_sources()

    async def _add_public_source(self, cmd: Command) -> Reply:
        if self._sources is None:
            return Reply(NOT_AVAILABLE)
        return await self._sources.add_source(cmd.args, cmd.user_id)

    async def _public_source(self, cmd: Command) -> Reply:
        """``/source <id> [key value]`` — the value may have spaces (a name, a pattern)."""
        if self._sources is None:
            return Reply(NOT_AVAILABLE)
        parts = split_args(cmd.args, 3)
        if not parts:
            return Reply("شمارهٔ منبع را بنویسید، مثل <code>/source 3</code> (فهرست: /sources)")
        key = parts[1].lower() if len(parts) > 1 else None
        value = parts[2] if len(parts) > 2 else None
        return await self._sources.source(parts[0], key, value, cmd.user_id)

    async def _remove_public_source(self, cmd: Command) -> Reply:
        if self._sources is None:
            return Reply(NOT_AVAILABLE)
        return await self._sources.remove(self._first(cmd), cmd.user_id)

    async def _fetch(self, cmd: Command) -> Reply:
        if self._sources is None:
            return Reply(NOT_AVAILABLE)
        return await self._sources.fetch_now(self._first(cmd), cmd.user_id)

    async def _publish(self, cmd: Command) -> Reply:
        if self._sources is None:
            return Reply(NOT_AVAILABLE)
        return await self._sources.publish_url(cmd.args, cmd.user_id)

    async def _terms(self, cmd: Command) -> Reply:
        if self._sources is None:
            return Reply(NOT_AVAILABLE)
        return await self._sources.terms_text(cmd.args)  # D-62: /terms [language]

    async def _add_term(self, cmd: Command) -> Reply:
        if self._sources is None:
            return Reply(NOT_AVAILABLE)
        return await self._sources.add_term(cmd.args, cmd.user_id)

    async def _remove_term(self, cmd: Command) -> Reply:
        if self._sources is None:
            return Reply(NOT_AVAILABLE)
        return await self._sources.remove_term(cmd.args, cmd.user_id)

    # ---------------------------------------------------------------- Phase 3
    async def _artists(self, cmd: Command) -> Reply:
        if self._intel is None:
            return Reply(NOT_AVAILABLE)
        return await self._intel.artists(cmd.args, cmd.user_id)

    async def _artist(self, cmd: Command) -> Reply:
        if self._intel is None:
            return Reply(NOT_AVAILABLE)
        return await self._intel.artist(cmd.args, cmd.user_id)

    async def _events(self, cmd: Command) -> Reply:
        if self._intel is None:
            return Reply(NOT_AVAILABLE)
        return await self._intel.events(cmd.args)

    async def _event(self, cmd: Command) -> Reply:
        if self._intel is None:
            return Reply(NOT_AVAILABLE)
        return await self._intel.event(cmd.args, cmd.user_id)

    # ---------------------------------------------------------------- Phase 4
    async def _trending(self, cmd: Command) -> Reply:
        if self._rap is None:
            return Reply(NOT_AVAILABLE)
        return await self._rap.trending(cmd.args)

    async def _timeline(self, cmd: Command) -> Reply:
        if self._rap is None:
            return Reply(NOT_AVAILABLE)
        return await self._rap.timeline(cmd.args)

    async def _releases(self, cmd: Command) -> Reply:
        if self._rap is None:
            return Reply(NOT_AVAILABLE)
        return await self._rap.releases(cmd.args)

    async def _release(self, cmd: Command) -> Reply:
        if self._rap is None:
            return Reply(NOT_AVAILABLE)
        return await self._rap.release(cmd.args, cmd.user_id)

    async def _disses(self, cmd: Command) -> Reply:
        if self._rap is None:
            return Reply(NOT_AVAILABLE)
        return await self._rap.disses(cmd.args)

    async def _beef(self, cmd: Command) -> Reply:
        if self._rap is None:
            return Reply(NOT_AVAILABLE)
        return await self._rap.beef(cmd.args)

    # ---------------------------------------------------------------- Phase 5
    async def _review_levels(self, cmd: Command) -> Reply:
        if self._editorial is None:
            return Reply(NOT_AVAILABLE)
        return await self._editorial.review(cmd.args, cmd.user_id)

    async def _correct(self, cmd: Command) -> Reply:
        if self._editorial is None:
            return Reply(NOT_AVAILABLE)
        return await self._editorial.correct(cmd.args, cmd.user_id)

    async def _corrections(self, cmd: Command) -> Reply:
        if self._editorial is None:
            return Reply(NOT_AVAILABLE)
        return await self._editorial.corrections()

    async def _daily(self, cmd: Command) -> Reply:
        if self._editorial is None:
            return Reply(NOT_AVAILABLE)
        return await self._editorial.daily(cmd.args)

    async def _weekly(self, cmd: Command) -> Reply:
        if self._editorial is None:
            return Reply(NOT_AVAILABLE)
        return await self._editorial.weekly(cmd.args)

    async def _analytics(self, cmd: Command) -> Reply:
        if self._editorial is None:
            return Reply(NOT_AVAILABLE)
        return await self._editorial.analytics(cmd.args)

    async def _source_health(self, cmd: Command) -> Reply:
        if self._editorial is None:
            return Reply(NOT_AVAILABLE)
        return await self._editorial.source_health()

    # ---------------------------------------------------------------- Phase 6
    async def _route(self, cmd: Command) -> Reply:
        if self._routes is None:
            return Reply(NOT_AVAILABLE)
        return await self._routes.route(cmd.args, cmd.user_id)

    async def _route_list(self, cmd: Command) -> Reply:
        if self._routes is None:
            return Reply(NOT_AVAILABLE)
        return await self._routes.listing()

    async def _settings(self, cmd: Command) -> Reply:
        if self._sources is None:
            return Reply(NOT_AVAILABLE)
        parts = cmd.args.lower().split()
        if len(parts) > 2:
            return Reply("مثل <code>/settings ai off</code> یا <code>/settings sources on</code>")
        what = parts[0] if parts else None
        value = parts[1] if len(parts) > 1 else None
        return await self._sources.settings(what, value, cmd.user_id)
