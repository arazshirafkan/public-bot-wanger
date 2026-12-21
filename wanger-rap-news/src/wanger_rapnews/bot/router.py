"""Admin commands and buttons (spec §8). Every private message and button press goes through
the middleware chain (private chat → admin check) before a handler runs."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from wanger_rapnews.bot import texts
from wanger_rapnews.bot.channels import ChannelError, ChannelService, Reply
from wanger_rapnews.bot.middlewares import (
    AdminOnly,
    Event,
    Middleware,
    PrivateChatOnly,
    run_chain,
)
from wanger_rapnews.bot.notify import Notifier
from wanger_rapnews.bot.parsing import chat_ref, parse_command, split_args
from wanger_rapnews.core.chatref import ChatRef
from wanger_rapnews.core.telegram_client import TelegramError
from wanger_rapnews.core.telegram_html import esc
from wanger_rapnews.core.telegram_types import CallbackQuery, Message
from wanger_rapnews.observability.metrics import StatsService
from wanger_rapnews.ports import WORK_TOPIC, BotApi, Clock, WakeBus
from wanger_rapnews.processing.deletions import DeletionService
from wanger_rapnews.processing.review import ReviewService
from wanger_rapnews.publishing.fit import visible_text
from wanger_rapnews.publishing.publisher import PAUSED_KEY, PublishService
from wanger_rapnews.storage.db import Database

log = logging.getLogger("wanger_rapnews.bot")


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
    ) -> None:
        self._db = db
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
            elif len(parts) == 3 and parts[0] == "ss" and parts[1].isdigit():
                reply = await self._channels.source_button(int(parts[1]), parts[2], event.user_id)
                answer = "ذخیره شد"
            elif len(parts) == 2 and parts[0] == "ds":
                reply = await self._channels.destination_button(parts[1], event.user_id)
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
        return Reply(await self._stats.status_text())

    async def _stats_cmd(self, cmd: Command) -> Reply:
        return Reply(await self._stats.stats_text())

    async def _failed(self, cmd: Command) -> Reply:
        return Reply(await self._stats.failed_text())

    async def _post(self, cmd: Command) -> Reply:
        if not cmd.args:
            return Reply("شناسهٔ پست را بنویسید: <code>/post 1a2b3c4d</code>")
        return Reply(await self._stats.post_report(cmd.args.split()[0]))

    def _ref(self, cmd: Command) -> ChatRef | Reply:
        ref = chat_ref(cmd.args)
        return Reply(ref) if isinstance(ref, str) else ref

    async def _add_source(self, cmd: Command) -> Reply:
        ref = self._ref(cmd)
        return ref if isinstance(ref, Reply) else await self._channels.add_source(ref, cmd.user_id)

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
        ref = self._ref(cmd)
        if isinstance(ref, Reply):
            return ref
        return await self._channels.set_destination(ref, cmd.user_id)

    async def _destination(self, cmd: Command) -> Reply:
        parts = split_args(cmd.args, 2)
        key = parts[0].lower() if parts else None
        value = parts[1] if len(parts) > 1 else None
        return await self._channels.destination(key, value, cmd.user_id)

    async def _pending(self, cmd: Command) -> Reply:
        return Reply(await self._review.pending_text())

    async def _approve(self, cmd: Command) -> Reply:
        if not cmd.args:
            return Reply("شناسهٔ پست را بنویسید: <code>/approve 1a2b3c4d</code>")
        return Reply(await self._review.approve(cmd.args.split()[0], cmd.user_id))

    async def _reject(self, cmd: Command) -> Reply:
        if not cmd.args:
            return Reply("شناسهٔ پست را بنویسید: <code>/reject 1a2b3c4d</code>")
        return Reply(await self._review.reject(cmd.args.split()[0], cmd.user_id))

    async def _retry(self, cmd: Command) -> Reply:
        if not cmd.args:
            return Reply("شناسهٔ پست را بنویسید: <code>/retry 1a2b3c4d</code>")
        return Reply(await self._review.retry(cmd.args.split()[0], cmd.user_id))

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
        outcome = await self._publisher.send_test(f"{cmd.update_id}")
        messages = {
            "sent": "✅ پیام آزمایشی در کانال مقصد منتشر شد.",
            "paused": "⏸ انتشار متوقف است؛ پیام آزمایشی فرستاده نشد. (/resume)",
            "no_destination": "هنوز کانال مقصدی تعیین نشده. /setdestination @channel",
            "no_bot_token": "توکن ربات تنظیم نشده است.",
            "uncertain": "⚠️ معلوم نیست پیام آزمایشی رسید یا نه (پاسخ تلگرام نرسید).",
            "busy": "⏳ تلگرام فعلاً اجازهٔ ارسال نمی‌دهد (محدودیت سرعت). کمی بعد دوباره /test.",
        }
        return Reply(
            messages.get(
                outcome,
                "❌ پیام آزمایشی فرستاده نشد. دسترسی ربات در مقصد را "
                "بررسی کنید (ادمین با اجازهٔ ارسال).",
            )
        )

    async def _mark_deleted(self, cmd: Command) -> Reply:
        if not cmd.args:
            return Reply(
                "لینک پست حذف‌شده را بنویسید: <code>/markdeleted https://t.me/channel/123</code>"
            )
        return Reply(await self._deletions.mark_deleted(cmd.args.split()[0], cmd.user_id))
