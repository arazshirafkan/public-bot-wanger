"""Admin commands in the bot's private chat (spec C10, the Phase 2 minimum).

Only numeric ids from WANGER_SPORTS_OWNER_ID / WANGER_SPORTS_ADMIN_IDS are answered (spec A4);
anyone else is ignored without a reply. Commands are read on the next run (getUpdates, ADR-013).

/start /help · /status · /pending · /approve N · /publish N · /reject N · /names · /name ID [نام]
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any

from wanger_sports.adapters.telegram.client import TelegramError
from wanger_sports.adapters.telegram.types import Message
from wanger_sports.config.models import AppConfig
from wanger_sports.db.repositories import Repositories
from wanger_sports.domain.editorial import reason_fa
from wanger_sports.domain.enums import ArticleStatus, ReviewAction
from wanger_sports.domain.text import to_persian_digits, truncate
from wanger_sports.formatting.telegram_html import esc
from wanger_sports.services.ai_stage import daily_quota, quota_day_start
from wanger_sports.services.context import RunContext
from wanger_sports.services.review import ReviewService

log = logging.getLogger("wanger_sports.commands")

HELP = """🤖 <b>Wanger Sports — دستورهای ادمین</b>

/status — وضعیت ربات و صف‌ها
/pending — خبرهای منتظر تصمیم
/approve N — تأیید خبر N (در صف انتشار)
/publish N — انتشار فوری خبر N
/reject N — رد خبر N
/names — نام‌های تأییدنشدهٔ واژه‌نامه
/name ID — تأیید املای نام شمارهٔ ID
/name ID املای درست — تأیید با املای تازه

دستورها و دکمه‌ها در اجرای بعدی ربات (چند دقیقه) خوانده می‌شوند."""

STATUS_FA = {
    "new": "تازه",
    "ai_pending": "منتظر AI",
    "pending_review": "منتظر بررسی",
    "held": "نگه‌داشته",
    "queued": "در صف انتشار",
    "published": "منتشرشده",
    "previewed": "پیش‌نمایش",
    "rejected": "ردشده",
    "expired": "منقضی",
    "duplicate": "تکراری",
    "failed": "ناموفق",
    "uncertain": "نامعلوم",
    "skipped": "کنارگذاشته",
}


def fa(n: int | str) -> str:
    return to_persian_digits(str(n))


class CommandService:
    def __init__(self, config: AppConfig, review: ReviewService) -> None:
        self._cfg = config
        self._review = review

    async def handle(self, repos: Repositories, ctx: RunContext, message: Message) -> str:
        sender = message.from_user.id if message.from_user else None
        if message.chat.type != "private":
            return "ignored:not_private"
        if sender is None or sender not in ctx.admin_ids:
            return "ignored:not_admin"  # spec A4: no answer to strangers
        text = message.body.strip()
        if not text.startswith("/"):
            return "ignored:text"
        head, _, rest = text.partition(" ")
        command = head[1:].split("@", 1)[0].lower()
        args = rest.strip()
        handler = {
            "start": self._help,
            "help": self._help,
            "status": self._status,
            "pending": self._pending,
            "approve": self._decision(ReviewAction.APPROVE),
            "publish": self._decision(ReviewAction.PUBLISH),
            "reject": self._decision(ReviewAction.REJECT),
            "names": self._names,
            "name": self._name,
        }.get(command)
        if handler is None:
            await self.reply(ctx, message.chat.id, "دستور ناشناخته. /help")
            return "command:unknown"
        answer = await handler(repos, ctx, sender, args)
        await self.reply(ctx, message.chat.id, answer)
        return f"command:{command}"

    async def reply(self, ctx: RunContext, chat_id: int, html_text: str) -> None:
        if ctx.dry_run or ctx.bot is None:
            ctx.out(f"--- [reply to {chat_id}] ---\n{html_text}\n")
            return
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": html_text[:4000],
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        with contextlib.suppress(TelegramError):
            await ctx.bot.call("sendMessage", payload)

    # ---------------------------------------------------------------- commands
    async def _help(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        return HELP

    async def _status(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        counts = await repos.articles.status_counts()
        ai = self._cfg.pipeline.ai
        used = await repos.ai_runs.count_since(quota_day_start(ctx.now(), ai.quota_reset_timezone))
        quota = await daily_quota(repos, ai)
        lines = [
            "📊 <b>وضعیت Wanger Sports</b>",
            f"AI امروز: {fa(used)} از {fa(quota)} درخواست",
        ]
        for status in (
            "ai_pending",
            "pending_review",
            "held",
            "queued",
            "published",
            "rejected",
            "expired",
        ):
            if counts.get(status):
                lines.append(f"{STATUS_FA.get(status, status)}: {fa(counts[status])}")
        return "\n".join(lines)

    async def _pending(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        waiting = await repos.reviews.waiting(
            [ArticleStatus.PENDING_REVIEW, ArticleStatus.HELD], 10
        )
        if not waiting:
            return "خبری منتظر تصمیم نیست."
        lines = ["🧐 <b>منتظر تصمیم</b>"]
        for article in waiting:
            summary = await repos.summaries.get(article.summary_id)
            title = summary.title if summary else article.title_original
            lines.append(
                f"#{fa(article.id)} · {esc(truncate(title, 90))}\n"
                f"   {esc(reason_fa(article.review_reason))}"
            )
        lines.append("\n/approve N · /publish N · /reject N")
        return "\n".join(lines)

    def _decision(self, action: ReviewAction) -> Any:
        async def run(repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
            try:
                article_id = int(args.split()[0].lstrip("#"))
            except (IndexError, ValueError):
                return f"شمارهٔ خبر لازم است: /{action.value} N"
            return await self._review.decide(repos, ctx, article_id, action, sender)

        return run

    async def _names(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        rows = await repos.glossary.unverified(15)
        if not rows:
            return "همهٔ نام‌ها تأیید شده‌اند."
        lines = ["🔤 <b>نام‌های تأییدنشده</b> (پرتکرارها اول)"]
        for row in rows:
            lines.append(
                f"{fa(row.id)}. {esc(row.original_name)} → {esc(row.name_fa)}"
                f" ({fa(row.seen_count)} بار)"
            )
        lines.append("\nتأیید: /name ID — یا با املای درست: /name ID نام‌فارسی")
        return "\n".join(lines)

    async def _name(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        parts = args.split(maxsplit=1)
        try:
            entry_id = int(parts[0])
        except (IndexError, ValueError):
            return "شمارهٔ نام لازم است: /name ID [املای درست]"
        row = await repos.glossary.get(entry_id)
        if row is None:
            return "نامی با این شماره نیست."
        new_fa = parts[1].strip()[:200] if len(parts) > 1 else None
        await repos.glossary.verify(row, sender, ctx.now(), new_fa)
        await repos.commit()
        return f"✅ تأیید شد: {esc(row.original_name)} → {esc(row.name_fa)}"
