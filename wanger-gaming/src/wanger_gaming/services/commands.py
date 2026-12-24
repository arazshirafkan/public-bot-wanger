"""Admin commands in the bot's private chat. Only the owner and WANGER_GAMING_ADMIN_IDS are
answered. What a command changes is stored in ``settings`` (domain/admin_settings.py) and applies
from the same run on; the config files are never rewritten.
"""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable, Sequence
from datetime import timedelta
from typing import Any
from zoneinfo import ZoneInfo

from wanger_gaming.adapters.telegram.client import TelegramError
from wanger_gaming.adapters.telegram.types import Message
from wanger_gaming.config.models import AppConfig
from wanger_gaming.db.repositories import Repositories
from wanger_gaming.domain.admin_settings import (
    LANGUAGES_KEY,
    OVERRIDES,
    OVERRIDES_KEY,
    PAUSED_KEY,
    SOURCES_OFF_KEY,
)
from wanger_gaming.domain.editorial import EVENT_FA, reason_fa
from wanger_gaming.domain.enums import ArticleStatus, PublishMode, ReviewAction
from wanger_gaming.domain.languages import PartialDate
from wanger_gaming.domain.releases import Change, Step, current_date, delays
from wanger_gaming.domain.stories import game_key
from wanger_gaming.domain.text import (
    normalize_for_match,
    to_ascii_digits,
    to_persian_digits,
    truncate,
)
from wanger_gaming.domain.translation import reason_fa as rejection_fa
from wanger_gaming.formatting.post import difference_line
from wanger_gaming.formatting.telegram_html import esc, link
from wanger_gaming.services.budget import daily_quota, quota_day_start
from wanger_gaming.services.calendar import line as calendar_line
from wanger_gaming.services.context import RunContext
from wanger_gaming.services.insights import InsightsService
from wanger_gaming.services.languages import Rules
from wanger_gaming.services.releases import by_game
from wanger_gaming.services.review import ReviewService
from wanger_gaming.services.server import read_heartbeat, status_line
from wanger_gaming.services.targets import Target

HELP = """🎮 <b>Wanger Gaming News — دستورهای ادمین</b>

/status — وضعیت ربات و صف‌ها
/pending — خبرهای منتظر تصمیم
/approve N · /publish N · /edit N · /reject N — تأیید، انتشار فوری، ویرایش، رد
/languages — وضعیت و صف هر زبان
/lang on کد · /lang off کد — روشن یا خاموش کردن یک زبان
/game نام — خبرها و تاریخچهٔ یک بازی
/releases — تاریخ‌های انتشار پیش رو و تعداد تأخیرها
/free — بازی‌های رایگان فعلی و مهلت دریافت
/stories — ماجراهای چندمنبعی · /story N — منابع، اختلاف‌ها و شواهد یک ماجرا
/split N — جدا کردن خبری که اشتباهی در یک ماجرا ادغام شده
/names — نام‌های محلی تأییدنشده · /name ID [نام درست] — تأیید
/pause · /resume — توقف و ادامهٔ همهٔ پست‌ها
/settings — تنظیمات · /settings کلید مقدار · /settings کلید reset
/sources — منابع · /sources off ID · /sources on ID
/trends — ترندها · /rules — قواعد سردبیری
/channel — کانال‌ها · /stats [روز] — آمار · /ai — مصرف AI

دستورها و دکمه‌ها در اجرای بعدی ربات خوانده می‌شوند."""

