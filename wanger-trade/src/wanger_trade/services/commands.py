"""Admin commands in the bot's private chat.

Only numeric ids from WANGER_TRADE_OWNER_ID / WANGER_TRADE_ADMIN_IDS are answered; anyone else is
ignored without a reply. Commands and buttons are read on the next run (getUpdates).

/start /help · /panel · /status · /pending · /approve N · /publish N · /reject N · /story N ·
/names · /name ID [نام] · /markets · /asset SYMBOL · /sources · /channels · /calendar ·
/pause · /resume
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Mapping
from typing import Any

from wanger_trade.adapters.telegram.client import TelegramError
from wanger_trade.adapters.telegram.types import CallbackQuery, Message
from wanger_trade.config.models import AppConfig
from wanger_trade.db.repositories import Repositories
from wanger_trade.domain.admin_state import MARKETS_OFF_KEY, PAUSED_KEY, AdminState
from wanger_trade.domain.chatref import ChatRef
from wanger_trade.domain.editorial import reason_fa
from wanger_trade.domain.enums import ArticleStatus, PublishMode, ReviewAction
from wanger_trade.domain.stories import CLAIM_FA
from wanger_trade.domain.text import to_persian_digits, truncate
from wanger_trade.domain.translation import reason_fa as reason_of
from wanger_trade.formatting.post import contradiction_lines
from wanger_trade.formatting.telegram_html import esc, split_html
from wanger_trade.services.ai_stage import daily_quota, quota_day_start
from wanger_trade.services.calendar import CalendarService
from wanger_trade.services.context import RunContext
from wanger_trade.services.market_data import MarketDataService
from wanger_trade.services.publish import Target
from wanger_trade.services.review import ReviewService

log = logging.getLogger("wanger_trade.commands")

MARKET_PREFIX = "mk"
PANEL_PREFIX = "pn"
#: /asset looks this far back and shows at most this many
ASSET_SCAN, ASSET_SHOWN = 500, 8

HELP = """🤖 <b>Wanger Trade News — دستورهای ادمین</b>

/panel — پنل دکمه‌ای
/status — وضعیت ربات و صف‌ها
/pending — خبرهای منتظر تصمیم
/approve N — تأیید خبر N (در صف انتشار)
/publish N — انتشار فوری خبر N
/reject N — رد خبر N
/story N — منبع‌ها، اختلاف‌ها و ادعاهای ماجرای خبر N
/markets — روشن/خاموش کردن هر بازار
/asset نماد — تازه‌ترین خبرهای یک دارایی و نرخ آن، مثل /asset BTC یا /asset EUR/USD
/names — نام‌های تأییدنشدهٔ واژه‌نامه
/name ID — تأیید املای نام شمارهٔ ID
/name ID املای درست — تأیید با املای تازه
/sources — وضعیت منبع‌ها
/pause و /resume — توقف و ادامهٔ انتشار
/calendar — رویدادهای اقتصادی امروز
/channels — کانال‌های جدا و زبان‌ها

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
    "merged": "ادغام‌شده",
    "failed": "ناموفق",
    "uncertain": "نامعلوم",
    "skipped": "کنارگذاشته",
}


STORY_SHOWN = 8
ROLE_FA = {
    "lead": "خبر اصلی",
    "support": "گزارش هم‌خوان",
    "update": "به‌روزرسانی",
    "contradiction": "گزارش متفاوت",
    "rejected": "ردشده",
}
MODE_FA = {
    PublishMode.DRY_RUN: "آزمایشی (چیزی فرستاده نمی‌شود)",
    PublishMode.TEST: "کانال تست",
    PublishMode.MAIN: "کانال اصلی",
}
PANEL_KEYBOARD: dict[str, Any] = {
    "inline_keyboard": [
        [{"text": text, "callback_data": f"{PANEL_PREFIX}:{data}"} for text, data in row]
        for row in (
            (("📊 وضعیت", "status"), ("🧐 منتظر تصمیم", "pending")),
            (("🏷 بازارها", "markets"), ("📡 منبع‌ها", "sources")),
            (("🔤 نام‌ها", "names"),),
            (("⏸ توقف انتشار", "pause"), ("▶️ ادامه", "resume")),
        )
    ]
}


