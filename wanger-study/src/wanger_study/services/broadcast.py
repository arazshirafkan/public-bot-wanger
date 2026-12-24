"""A message of the owner to every user of the bot: draft → confirm → send, resumable.

The recipients are fixed when the owner confirms. Each one is claimed before the copy is made, so a
crash or an unknown outcome costs one person a message, never two people the same one twice.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from wanger_study.config.models import AppConfig
from wanger_study.core.telegram.client import (
    TelegramError,
    TelegramNotSent,
    TelegramRateLimited,
    TelegramUncertain,
)
from wanger_study.core.telegram.types import Message
from wanger_study.core.text import to_persian_digits
from wanger_study.db.repositories import Repositories
from wanger_study.db.tables import Broadcast
from wanger_study.domain.enums import BroadcastStatus, DeliveryStatus
from wanger_study.services.context import RunContext

BROADCAST_PREFIX = "bc"
USAGE = (
    "پیام همگانی: متن یا عکس را همین‌جا بفرستید، بعد روی آن <b>Reply</b> کنید و بنویسید /broadcast\n"
    "پیش از ارسال یک بار تأیید می‌خواهد."
)


def fa(n: int) -> str:
    return to_persian_digits(str(n))


class BroadcastService:
    def __init__(self, config: AppConfig, sleep: Callable[[float], Awaitable[None]]) -> None:
        self._cfg = config.pipeline.broadcast
        self._claim_ttl = timedelta(minutes=config.pipeline.publish.claim_ttl_minutes)
        self._sleep = sleep

    # ---------------------------------------------------------------- the owner
    async def draft(
        self, repos: Repositories, ctx: RunContext, message: Message
    ) -> tuple[str, list[list[dict[str, Any]]]]:
        original = message.reply_to_message
        if original is None:
            return USAGE, []
        people = await repos.users.count()
        if not people:
            return "هنوز کاربری نیست.", []
        row = await repos.broadcasts.add(
            Broadcast(
                from_chat=message.chat.id,
                message_id=original.message_id,
                status=BroadcastStatus.DRAFT.value,
                created_at=ctx.now(),
            )
        )
        await repos.commit()
        keyboard = [
            [
                {"text": "📣 بفرست", "callback_data": f"{BROADCAST_PREFIX}:go:{row.id}"},
                {"text": "❌ لغو", "callback_data": f"{BROADCAST_PREFIX}:no:{row.id}"},
            ]
        ]
        return f"این پیام برای {fa(people)} کاربر فرستاده شود؟", keyboard

    async def on_callback(self, repos: Repositories, ctx: RunContext, data: str) -> str:
        _, action, number = [*data.split(":"), "", ""][:3]
        row = await repos.broadcasts.get(int(number)) if number.isdecimal() else None
        if row is None:
            return "این پیام پیدا نشد."
        status = BroadcastStatus(row.status)
        if action == "no" and status in (BroadcastStatus.DRAFT, BroadcastStatus.SENDING):
            row.status = BroadcastStatus.CANCELLED.value
            row.finished_at = ctx.now()
            await repos.commit()
            return "لغو شد."
        if action != "go" or status is not BroadcastStatus.DRAFT:
            return "تصمیم این پیام قبلاً گرفته شده است."
        people = await repos.broadcasts.start(row, ctx.now())
        await repos.commit()
        return f"ارسال به {fa(people)} کاربر آغاز شد. پایانش را خبر می‌دهم. توقف: دکمهٔ «لغو»."

    # ---------------------------------------------------------------- the sending
    async def run(self, repos: Repositories, ctx: RunContext) -> dict[str, int]:
        if ctx.bot is None or ctx.dry_run:
            return {}
        counts = {"sent": 0, "failed": 0}
        await repos.broadcasts.expire_claims(ctx.now() - self._claim_ttl)
        await repos.commit()
        for row in await repos.broadcasts.sending():
            while sum(counts.values()) < self._cfg.max_per_run:
                await repos.session.refresh(row)
                if row.status != BroadcastStatus.SENDING.value:  # cancelled meanwhile
                    break
                user_id = await repos.broadcasts.claim(row.id, ctx.now())
                await repos.commit()
                if user_id is None:
                    await self._finish(repos, ctx, row)
                    break
                if not await self._deliver(repos, ctx, row, user_id, counts):
                    return counts
                await self._sleep(1 / self._cfg.per_second)
        return counts

    async def _deliver(
        self,
        repos: Repositories,
        ctx: RunContext,
        row: Broadcast,
        user_id: int,
        counts: dict[str, int],
    ) -> bool:
        """False: Telegram asks us to wait; this person is next again at the next run."""
        assert ctx.bot is not None
        payload = {
            "chat_id": user_id,
            "from_chat_id": row.from_chat,
            "message_id": row.message_id,
        }
        status = DeliveryStatus.SENT
        try:
            await ctx.bot.call("copyMessage", payload)
        except TelegramRateLimited:
            await repos.broadcasts.record(row.id, user_id, DeliveryStatus.PENDING)
            await repos.commit()
            return False
        except TelegramUncertain:
            status = DeliveryStatus.UNCERTAIN
        except TelegramNotSent as exc:
            status = DeliveryStatus.FAILED
            if exc.code == 403:
                await repos.users.block(user_id, ctx.now())
        await repos.broadcasts.record(row.id, user_id, status)
        await repos.commit()
        counts["sent" if status is DeliveryStatus.SENT else "failed"] += 1
        return True

    async def _finish(self, repos: Repositories, ctx: RunContext, row: Broadcast) -> None:
        row.status = BroadcastStatus.DONE.value
        row.finished_at = ctx.now()
        counts = await repos.broadcasts.counts(row.id)
        await repos.commit()
        sent = counts.get(DeliveryStatus.SENT.value, 0)
        text = f"📣 پیام همگانی تمام شد: {fa(sent)} رسید، {fa(sum(counts.values()) - sent)} نرسید."
        if ctx.bot is not None and ctx.owner_id is not None:
            try:
                await ctx.bot.call("sendMessage", {"chat_id": ctx.owner_id, "text": text})
            except TelegramError:
                await ctx.event(repos, "warning", "broadcast_report_not_sent")
                await repos.commit()