STATUS_FA = {
    "ai_pending": "منتظر AI",
    "pending_review": "منتظر بررسی",
    "held": "نگه‌داشته",
    "queued": "در صف ترجمه یا انتشار",
    "published": "منتشرشده",
    "previewed": "پیش‌نمایش",
    "rejected": "ردشده",
    "expired": "منقضی",
    "duplicate": "تکراری",
    "merged": "ادغام در ماجرا",
    "failed": "ناموفق",
    "uncertain": "نامعلوم",
    "filtered": "کنارگذاشته",
    "irrelevant": "نامرتبط",
    "baseline": "خط پایه",
    "stale": "قدیمی",
}
ROLE_FA = {
    "lead": "خبر اصلی",
    "support": "همان خبر",
    "update": "خبر تازه‌تر",
    "contradiction": "متفاوت",
}
CLAIM_FA = {
    "reported": "گزارش‌شده",
    "confirmed": "تأییدشده با چند منبع مستقل",
    "denied": "تکذیب‌شده",
    "unverified": "تأییدنشده",
}
STEP_FA = {
    Step.FIRST: "اولین تاریخ",
    Step.PRECISE: "تاریخ دقیق‌تر",
    Step.DELAYED: "⏳ تأخیر",
    Step.EARLIER: "زودتر از قبل",
    Step.UNDATED: "⏳ تأخیر، بدون تاریخ تازه",
    Step.CANCELLED: "❌ لغو",
    Step.DISPUTED: "⚠️ اختلاف منابع",
}
ACTION_FA = {
    "approve": "تأیید",
    "publish": "انتشار فوری",
    "edit": "ویرایش",
    "reject": "رد",
    "skip": "کنار گذاشتن",
    "hold": "نگه داشتن",
    "review": "کارت بازبینی",
}
STATE_FA = {"closed": "سالم", "open": "قطع موقت", "half_open": "در حال آزمایش"}

Handler = Callable[[Repositories, RunContext, int, str], Awaitable[str]]


def fa(n: object) -> str:
    return to_persian_digits(str(n))


