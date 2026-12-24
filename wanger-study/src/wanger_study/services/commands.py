"""The owner's panel in private chat: /panel and the commands behind it. Admins only; a stranger
gets no answer. Everything is read in the next run (services/inbox.py)."""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from wanger_study.config.models import AppConfig
from wanger_study.core.telegram.client import TelegramError
from wanger_study.core.telegram.types import CallbackQuery, Message
from wanger_study.core.telegram_html import esc, split_html
from wanger_study.core.text import to_persian_digits, truncate
from wanger_study.db.repositories import Repositories
from wanger_study.domain.admin_state import PAUSED_KEY
from wanger_study.domain.draft import Draft
from wanger_study.domain.editorial import reasons_fa
from wanger_study.domain.enums import ArticleStatus, PublishMode, ReviewAction
from wanger_study.services.ai_stage import daily_quota, used_today
from wanger_study.services.broadcast import BROADCAST_PREFIX, BroadcastService
from wanger_study.services.context import RunContext
from wanger_study.services.membership import MembershipService
from wanger_study.services.notices import NoticeService
from wanger_study.services.publish import Target
from wanger_study.services.review import ReviewService, answer_callback

PANEL_PREFIX = "pn"
PENDING_SHOWN = 10
HELP = """🤖 <b>Wanger Study Abroad — دستورهای مالک</b>

/panel — پنل دکمه‌ای
/status — وضعیت ربات و صف‌ها
/pending — خبرهای منتظر تصمیم
/show N — کارت خبر N
/approve N — تأیید خبر N
/publish N — تأیید و انتشار پیش از بقیه
/reject N — رد خبر N
/sources — وضعیت منابع
/calendar — ددلاین‌های پیش رو
/report — گزارش ۷ روز گذشته
/pause و /resume — توقف و ادامهٔ انتشار

<b>فقط مالک</b>
/users — آمار کاربران
/channels، /addchannel، /removechannel — عضویت اجباری
/broadcast — پیام همگانی (در پاسخ به پیامی که می‌خواهید فرستاده شود)

<b>بخش کاربران</b>: /search، /saved، /settings، /language، /privacy

بدون سرور همیشه‌روشن، پیام‌ها و دکمه‌ها در اجرای بعدی خوانده می‌شوند (تا حدود ۳۰ دقیقه)."""
STATUS_FA = {
    "ai_pending": "منتظر متن فارسی",
    "held": "منتظر تصمیم شما",
    "queued": "در صف انتشار",
    "published": "منتشرشده",
    "previewed": "پیش‌نمایش آزمایشی",
    "rejected": "ردشده",
    "expired": "منقضی",
    "failed": "ناموفق",
    "uncertain": "ارسال نامعلوم",
}
MODE_FA = {
    PublishMode.DRY_RUN: "آزمایشی (چیزی فرستاده نمی‌شود)",
    PublishMode.TEST: "کانال تست",
    PublishMode.MAIN: "کانال اصلی",
}
PANEL = (
    (("📊 وضعیت", "status"), ("🧐 منتظر تصمیم", "pending")),
    (("📡 منابع", "sources"), ("❓ راهنما", "help")),
    (("⏸ توقف انتشار", "pause"), ("▶️ ادامه", "resume")),
)

Handler = Callable[[Repositories, RunContext, int, str], Awaitable[str]]


def fa(n: int) -> str:
    return to_persian_digits(str(n))


