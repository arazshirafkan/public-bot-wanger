"""The admin commands that change or show how the bot works: /settings, /sources, /channel,
/stats, /ai, /rules, /trending. Called by ``CommandService`` after its admin check.

A change is stored in ``settings`` and laid over the config files in the same run
(``domain/admin_state.py``); the files are never rewritten."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta

from wanger_trade.config.models import AppConfig
from wanger_trade.db.repositories import Repositories
from wanger_trade.domain import reliability
from wanger_trade.domain.admin_state import (
    KEYS,
    OVERRIDES,
    OVERRIDES_KEY,
    SOURCES_OFF_KEY,
    AdminState,
    apply,
)
from wanger_trade.domain.enums import PublishMode
from wanger_trade.domain.text import to_persian_digits
from wanger_trade.formatting.telegram_html import esc
from wanger_trade.services.ai_stage import daily_quota, quota_day_start
from wanger_trade.services.context import RunContext
from wanger_trade.services.insights import InsightsService
from wanger_trade.services.publish import Target

Handler = Callable[[Repositories, RunContext, int, str], Awaitable[str]]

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
MODE_FA = {
    PublishMode.DRY_RUN: "آزمایشی (چیزی فرستاده نمی‌شود)",
    PublishMode.TEST: "کانال تست",
    PublishMode.MAIN: "کانال اصلی",
}
TOP = 6


def fa(value: object) -> str:
    return to_persian_digits(str(value))


async def admin_state(repos: Repositories) -> AdminState:
    return AdminState.of({key: await repos.settings.get(key) for key in KEYS})


class AdminCommands:
    def __init__(self, config: AppConfig, target: Target) -> None:
        self._cfg = config  # the files (and the environment), without the owner's changes
        self._target = target
        self._insights = InsightsService(config)

    def handlers(self) -> dict[str, Handler]:
        return {
            "settings": self.settings,
            "sources": self.sources,
            "channel": self.channel,
            "stats": self.stats,
            "ai": self.ai,
            "rules": self.rules,
            "trending": self.trending,
        }

    # ---------------------------------------------------------------- changes
    async def settings(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        state = await admin_state(repos)
        parts = args.split()
        if not parts:
            return self._settings_list(state)
        key, value = parts[0].lower(), " ".join(parts[1:]).lower()
        stored = dict(state.overrides)
        if key == "reset":
            stored, answer = {}, "↩️ همهٔ تنظیمات به مقدار فایل‌ها برگشت."
        elif (spec := OVERRIDES.get(key)) is None:
            return f"تنظیمی با نام {esc(key)} نیست. /settings"
        elif not value:
            return f"مقدار لازم است: <code>/settings {key} مقدار</code> (یا reset)"
        elif value == "reset":
            stored.pop(key, None)
            answer = f"↩️ {esc(spec.label_fa)}: {esc(fa(spec.current(self._cfg)))} (مقدار فایل)"
        else:
            try:
                stored[key] = spec.parse(value)
            except ValueError as exc:
                return f"مقدار نادرست برای {key}: {esc(fa(exc))}"
            answer = f"✅ {esc(spec.label_fa)}: {esc(fa(stored[key]))}"
        await repos.settings.set(OVERRIDES_KEY, stored, ctx.now())
        await ctx.event(repos, "info", "admin_setting", key=key, value=stored.get(key), by=sender)
        await repos.commit()
        return answer

    def _settings_list(self, state: AdminState) -> str:
        config = apply(self._cfg, state)
        lines = ["⚙️ <b>تنظیمات</b>"]
        for key, spec in OVERRIDES.items():
            now, base = spec.current(config), spec.current(self._cfg)
            changed = f" (فایل: {fa(base)})" if key in state.overrides else ""
            lines.append(
                f"• <code>{key}</code> — {esc(spec.label_fa)}: <b>{esc(fa(now))}</b>{changed}"
            )
        lines += [
            "",
            "تغییر: <code>/settings کلید مقدار</code>",
            "برگشت: <code>/settings کلید reset</code> یا <code>/settings reset</code>",
            "بررسی‌های ایمنی تنظیم‌شدنی نیستند: خبر حساس، متن ردشده، گزارش‌های متفاوت و اطمینان "
            "زیر ۵۰ همیشه تأیید شما را می‌خواهند.",
        ]
        return "\n".join(lines)

    async def sources(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        state = await admin_state(repos)
        parts = args.lower().split()
        if len(parts) == 2 and parts[0] in ("on", "off"):
            return await self._switch_source(repos, ctx, sender, state, parts[0] == "on", parts[1])
        health = await repos.sources.all_health()
        decisions = await repos.articles.human_decisions(ctx.now() - timedelta(days=30))
        lines = ["📡 <b>منبع‌ها</b>"]
        for source in self._cfg.active_sources:
            row = health.get(source.id)
            if source.id in state.sources_off:
                mark, note = "⭕", "خاموش (شما)"
            elif row is None or row.last_attempt_at is None:
                mark, note = "▫️", "هنوز خوانده نشده"
            elif row.consecutive_failures:
                mark, note = "🔴", f"{fa(row.consecutive_failures)} خطای پیاپی"
            else:
                mark, note = "🟢", "سالم"
            lines.append(f"{mark} {esc(source.name)} (<code>{source.id}</code>) — {note}")
            tip = reliability.suggest(source.reliability_score, *decisions.get(source.id, (0, 0)))
            if tip:
                lines.append(f"   💡 {esc(fa(tip))}")
        lines.append(
            "\nروشن/خاموش: <code>/sources off شناسه</code> و <code>/sources on شناسه</code>"
        )
        lines.append("اعتبار منبع‌ها فقط در config/sources.yaml و به دست شما عوض می‌شود.")
        return "\n".join(lines)

    async def _switch_source(
        self,
        repos: Repositories,
        ctx: RunContext,
        sender: int,
        state: AdminState,
        on: bool,
        source_id: str,
    ) -> str:
        source = self._cfg.source(source_id)
        if source is None:
            return f"منبعی با شناسهٔ {esc(source_id)} نیست. /sources"
        if not source.active:
            return (
                f"⛔ {esc(source.name)} در config/sources.yaml غیرفعال است: "
                f"{esc(source.inactive_reason or '—')}"
            )
        off = state.sources_off - {source.id} if on else state.sources_off | {source.id}
        await repos.settings.set(SOURCES_OFF_KEY, sorted(off), ctx.now())
        await ctx.event(repos, "info", "source_switched", source=source.id, on=on, by=sender)
        await repos.commit()
        return f"{'✅' if on else '⭕'} {esc(source.name)} {'روشن' if on else 'خاموش'} شد."

    # ---------------------------------------------------------------- reports
    async def channel(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        paused = (await admin_state(repos)).paused
        return "\n".join(
            [
                "📣 <b>کانال</b>",
                f"مقصد: {MODE_FA[self._target.mode]} — {esc(self._target.key)}",
                "⏸ متوقف (/resume)" if paused else "▶️ فعال",
                "حالت انتشار و کانال فقط با متغیرهای WANGER_TRADE_PUBLISH_MODE و "
                "WANGER_TRADE_TELEGRAM_… عوض می‌شوند، نه از داخل ربات.",
            ]
        )

    async def stats(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        since = ctx.now() - timedelta(hours=24)
        status = await repos.articles.status_counts(since)
        news, other = await repos.posts.sent_count(since)
        lines = [
            "📈 <b>آمار ۲۴ ساعت گذشته</b>",
            f"پست خبری: {fa(news)} · پست‌های دیگر: {fa(other)}",
        ]
        lines += [
            f"• {name}: {fa(status[key])}" for key, name in STATUS_FA.items() if status.get(key)
        ]
        markets = {m.id: m.name_fa for m in self._cfg.markets.markets}
        events = {str(e.id): e.name_fa for e in self._cfg.events.events}
        sources = {s.id: s.name for s in self._cfg.sources.sources}
        for column, title, names in (
            ("market", "بازارها", markets),
            ("event", "رویدادها", events),
            ("source", "منبع‌ها", sources),
        ):
            counts = await repos.articles.counts_by(column, since)
            top = [f"{esc(names.get(k, k))} {fa(n)}" for k, n in list(counts.items())[:TOP]]
            if top:
                lines.append(f"{title}: {'، '.join(top)}")
        return "\n".join(lines)

    async def ai(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        cfg = self._cfg.pipeline.ai
        now = ctx.now()
        today = quota_day_start(now, cfg.quota_reset_timezone)
        lines = [
            "🤖 <b>مصرف AI</b>",
            f"سهمیهٔ امروز: {fa(await repos.ai_runs.count_since(today))} از "
            f"{fa(await daily_quota(repos, cfg))} درخواست",
        ]
        for title, since in (("امروز", today), ("۷ روز", now - timedelta(days=7))):
            rows = await repos.ai_runs.usage(since)
            cost = fa(f"{sum(r.cost_usd for r in rows):.4f}")
            lines.append(
                f"\n<b>{title}</b>: {fa(sum(r.calls for r in rows))} درخواست · توکن ورودی "
                f"{fa(sum(r.input_tokens for r in rows))} · خروجی "
                f"{fa(sum(r.output_tokens for r in rows))} · برآورد {cost} دلار"
            )
            for row in rows:
                failed = f" ({fa(row.failed)} ناموفق)" if row.failed else ""
                lines.append(f"• {esc(row.operation)}: {fa(row.calls)}{failed}")
        lines.append("\nهزینه فقط برآورد است؛ لایهٔ رایگان Gemini پولی نمی‌گیرد.")
        return "\n".join(lines)

    async def rules(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        lines = ["📏 <b>قواعد سردبیری</b> (config/rules.yaml)"]
        for rule in self._cfg.rules.rules:
            then = "، ".join(f"{k}: {str(v).lower()}" for k, v in rule.then.items())
            lines.append(
                f"{'✅' if rule.enabled else '⭕'} <b>{esc(rule.name)}</b>\n"
                f"<code>{esc(rule.when)}</code>\n← <code>{esc(then)}</code>"
            )
        lines.append("\nقاعده‌ها فقط سخت‌گیرتر می‌کنند یا ترتیب را عوض می‌کنند؛ ایمنی همیشه اول است.")
        return "\n".join(lines)

    async def trending(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        return await self._insights.text(repos, ctx.now())