class CommandService:
    def __init__(
        self,
        config: AppConfig,
        base: AppConfig,
        review: ReviewService,
        target: Target,
        rules: Rules,
        languages: Sequence[str],
    ) -> None:
        self._cfg = config  # the files plus the admin's changes
        self._base = base  # the files only
        self._review = review
        self._target = target
        self._rules = rules
        self._active = set(languages)
        self._insights = InsightsService(config)
        self._handlers: dict[str, Handler] = {
            "start": self._help,
            "help": self._help,
            "status": self._status,
            "pending": self._pending,
            **{a.value: self._decision(a) for a in ReviewAction},
            "languages": self._languages,
            "lang": self._lang,
            "game": self._game,
            "releases": self._releases,
            "free": self._free,
            "stories": self._stories,
            "story": self._story,
            "split": self._split,
            "names": self._names,
            "name": self._name,
            "pause": self._pause,
            "resume": self._resume,
            "settings": self._settings,
            "sources": self._sources,
            "channel": self._channel,
            "stats": self._stats,
            "trends": self._trends,
            "rules": self._editorial,
            "ai": self._ai,
        }

    async def handle(self, repos: Repositories, ctx: RunContext, message: Message) -> str:
        sender = message.from_user.id if message.from_user else None
        if sender is None or sender not in ctx.admin_ids or message.chat.type != "private":
            return "ignored:not_admin"
        head, _, args = message.body.strip().partition(" ")
        if not head.startswith("/"):
            return "ignored:text"
        command = head[1:].split("@", 1)[0].lower()
        handler = self._handlers.get(command)
        if handler is None:
            await self._reply(ctx, message.chat.id, "دستور ناشناخته. /help")
            return "command:unknown"
        await self._reply(ctx, message.chat.id, await handler(repos, ctx, sender, args.strip()))
        return f"command:{command}"

    @staticmethod
    async def _reply(ctx: RunContext, chat_id: int, lines: str) -> None:
        if ctx.bot is None:
            return
        text = ""
        for line in lines.split("\n"):  # cut between lines, never inside a tag
            if len(text) + len(line) > 3900:
                text += "…"
                break
            text += line + "\n"
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text.strip(),
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        with contextlib.suppress(TelegramError):
            await ctx.bot.call("sendMessage", payload)

    # ---------------------------------------------------------------- status and review
    async def _help(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        return HELP

    async def _status(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        counts = await repos.articles.status_counts()
        ai = self._cfg.pipeline.ai
        used = await repos.ai_runs.count_since(quota_day_start(ctx.now(), ai.quota_reset_timezone))
        lines = [
            "📊 <b>وضعیت Wanger Gaming News</b>",
            f"حالت انتشار: {self._target.mode.value}",
            f"زبان‌های فعال: {', '.join(sorted(self._active)) or '—'}",
            f"AI امروز: {fa(used)} از {fa(await daily_quota(repos, ai))} درخواست",
            status_line(await read_heartbeat(repos), ctx.now(), self._cfg.pipeline.worker),
        ]
        if await repos.settings.get(PAUSED_KEY):
            lines.append("⏸ انتشار متوقف است (/resume)")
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
                lines.append(f"{STATUS_FA[status]}: {fa(counts[status])}")
        return "\n".join(lines)

    async def _pending(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        waiting = await repos.articles.waiting(
            [ArticleStatus.PENDING_REVIEW, ArticleStatus.HELD], 10
        )
        if not waiting:
            return "خبری منتظر تصمیم نیست."
        lines = ["🧐 <b>منتظر تصمیم</b>"]
        for article in waiting:
            base = await repos.texts.base(article.base_text_id)
            title = base.title if base else article.title_original
            why = article.review_reason or article.status_reason
            lines.append(f"#{article.id} · {esc(truncate(title, 90))}\n   {esc(reason_fa(why))}")
        lines.append("\n/approve N · /publish N · /edit N · /reject N")
        return "\n".join(lines)

    def _decision(self, action: ReviewAction) -> Handler:
        async def run(repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
            try:
                article_id = int(args.split()[0].lstrip("#"))
            except (IndexError, ValueError):
                return f"شمارهٔ خبر لازم است: /{action.value} N"
            return esc(await self._review.decide(repos, ctx, article_id, action, sender))

        return run

    # ---------------------------------------------------------------- languages
    async def _languages(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        since = ctx.now() - timedelta(hours=24)
        counts = await repos.deliveries.counts(since)
        rejected = await repos.deliveries.last_rejections(since)
        lines = ["🌐 <b>زبان‌ها</b> (صف · ۲۴ ساعت گذشته)"]
        for code, pack in self._cfg.languages.languages.items():
            has_channel = code in self._target.channels
            if code in self._active:
                mark, state = "✅", "فعال"
            elif pack.enabled:
                mark, state = "⚠️", f"روشن، بدون کانال ({pack.chat_env})"
            else:
                mark, state = "⏹", "خاموش" + (" · کانال دارد" if has_channel else "")
            line = f"{mark} <code>{code}</code> {esc(pack.native)} — {esc(state)}"
            row = counts.get(code, {})
            parts = [
                f"{label} {fa(row[status])}"
                for status, label in (
                    ("translate", "منتظر ترجمه"),
                    ("ready", "آمادهٔ انتشار"),
                    ("sent", "منتشرشده"),
                    ("rejected", "ترجمهٔ ردشده"),
                    ("expired", "منقضی"),
                    ("failed", "ناموفق"),
                    ("uncertain", "نامعلوم"),
                )
                if row.get(status)
            ]
            if parts:
                line += "\n   " + " · ".join(parts)
            if code in rejected:
                line += f"\n   آخرین رد: {esc(rejection_fa(rejected[code]))}"
            lines.append(line)
        lines.append("\n/lang on کد · /lang off کد")
        return "\n".join(lines)

    async def _lang(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        parts = args.lower().split()
        packs = self._cfg.languages.languages
        if len(parts) != 2 or parts[0] not in ("on", "off"):
            return "شکل درست: /lang on کد یا /lang off کد — کدها در /languages"
        op, code = parts
        if code not in packs:
            return f"زبانی با کد {esc(code)} نیست. کدها: {', '.join(packs)}"
        stored = dict(await repos.settings.get(LANGUAGES_KEY) or {})
        stored[code] = op == "on"
        await repos.settings.set(LANGUAGES_KEY, stored, ctx.now())
        await ctx.event(repos, "info", "admin_language", language=code, op=op, by=sender)
        await repos.commit()
        name = esc(packs[code].native)
        if op == "off":
            return f"⏹ {name} خاموش شد. زبان‌های دیگر تغییری نمی‌کنند."
        note = ""
        if self._target.mode is PublishMode.MAIN and code not in self._target.channels:
            note = f"\n⚠️ کانالش هنوز تعریف نشده ({packs[code].chat_env})؛ تا آن موقع منتشر نمی‌شود."
        return f"✅ {name} روشن شد.{note}"

    # ---------------------------------------------------------------- games
    def _when(self, moment: Any) -> str:
        local = moment.astimezone(ZoneInfo(self._cfg.pipeline.timezone))
        date = PartialDate(local.year, local.month, local.day)
        return self._rules["fa"].format_date(date)

    async def _game(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        words = args.strip()[:100]
        if len(words) < 2:
            return "نام بازی لازم است: /game نام (انگلیسی)"
        wanted = normalize_for_match(words)
        series = [
            f.id for f in self._cfg.gaming.franchises if wanted in normalize_for_match(f.name)
        ]
        found = await repos.articles.about(words, series, 15)
        aliases = self._cfg.pipeline.stories.game_aliases
        games = await repos.releases.like(game_key(words, aliases), 5)
        planned = await repos.calendar.like(game_key(words, aliases))
        if not found and not games and not planned:
            return f"خبری دربارهٔ «{esc(words)}» ذخیره نشده."
        lines = [f"🎮 <b>{esc(words)}</b>"]
        for name, _, changes in await by_game(repos, games):
            late = delays(changes)
            note = f" ({fa(late)} بار تأخیر)" if late else ""
            lines.append(f"\n📅 <b>تاریخچهٔ انتشار {esc(name)}</b>{note}")
            lines += [f"• {self._change(c)}" for c in changes[-12:]]
        if planned:
            lines.append("\n🗓 <b>در تقویم IGDB</b>")
            lines += [esc(calendar_line(self._rules["fa"], r, year=True)) for r in planned]
        if found:
            lines.append("\n📰 <b>تازه‌ترین خبرها</b>")
        for article in found:
            base = await repos.texts.base(article.base_text_id)
            title = base.title if base else article.title_original
            facts = [
                self._when(article.effective_at),
                EVENT_FA.get(article.event_type, article.event_type),
                STATUS_FA.get(article.status, article.status),
            ]
            if article.certainty == "rumor":
                facts.append("شایعه")
            if article.story_id is not None:
                facts.append(f"ماجرا {fa(article.story_id)}")
            lines.append(
                f"• #{article.id} {esc(truncate(title, 110))}\n   {esc(' · '.join(facts))}"
            )
        return "\n".join(lines)

    def _change(self, change: Change) -> str:
        """``۲۳ دسامبر ۲۰۲۶: ⏳ تأخیر: مارس ۲۰۲۷ ← ۱۸ فوریهٔ ۲۰۲۷ (IGN، #12)``."""
        rules, s = self._rules["fa"], change.statement
        dates = ""
        if s.date is not None:
            dates = f": {rules.format_date(s.date)}"
        if change.before is not None:
            dates += f" (قبلاً {rules.format_date(change.before)})"
        where = f" · {', '.join(s.platforms)}" if s.platforms else ""
        return esc(
            f"{self._when(s.at)} — {STEP_FA[change.step]}{dates}{where} · {s.source}، "
            f"#{s.article_id}"
        )

    async def _releases(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        """Upcoming dates from approved news, each with the newest date we know."""
        today = ctx.now().date()
        since = ctx.now() - timedelta(days=730)
        upcoming: list[tuple[tuple[int, int, int], str]] = []
        for name, _, changes in await by_game(repos, await repos.releases.recent_games(since)):
            change = current_date(changes)
            date = change.statement.date if change else None
            if change is None or date is None or date.year is None:
                continue
            order = (date.year, date.month or (date.quarter or 4) * 3, date.day or 31)
            if order < (today.year, today.month, today.day):
                continue
            s, late = change.statement, delays(changes)
            platforms = f" · {', '.join(s.platforms)}" if s.platforms else ""
            note = f" · ⏳ {fa(late)} بار تأخیر" if late else ""
            when = self._rules["fa"].format_date(date)
            line = f"• {when} — <b>{esc(name)}</b>{esc(platforms)}{note} (#{s.article_id})"
            upcoming.append((order, line))
        last = (ctx.now() + timedelta(days=30)).date()
        planned = await repos.calendar.between(today.isoformat(), last.isoformat())
        planned = sorted(planned, key=lambda r: -r.hypes)[:20]
        if not upcoming and not planned:
            return "هنوز تاریخ انتشاری از خبرهای تأییدشده ذخیره نشده."
        lines = []
        if upcoming:
            lines.append("📅 <b>انتشارهای پیش رو</b> (از خبرهای همین ربات، بدون شایعه‌ها)")
            lines += [line for _, line in sorted(upcoming)[:30]]
        if planned:
            lines.append("\n🗓 <b>۳۰ روز آینده در تقویم IGDB</b>")
            planned.sort(key=lambda r: str(r.day))
            lines += [esc(calendar_line(self._rules["fa"], r)) for r in planned]
        return "\n".join(lines).strip()

    async def _free(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        offers = await repos.offers.current(ctx.now(), ctx.now() - timedelta(hours=24))
        if not offers:
            return "الان بازی رایگانی از فروشگاه‌های بزرگ در فهرست نیست."
        lines = ["🎁 <b>بازی‌های رایگان فعلی</b>"]
        for o in offers[:25]:
            worth = f" · قیمت عادی {esc(o.worth)}" if o.worth else ""
            name = link(o.url, truncate(o.game, 100))
            lines.append(f"• {name} — {esc(o.store)}{worth} · تا {self._when(o.ends_at)}")
        lines.append("\nمنبع: " + link("https://www.gamerpower.com/", "GamerPower"))
        return "\n".join(lines)

    # ---------------------------------------------------------------- stories
    async def _stories(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        hours = self._cfg.pipeline.stories.window_hours
        found = await repos.stories.open_since(ctx.now() - timedelta(hours=hours), 500)
        shown = [s for s in found if len(s.reports) > 1]
        if not shown:
            return "در این مدت ماجرایی با بیش از یک گزارش نبوده."
        shown.sort(key=lambda s: (-s.independent_sources, -s.id))
        lines = [f"🧩 <b>ماجراهای چندمنبعی</b> ({fa(round(hours))} ساعت گذشته)"]
        for story in shown[:15]:
            marks = " · رسمی" if story.confirmed else ""
            marks += " · ⚠️ اختلاف" if story.contradictions else ""
            lines.append(
                f"• /story {story.id} — {esc(truncate(story.title, 100))}\n   "
                f"{fa(len(story.reports))} گزارش، {fa(story.independent_sources)} مستقل{marks}"
            )
        return "\n".join(lines)

    async def _story(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        number = args.strip().lstrip("#")
        story = await repos.stories.get(int(number)) if number.isdecimal() else None
        if story is None:
            return "شمارهٔ ماجرا لازم است: /story N — شماره‌ها در /stories و /game"
        lines = [
            f"🧩 <b>ماجرا #{story.id}</b>: {esc(story.title)}",
            f"{fa(len(story.reports))} گزارش، {fa(story.independent_sources)} منبع مستقل"
            + (" · منبع رسمی هم گفته" if story.confirmed else ""),
        ]
        if line := difference_line(self._rules["fa"], story.contradictions):
            lines.append(line)
        lines.append("\n<b>گزارش‌ها</b>")
        for report in sorted(story.reports, key=lambda r: str(r["at"])):
            facts = ROLE_FA.get(str(report["role"]), "")
            facts += " · شایعه" if report.get("rumor") else ""
            if report.get("cites"):
                facts += f" · به نقل از {esc('، '.join(report['cites'][:3]))}"
            name = link(str(report["url"]), str(report["source"]))
            lines.append(f"• #{report['article_id']} {name} — {facts}")
        claims = await repos.stories.claims(story.id)
        if claims:
            lines.append("\n<b>ادعاها و شواهد</b>")
        sources = {int(r["article_id"]): str(r["source"]) for r in story.reports}
        for claim in claims[:12]:
            rows = await repos.stories.evidence(claim.id)
            names = [
                sources.get(e.article_id, "?") + (" (تکذیب)" if e.stance == "denies" else "")
                for e in rows
            ]
            lines.append(
                f"• {esc(truncate(claim.text, 160))}\n   {CLAIM_FA.get(claim.status, claim.status)}"
                f" · {esc('، '.join(dict.fromkeys(names)))}"
            )
        lines.append("\nخبری اشتباهی اینجاست؟ /split شمارهٔ خبر")
        return "\n".join(lines)

    async def _split(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        number = args.strip().lstrip("#")
        if not number.isdecimal():
            return "شمارهٔ خبر لازم است: /split N"
        return esc(await self._review.split(repos, ctx, int(number), sender))

    # ---------------------------------------------------------------- glossary
    async def _names(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        rows = await repos.glossary.unverified(30)
        if not rows:
            return "نام محلی تأییدنشده‌ای نیست."
        lines = ["🔤 <b>نام‌های محلی پیشنهادی</b> (تا تأیید نشوند استفاده نمی‌شوند)"]
        lines += [
            f"{row.id}. {esc(row.name)} → {esc(row.local_name)} ({esc(row.language)})"
            for row in rows
        ]
        lines.append("\nتأیید: /name ID — یا با املای درست: /name ID نام")
        return "\n".join(lines)

    async def _name(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        number, _, local = args.partition(" ")
        row = await repos.glossary.get(int(number)) if number.isdecimal() else None
        if row is None:
            return "شمارهٔ درست لازم است: /name ID [نام درست] — شماره‌ها در /names"
        await repos.glossary.verify(row, sender, ctx.now(), local.strip() or None)
        await repos.commit()
        return f"✅ تأیید شد: {esc(row.name)} → {esc(row.local_name)} ({esc(row.language)})"

    # ---------------------------------------------------------------- settings
    async def _pause(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        await repos.settings.set(PAUSED_KEY, True, ctx.now())
        await ctx.event(repos, "warning", "admin_paused", by=sender)
        await repos.commit()
        return "⏸ انتشار در همهٔ کانال‌ها متوقف شد. جمع‌آوری و کارت‌ها ادامه دارند. ادامه: /resume"

    async def _resume(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        await repos.settings.set(PAUSED_KEY, False, ctx.now())
        await repos.commit()
        return "▶️ انتشار ادامه پیدا می‌کند."

    async def _settings(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        stored = dict(await repos.settings.get(OVERRIDES_KEY) or {})
        parts = args.split()
        if not parts:
            lines = ["⚙️ <b>تنظیمات</b> (مقدار فعلی · مقدار فایل)"]
            for key, value in self._file_values().items():
                mark = " ✏️" if key in stored else ""
                lines.append(
                    f"• <code>{key}</code> — {esc(OVERRIDES[key].label_fa)}: "
                    f"<b>{esc(fa(stored.get(key, value)))}</b> · {esc(fa(value))}{mark}"
                )
            lines.append("\nتغییر: /settings کلید مقدار · برگشت: /settings کلید reset")
            lines.append("حداقل اطمینان زیر ۵۰ نمی‌رود و خبر حساس همیشه تأیید می‌خواهد.")
            return "\n".join(lines)
        key = parts[0].lower()
        spec = OVERRIDES.get(key)
        if spec is None:
            return f"کلید ناشناخته: {esc(key)}\nکلیدها: {', '.join(OVERRIDES)}"
        if len(parts) < 2:
            return f"مقدار لازم است: /settings {key} مقدار (یا reset)"
        if parts[1].lower() == "reset":
            stored.pop(key, None)
            shown = "مقدار فایل"
        else:
            try:
                stored[key] = spec.parse(parts[1])
            except ValueError as exc:
                return f"مقدار نامعتبر برای {key}: {esc(str(exc))}"
            shown = fa(stored[key])
        await repos.settings.set(OVERRIDES_KEY, stored, ctx.now())
        await ctx.event(repos, "info", "admin_setting", key=key, value=stored.get(key), by=sender)
        await repos.commit()
        return f"✅ {esc(spec.label_fa)} ← {esc(shown)}"

    def _file_values(self) -> dict[str, Any]:
        editorial, pipeline = self._base.editorial, self._base.pipeline
        return {
            "mode": editorial.default_mode,
            "min_confidence": editorial.auto_publish.min_confidence,
            "min_importance": editorial.auto_publish.min_importance,
            "max_posts": pipeline.publish.max_posts_per_run,
            "ai_calls": pipeline.ai.max_calls_per_run,
            "breaking": "on" if pipeline.breaking.enabled else "off",
            "digest": "on" if pipeline.digest.daily or pipeline.digest.weekly else "off",
            "review_cards": editorial.review.max_cards_per_run,
        }

    async def _sources(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        parts = args.lower().split()
        off = set(await repos.settings.get(SOURCES_OFF_KEY) or [])
        if len(parts) == 2 and parts[0] in ("on", "off"):
            source = self._base.source(parts[1])
            if source is None:
                return f"منبعی با شناسهٔ {esc(parts[1])} نیست."
            if not source.active:
                return f"⛔ {esc(source.name)} در sources.yaml غیرفعال است؛ فقط با ویرایش فایل."
            if parts[0] == "off":
                off.add(source.id)
            else:
                off.discard(source.id)
            await repos.settings.set(SOURCES_OFF_KEY, sorted(off), ctx.now())
            await ctx.event(repos, "info", "admin_source", source=source.id, op=parts[0], by=sender)
            await repos.commit()
            return f"✅ {esc(source.name)} {'خاموش' if parts[0] == 'off' else 'روشن'} شد."
        health = await repos.sources.all_health()
        lines = ["📡 <b>منابع</b> (اعتبار · وضعیت)"]
        for source in self._base.sources.sources:
            row = health.get(source.id)
            if not source.active:
                state = "⛔ غیرفعال در فایل"
            elif source.id in off:
                state = "⏹ خاموش (ادمین)"
            elif row is None:
                state = "⏳ هنوز خوانده نشده"
            else:
                mark = "✅" if row.state == "closed" else "⚠️"
                state = f"{mark} {STATE_FA.get(row.state, row.state)}"
                if row.consecutive_failures:
                    state += f" · {fa(row.consecutive_failures)} خطای پیاپی"
            lines.append(f"• <code>{source.id}</code> · {fa(source.reliability_score)} · {state}")
        lines.append("\n/sources off ID · /sources on ID")
        return "\n".join(lines)

    async def _channel(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        target = self._target
        lines = ["📣 <b>کانال‌ها</b>", f"حالت: {target.mode.value}"]
        if target.mode is PublishMode.MAIN:
            lines += [f"• {code}: {esc(str(chat))}" for code, chat in target.channels.items()]
        else:
            lines.append(f"کانال آزمایشی: {esc(str(target.chat))} (همهٔ زبان‌ها با برچسب)")
        if await repos.settings.get(PAUSED_KEY):
            lines.append("⏸ متوقف (/resume)")
        lines.append("کانال و حالت فقط با متغیرهای WANGER_GAMING_… و به دست مالک عوض می‌شوند.")
        return "\n".join(lines)

    # ---------------------------------------------------------------- numbers
    async def _stats(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        number = to_ascii_digits(args.strip() or "1")
        days = min(30, max(1, int(number))) if number.isdecimal() else 1
        found = await self._insights.stats(repos, ctx.now(), days)
        posts: dict[str, int] = found["posts"]
        lines = [
            f"📈 <b>آمار {'۲۴ ساعت' if days == 1 else fa(days) + ' روز'} گذشته</b>",
            f"خبر تازه: {fa(found['new'])} · پست: {fa(sum(posts.values()))} "
            f"· فوری: {fa(found['breaking'])}",
        ]
        if posts:
            lines.append("پست هر زبان: " + "، ".join(f"{k} {fa(n)}" for k, n in posts.items()))
        if found["delay_minutes"] is not None:
            lines.append(f"میانهٔ فاصله از انتشار منبع تا پست: {fa(found['delay_minutes'])} دقیقه")
        lines += [
            f"• {STATUS_FA[k]}: {fa(n)}" for k, n in found["statuses"].items() if k in STATUS_FA
        ]
        rejected = [
            f"{code} {fa(row['rejected'])} از {fa(sum(row.values()))}"
            for code, row in found["translations"].items()
            if row.get("rejected")
        ]
        if rejected:
            lines.append("ترجمهٔ ردشده: " + "، ".join(rejected))
        for label, key, names in (
            ("تصمیم‌های شما", "decisions", ACTION_FA),
            ("منابع پرکار", "sources", {}),
            ("نوع خبر", "events", EVENT_FA),
        ):
            top = [f"{esc(names.get(k, k))} {fa(n)}" for k, n in list(found[key].items())[:6]]
            if top:
                lines.append(f"{label}: " + "، ".join(top))
        if days == 1:
            lines.append("\nبازهٔ بلندتر: /stats 7")
        return "\n".join(lines)

    async def _trends(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        lines = ["🔥 <b>ترندها</b> (ماجراهای متمایز، نسبت به معمول)"]
        for label, days in (("۲۴ ساعت", 1), ("۷ روز", 7)):
            found = await self._insights.trends(repos, ctx.now(), timedelta(days=days))
            lines.append(f"\n<b>{label}</b>")
            lines += [
                f"• {esc(t.name)}: {fa(t.count)} ماجرا، {fa(f'{t.ratio:g}')} برابر معمول"
                for t in found
            ] or ["—"]
        lines.append(
            "\nتا سابقهٔ کافی جمع نشود (برای روزانه دو روز، برای هفتگی دو هفته) خالی می‌ماند."
        )
        return "\n".join(lines)

    async def _editorial(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        editorial = self._cfg.editorial
        lines = ["📐 <b>قواعد سردبیری</b> (config/editorial.yaml)"]
        for rule in editorial.rules:
            what = [ACTION_FA[rule.action]] if rule.action else []
            what += [f"اهمیت {rule.importance:+d}"] if rule.importance else []
            when = "؛ ".join(
                f"{k}: {', '.join(map(str, v))}"
                for k, v in rule.when.model_dump(mode="json").items()
                if v
            )
            lines.append(f"• <code>{esc(rule.id)}</code> — {esc(when)} ← {esc(' و '.join(what))}")
        if not editorial.rules:
            lines.append("قاعدهٔ اختصاصی ندارید.")
        for event, limit in editorial.daily_limits.items():
            lines.append(f"سقف روزانهٔ {EVENT_FA.get(event.value, event.value)}: {fa(limit)}")
        lines.append("\nقاعده‌ها فقط سخت‌گیرتر می‌کنند؛ خبر حساس همیشه تأیید شما را می‌خواهد.")
        return "\n".join(lines)

    async def _ai(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        ai = self._cfg.pipeline.ai
        today = quota_day_start(ctx.now(), ai.quota_reset_timezone)
        lines = ["🤖 <b>مصرف AI</b>"]
        for label, since in (("امروز", today), ("۷ روز", ctx.now() - timedelta(days=7))):
            usage = await repos.ai_runs.usage(since)
            tokens = sum(u.input_tokens + u.output_tokens for u in usage)
            cost = sum(u.cost_usd for u in usage)
            lines.append(
                f"\n<b>{label}</b>: {fa(sum(u.calls for u in usage))} درخواست · "
                f"{fa(tokens)} توکن · برآورد ${cost:.4f}"
            )
            for u in usage:
                bad = f" ({fa(u.failed)} ناموفق)" if u.failed else ""
                lines.append(f"• {esc(u.operation)}: {fa(u.calls)}{bad}")
        used = await repos.ai_runs.count_since(today)
        lines.append(f"\nسهمیهٔ امروز: {fa(used)} از {fa(await daily_quota(repos, ai))}")
        lines.append("هزینه فقط برآورد است؛ لایهٔ رایگان پولی نمی‌گیرد.")
        return "\n".join(lines)