async def admin_state(repos: Repositories) -> AdminState:
    return AdminState.of(
        await repos.settings.get(PAUSED_KEY), await repos.settings.get(MARKETS_OFF_KEY)
    )


def fa(n: int | str) -> str:
    return to_persian_digits(str(n))


class CommandService:
    def __init__(
        self,
        config: AppConfig,
        review: ReviewService,
        target: Target,
        calendar: CalendarService,
        market_data: MarketDataService,
        edition_chats: Mapping[str, ChatRef],
    ) -> None:
        self._events = calendar
        self._market_data = market_data
        self._chats = edition_chats
        self._cfg = config
        self._target = target
        self._review = review

    async def handle(self, repos: Repositories, ctx: RunContext, message: Message) -> str:
        sender = message.from_user.id if message.from_user else None
        if message.chat.type != "private":
            return "ignored:not_private"
        if sender is None or sender not in ctx.admin_ids:
            return "ignored:not_admin"  # no answer to strangers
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
            "story": self._story,
            "names": self._names,
            "name": self._name,
            "sources": self._sources,
            "pause": self._pause,
            "resume": self._resume,
            "asset": self._asset,
            "calendar": self._calendar,
            "channels": self._channels,
            "panel": self._panel,
            "markets": self._markets,
        }.get(command)
        if handler is None:
            await self.reply(ctx, message.chat.id, "دستور ناشناخته. /help")
            return "command:unknown"
        answer = await handler(repos, ctx, sender, args)
        markup = None
        if command == "panel":
            markup = PANEL_KEYBOARD
        elif command == "markets":
            markup = self._markets_keyboard(await admin_state(repos))
        await self.reply(ctx, message.chat.id, answer, markup)
        return f"command:{command}"

    async def on_callback(self, repos: Repositories, ctx: RunContext, query: CallbackQuery) -> str:
        """The buttons of /panel and /markets."""
        if query.from_user.id not in ctx.admin_ids:
            return "ignored:not_admin"
        prefix, _, value = (query.data or "").partition(":")
        chat_id = query.message.chat.id if query.message else query.from_user.id
        if prefix == MARKET_PREFIX and (market := self._cfg.markets.get(value)) is not None:
            state = await admin_state(repos)
            await repos.settings.set(MARKETS_OFF_KEY, state.toggled(value), ctx.now())
            await ctx.event(repos, "info", "market_toggled", market=value, by=query.from_user.id)
            await repos.commit()
            state = await admin_state(repos)
            turned = "خاموش" if state.market_off(value) else "روشن"
            await self._answer(ctx, query.id, f"{market.name_fa}: {turned} شد")
            if query.message is not None:
                await self._call(
                    ctx,
                    "editMessageReplyMarkup",
                    {
                        "chat_id": chat_id,
                        "message_id": query.message.message_id,
                        "reply_markup": self._markets_keyboard(state),
                    },
                )
            return "command:market_toggle"
        handler = {
            "status": self._status,
            "pending": self._pending,
            "markets": self._markets,
            "sources": self._sources,
            "names": self._names,
            "pause": self._pause,
            "resume": self._resume,
        }.get(value)
        await self._answer(ctx, query.id, "")
        if prefix != PANEL_PREFIX or handler is None:
            return "ignored:callback"
        answer = await handler(repos, ctx, query.from_user.id, "")
        markup = self._markets_keyboard(await admin_state(repos)) if value == "markets" else None
        await self.reply(ctx, chat_id, answer, markup)
        return f"command:{value}"

    async def _answer(self, ctx: RunContext, query_id: str, text: str) -> None:
        # answered too late (the next run): Telegram refuses, the change stands
        await self._call(ctx, "answerCallbackQuery", {"callback_query_id": query_id, "text": text})

    @staticmethod
    async def _call(ctx: RunContext, method: str, payload: dict[str, Any]) -> None:
        if ctx.dry_run or ctx.bot is None:
            return
        with contextlib.suppress(TelegramError):
            await ctx.bot.call(method, payload)

    async def reply(
        self,
        ctx: RunContext,
        chat_id: int,
        html_text: str,
        markup: dict[str, Any] | None = None,
    ) -> None:
        if ctx.dry_run or ctx.bot is None:
            ctx.out(f"--- [reply to {chat_id}] ---\n{html_text}\n")
            return
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": split_html(html_text, 4000)[0],
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if markup:
            payload["reply_markup"] = markup
        await self._call(ctx, "sendMessage", payload)

    # ---------------------------------------------------------------- commands
    async def _help(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        return HELP

    async def _status(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        counts = await repos.articles.status_counts()
        ai = self._cfg.pipeline.ai
        used = await repos.ai_runs.count_since(quota_day_start(ctx.now(), ai.quota_reset_timezone))
        quota = await daily_quota(repos, ai)
        state = await admin_state(repos)
        off = [m.name_fa for m in self._cfg.markets.markets if state.market_off(m.id)]
        lines = [
            "📊 <b>وضعیت Wanger Trade News</b>",
            f"انتشار: {MODE_FA[self._target.mode]}" + (" — ⏸ متوقف" if state.paused else ""),
            *([f"بازارهای خاموش: {esc('، '.join(off))}"] if off else []),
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
                f"   {esc(reason_fa(article.review_reason, self._cfg.events))}"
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

    async def _story(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        try:
            article = await repos.articles.get(int(args.split()[0].lstrip("#")))
        except (IndexError, ValueError):
            return "شمارهٔ خبر لازم است: /story N"
        story = await repos.stories.get(article.story_id) if article else None
        if story is None:
            return "این خبر ماجرایی ندارد (پیدا نشد یا هنوز آماده نشده)."
        lines = [
            f"🧩 <b>{esc(truncate(story.title, 120))}</b>",
            f"منبع‌های مستقل: {fa(story.independent_sources)}"
            + (" · تأیید رسمی دارد" if story.official_confirmation else ""),
            "",
        ]
        for entry in story.reports[:STORY_SHOWN]:
            role = ROLE_FA.get(entry["role"], entry["role"])
            title = truncate(entry["text"].split("\n", 1)[0], 90)
            lines.append(f"• #{fa(entry['article_id'])} {esc(entry['source'])} — {role}")
            lines.append(f"   {esc(title)}")
        if story.contradictions:
            lines += ["", *contradiction_lines(story.contradictions)]
        claims = await repos.claims.for_story(story.id)
        if claims:
            lines += ["", "<b>ادعاها</b>"]
            for claim in claims[:STORY_SHOWN]:
                status = CLAIM_FA.get(claim.status, claim.status)
                lines.append(f"• {esc(truncate(claim.text, 120))} ({status})")
        return "\n".join(lines)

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

    async def _panel(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        return "🎛 <b>پنل Wanger Trade News</b>\nپاسخ دکمه‌ها در اجرای بعدی ربات می‌آید."

    async def _markets(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        return (
            "🏷 <b>بازارها</b>\nبا زدن هر دکمه آن بازار خاموش یا روشن می‌شود. "
            "خبرهای بازار خاموش کنار گذاشته می‌شوند و بعداً هم منتشر نمی‌شوند."
        )

    def _markets_keyboard(self, state: AdminState) -> dict[str, Any]:
        buttons = [
            {
                "text": f"{'⭕' if state.market_off(m.id) else '✅'} {m.name_fa}",
                "callback_data": f"{MARKET_PREFIX}:{m.id}",
            }
            for m in self._cfg.markets.markets
            if m.active
        ]
        return {"inline_keyboard": [buttons[i : i + 2] for i in range(0, len(buttons), 2)]}

    async def _pause(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        return await self._set_paused(repos, ctx, sender, True)

    async def _resume(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        return await self._set_paused(repos, ctx, sender, False)

    async def _set_paused(
        self, repos: Repositories, ctx: RunContext, sender: int, paused: bool
    ) -> str:
        await repos.settings.set(PAUSED_KEY, paused, ctx.now())
        await ctx.event(repos, "info", "publishing_paused", paused=paused, by=sender)
        await repos.commit()
        if paused:
            return "⏸ انتشار متوقف شد. جمع‌آوری ادامه دارد. ادامه: /resume"
        return "▶️ انتشار ادامه دارد. خبرهایی که در این مدت قدیمی شده‌اند منتشر نمی‌شوند."

    async def _sources(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        health = await repos.sources.all_health()
        lines = ["📡 <b>منبع‌ها</b>"]
        for source in self._cfg.active_sources:
            row = health.get(source.id)
            if row is None or row.last_attempt_at is None:
                mark, note = "▫️", "هنوز خوانده نشده"
            elif row.consecutive_failures:
                mark, note = "🔴", f"{fa(row.consecutive_failures)} خطای پیاپی"
            else:
                mark, note = "🟢", "سالم"
            lines.append(f"{mark} {esc(source.name)} — {note}")
        lines.append("\nروشن/خاموش کردن منبع: فایل config/sources.yaml")
        return "\n".join(lines)

    async def _asset(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        wanted = args.strip().lstrip("$").upper()
        asset = next(
            (a for a in self._cfg.markets.assets if wanted in (a.symbol, *a.symbols)), None
        )
        if asset is None:
            return "نماد شناخته نشد. نمونه: /asset BTC"
        lines = [f"🏷 <b>{esc(asset.symbol)}</b> — {esc(asset.name_fa)}"]
        shown = 0
        for article in await repos.articles.recent(list(ArticleStatus), ASSET_SCAN):
            if asset.symbol not in (article.assets or []):
                continue
            if article.status == ArticleStatus.DUPLICATE.value:
                continue
            summary = await repos.summaries.get(article.summary_id)
            title = summary.title if summary else article.title_original
            status = STATUS_FA.get(article.status, article.status)
            lines.append(f"#{fa(article.id)} · {esc(truncate(title, 90))} ({status})")
            shown += 1
            if shown == ASSET_SHOWN:
                break
        if not shown:
            lines.append("خبر تازه‌ای نیست.")
        if prices := await self._market_data.for_asset(repos, ctx, asset.symbol):
            lines += ["", *prices]
        return "\n".join(lines)

    async def _calendar(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        if not self._cfg.calendar.enabled:
            return "📅 تقویم خاموش است (config/calendar.yaml)."
        now = ctx.now()
        text, _ = await self._events.render(repos, now.astimezone(self._events.tz).date(), now)
        return text

    async def _channels(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        lines = ["🌍 <b>کانال‌های جدا و زبان‌ها</b>"]
        for channel in self._cfg.channels.channels:
            if not channel.enabled:
                mark, note = "▫️", "خاموش"
            elif channel.id in self._chats:
                mark, note = "🟢", "روشن"
            else:
                mark, note = "🟡", f"روشن، ولی {channel.chat_env} خالی یا نادرست است"
            lines.append(f"{mark} {esc(channel.name)} — {esc(note)}")
        if refused := await repos.summaries.refused_translations(5):
            lines.append("\nآخرین ترجمه‌های ردشده:")
            for row in refused:
                reason = reason_of(str((row.guard or {}).get("reason") or ""))
                lines.append(f"#{fa(row.article_id)} {row.language}: {esc(truncate(reason, 120))}")
        lines.append("\nروشن/خاموش کردن: فایل config/channels.yaml")
        return "\n".join(lines)