class CommandService:
    def __init__(
        self,
        config: AppConfig,
        review: ReviewService,
        target: Target,
        notices: NoticeService,
        members: MembershipService,
        broadcasts: BroadcastService,
        *,
        ai_active: bool,
    ) -> None:
        self._cfg = config
        self._review = review
        self._target = target
        self._notices = notices
        self._members = members
        self._broadcasts = broadcasts
        self._ai_active = ai_active
        self._panel: dict[str, Handler] = {
            "help": self._help,
            "status": self._status,
            "pending": self._pending,
            "sources": self._sources,
            "calendar": self._calendar,
            "report": self._report,
            "pause": self._pause,
            "resume": self._resume,
        }
        self._commands: dict[str, Handler] = {
            **self._panel,
            "start": self._help,
            "panel": self._help,
            "show": self._show,
            "approve": self._decision(ReviewAction.APPROVE),
            "publish": self._decision(ReviewAction.PUBLISH),
            "reject": self._decision(ReviewAction.REJECT),
        }
        #: only the owner, not the other admins
        self._owner: dict[str, Handler] = {
            "channels": self._channels,
            "addchannel": self._add_channel,
            "removechannel": self._remove_channel,
            "users": self._people,
        }

    @staticmethod
    def _command_of(message: Message) -> str:
        text = message.body.strip()
        return text[1:].partition(" ")[0].split("@", 1)[0].lower() if text.startswith("/") else ""

    def knows(self, message: Message) -> bool:
        """Anything else an admin writes goes to the part for users."""
        command = self._command_of(message)
        return command in self._commands or command in self._owner or command == "broadcast"

    async def handle(self, repos: Repositories, ctx: RunContext, message: Message) -> str:
        sender = message.from_user.id if message.from_user else None
        if message.chat.type != "private":
            return "ignored:not_private"
        if sender is None or sender not in ctx.admin_ids:
            return "ignored:not_admin"
        text = message.body.strip()
        rest = text.partition(" ")[2]
        command = self._command_of(message)
        owner_only = command in self._owner or command == "broadcast"
        if owner_only and sender != ctx.owner_id:
            await self._reply(ctx, sender, "این دستور فقط برای مالک است.")
            return "ignored:not_owner"
        if command == "broadcast":
            answer, keyboard = await self._broadcasts.draft(repos, ctx, message)
            await self._reply(ctx, sender, answer, keyboard=keyboard)
            return "command:broadcast"
        handler = self._commands.get(command) or self._owner.get(command)
        if handler is None:
            await self._reply(ctx, sender, "دستور ناشناخته. /help")
            return "command:unknown"
        answer = await handler(repos, ctx, sender, rest.strip())
        await self._reply(ctx, sender, answer, panel=command in ("start", "help", "panel"))
        return f"command:{command}"

    async def on_callback(self, repos: Repositories, ctx: RunContext, query: CallbackQuery) -> str:
        if query.from_user.id not in ctx.admin_ids:
            return "ignored:not_admin"
        await answer_callback(ctx, query.id, "")
        prefix, _, value = (query.data or "").partition(":")
        if prefix == BROADCAST_PREFIX:
            if query.from_user.id != ctx.owner_id:
                return "ignored:not_owner"
            answer = await self._broadcasts.on_callback(repos, ctx, query.data or "")
            await self._reply(ctx, query.from_user.id, answer)
            return "command:broadcast"
        handler = self._panel.get(value)
        if prefix != PANEL_PREFIX or handler is None:
            return "ignored:callback"
        sender = query.from_user.id
        await self._reply(ctx, sender, await handler(repos, ctx, sender, ""))
        return f"command:{value}"

    async def _reply(
        self,
        ctx: RunContext,
        chat_id: int,
        html_text: str,
        *,
        panel: bool = False,
        keyboard: list[list[dict[str, Any]]] | None = None,
    ) -> None:
        if not html_text or ctx.bot is None or ctx.dry_run:
            return
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": split_html(html_text, 4000)[0],
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if keyboard:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        if panel:
            payload["reply_markup"] = {
                "inline_keyboard": [
                    [{"text": t, "callback_data": f"{PANEL_PREFIX}:{d}"} for t, d in row]
                    for row in PANEL
                ]
            }
        with contextlib.suppress(TelegramError):  # the command itself is done
            await ctx.bot.call("sendMessage", payload)

    # ---------------------------------------------------------------- commands
    async def _help(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        return HELP

    async def _status(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        counts = await repos.articles.status_counts()
        paused = await repos.settings.get(PAUSED_KEY) is True
        ai = self._cfg.pipeline.ai
        used, quota = await used_today(repos, ai, ctx.now()), await daily_quota(repos, ai)
        return "\n".join(
            [
                "📊 <b>وضعیت Wanger Study Abroad</b>",
                f"انتشار: {MODE_FA[self._target.mode]}" + (" — ⏸ متوقف" if paused else ""),
                f"AI امروز: {fa(used)} از {fa(quota)} درخواست"
                if self._ai_active
                else "AI: خاموش (پست‌ها به زبان منبع‌اند)",
                *(f"{name}: {fa(counts[s])}" for s, name in STATUS_FA.items() if counts.get(s)),
            ]
        )

    async def _pending(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        waiting = await repos.articles.recent([ArticleStatus.HELD], PENDING_SHOWN)
        if not waiting:
            return "خبری منتظر تصمیم نیست."
        lines = ["🧐 <b>منتظر تصمیم شما</b> (تازه‌ترها اول)"]
        for article in waiting:
            summary = await repos.summaries.get(article.summary_id)
            title = (
                Draft.model_validate(summary.draft).title.text
                if summary
                else article.title_original
            )
            why = "، ".join(reasons_fa(article.status_reason, self._cfg))
            lines.append(
                f"#{fa(article.id)} {esc(truncate(title, 90))}\n"
                f"   {esc(truncate(why, 140))}\n   /show {article.id}"
            )
        return "\n".join(lines)

    @staticmethod
    def _number(args: str) -> int | None:
        first = args.split()[0].lstrip("#") if args.split() else ""
        return int(first) if first.isdecimal() and len(first) < 15 else None

    async def _show(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        number = self._number(args)
        article = await repos.articles.get(number) if number is not None else None
        if article is None:
            return "شمارهٔ خبر لازم است: /show N"
        if article.status != ArticleStatus.HELD.value:
            state = STATUS_FA.get(article.status, article.status)
            return f"این خبر منتظر تصمیم نیست (وضعیت: {esc(state)})."
        await self._review.send_card(repos, ctx, article, [sender])
        return ""

    def _decision(self, action: ReviewAction) -> Handler:
        async def run(repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
            number = self._number(args)
            if number is None:
                return f"شمارهٔ خبر لازم است: /{action.value} N"
            return await self._review.decide(repos, ctx, number, action, sender)

        return run

    async def _calendar(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        text = await self._notices.current_calendar(repos, self._target, ctx.now())
        return text or "ددلاین بازی در کانال نیست."

    async def _report(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        return await self._notices.owner_week(repos, ctx.now())

    async def _channels(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        return await self._members.show(repos, ctx)

    async def _add_channel(
        self, repos: Repositories, ctx: RunContext, sender: int, args: str
    ) -> str:
        return await self._members.add(repos, ctx, args)

    async def _remove_channel(
        self, repos: Repositories, ctx: RunContext, sender: int, args: str
    ) -> str:
        return await self._members.remove(repos, args)

    async def _people(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        everyone, active, saved = await repos.users.stats(ctx.now() - timedelta(days=7))
        return (
            f"👥 کاربران: {fa(everyone)}\nفعال در ۷ روز گذشته: {fa(active)}\n"
            f"فرصت‌های ذخیره‌شده: {fa(saved)}"
        )

    async def _pause(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        await self._switch(repos, ctx, paused=True)
        return "⏸ انتشار متوقف شد. جمع‌آوری و کارت‌ها ادامه دارند. ادامه: /resume"

    async def _resume(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        await self._switch(repos, ctx, paused=False)
        return "▶️ انتشار ادامه دارد. فرصت‌هایی که منقضی شده‌اند منتشر نمی‌شوند."

    async def _switch(self, repos: Repositories, ctx: RunContext, *, paused: bool) -> None:
        await repos.settings.set(PAUSED_KEY, paused, ctx.now())
        await ctx.event(repos, "info", "publishing_paused", paused=paused)
        await repos.commit()

    async def _sources(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        health = await repos.sources.all_health()
        lines = ["📡 <b>منابع فعال</b>"]
        for source in self._cfg.active_sources:
            row = health.get(source.id)
            if row is None or row.last_attempt_at is None:
                mark, note = "▫️", "هنوز خوانده نشده"
            elif row.robots_allowed is False:
                mark, note = "🔴", "robots.txt اجازه نمی‌دهد"
            elif row.consecutive_failures:
                mark, note = "🔴", f"{fa(row.consecutive_failures)} خطای پیاپی"
            else:
                mark, note = "🟢", "سالم"
            lines.append(f"{mark} {esc(source.name)} — {note}")
        lines.append("\nروشن/خاموش کردن: فایل config/sources.yaml")
        return "\n".join(lines)
