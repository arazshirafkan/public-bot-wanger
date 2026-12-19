"""Phase 6 admin commands (spec C10): settings, pause/resume, sources, sports, leagues, channel,
analytics, AI cost, live scores, rules. Called by ``CommandService`` (same admin check).

A change made here is stored in ``settings`` and applies from the next run
(``domain/admin_settings.py``); the config files stay the base and are never rewritten.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from wanger_sports.config.models import AppConfig
from wanger_sports.db.repositories import Repositories
from wanger_sports.domain import reliability
from wanger_sports.domain.admin_settings import (
    OVERRIDES,
    OVERRIDES_KEY,
    PAUSED_KEY,
    SOURCES_OFF_KEY,
    SPORTS_OFF_KEY,
)
from wanger_sports.domain.digest import emoji
from wanger_sports.domain.text import to_persian_digits
from wanger_sports.formatting.telegram_html import esc
from wanger_sports.services.ai_stage import daily_quota, quota_day_start
from wanger_sports.services.context import RunContext

HELP_PHASE6 = """
<b>مدیریت (فاز ۶)</b>
/pause — توقف همهٔ پست‌های کانال · /resume — ادامه
/settings — تنظیمات قابل تغییر · /settings کلید مقدار · /settings کلید reset
/sources — منابع و سلامتشان · /sources off ID · /sources on ID
/sports — رشته‌ها · /sports off ID · /sports on ID
/leagues — لیگ‌ها و مسابقات
/channel — کانال و حالت انتشار
/stats — آمار ۲۴ ساعت · /ai — مصرف و هزینهٔ AI
/live — نتایج زنده · /rules — قواعد سردبیری
/recommend N — خبرهای مرتبط با داستان N (یا: /recommend نام، نام)"""

STATE_FA = {"closed": "سالم", "open": "قطع موقت", "half_open": "در حال آزمایش"}


def fa(n: object) -> str:
    return to_persian_digits(str(n))


class AdminCommands:
    def __init__(self, config: AppConfig, base: AppConfig, channel_info: str = "") -> None:
        self._cfg = config  # this run's config (files + admin settings)
        self._base = base  # the files only
        self._channel = channel_info

    def handlers(self) -> dict[str, Any]:
        return {
            "pause": self.pause,
            "resume": self.resume,
            "settings": self.settings,
            "sources": self.sources,
            "sports": self.sports,
            "leagues": self.leagues,
            "channel": self.channel,
            "stats": self.stats,
            "ai": self.ai,
            "live": self.live,
            "rules": self.rules,
            "recommend": self.recommend,
        }

    # ---------------------------------------------------------------- pause / settings
    async def pause(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        await repos.settings.set(PAUSED_KEY, True, ctx.now())
        await ctx.event(repos, "warning", "admin_paused", by=sender)
        await repos.commit()
        return (
            "⏸ انتشار متوقف شد (از اجرای بعدی): هیچ پستی به کانال نمی‌رود؛ جمع‌آوری، "
            "خلاصه‌سازی و کارت‌های بررسی ادامه دارند. ادامه: /resume"
        )

    async def resume(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        await repos.settings.set(PAUSED_KEY, False, ctx.now())
        await ctx.event(repos, "info", "admin_resumed", by=sender)
        await repos.commit()
        return "▶️ انتشار از اجرای بعدی ادامه پیدا می‌کند."

    async def settings(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        stored = dict(await repos.settings.get(OVERRIDES_KEY) or {})
        parts = args.split()
        if not parts:
            return self._settings_list(stored, bool(await repos.settings.get(PAUSED_KEY)))
        if parts == ["reset"]:
            await repos.settings.set(OVERRIDES_KEY, {}, ctx.now())
            await repos.commit()
            return "↩️ همهٔ تنظیمات به مقدار فایل‌ها برگشت (از اجرای بعدی)."
        key = parts[0].lower()
        spec = OVERRIDES.get(key)
        if spec is None:
            return f"کلید ناشناخته: {esc(key)}\nکلیدها: {esc(', '.join(OVERRIDES))}"
        if len(parts) < 2:
            return f"مقدار لازم است: /settings {esc(key)} مقدار (یا reset)"
        if parts[1].lower() == "reset":
            stored.pop(key, None)
            shown = "مقدار فایل"
        else:
            try:
                stored[key] = spec.parse(parts[1])
            except ValueError as exc:
                return f"مقدار نامعتبر برای {esc(key)}: {esc(str(exc))}"
            shown = fa(stored[key])
        await repos.settings.set(OVERRIDES_KEY, stored, ctx.now())
        await ctx.event(repos, "info", "admin_setting", key=key, value=stored.get(key), by=sender)
        await repos.commit()
        return f"✅ {esc(spec.label_fa)} ← {esc(shown)} (از اجرای بعدی)"

    def _settings_list(self, stored: dict[str, Any], paused: bool) -> str:
        base = self._file_values()
        lines = ["⚙️ <b>تنظیمات</b> (مقدار فعلی · مقدار فایل)"]
        if paused:
            lines.append("⏸ انتشار متوقف است (/resume)")
        for key, spec in OVERRIDES.items():
            now = stored.get(key, base.get(key))
            mark = " ✏️" if key in stored else ""
            lines.append(
                f"• <code>{key}</code> — {esc(spec.label_fa)}: <b>{esc(fa(now))}</b>"
                f" · {esc(fa(base.get(key)))}{mark}"
            )
        lines.append("\nتغییر: /settings کلید مقدار · برگشت: /settings کلید reset")
        lines.append("حداقل اطمینان هرگز زیر ۵۰ نمی‌رود و خبرهای حساس (C9) همیشه بررسی می‌شوند.")
        return "\n".join(lines)

    def _file_values(self) -> dict[str, Any]:
        b = self._base
        p = b.pipeline
        return {
            "mode": b.editorial.default_mode,
            "min_confidence": b.editorial.auto_publish.min_confidence,
            "min_importance": b.editorial.auto_publish.min_importance,
            "breaking": p.breaking.importance_at_least
            if p.breaking.importance_at_least is not None
            else b.editorial.breaking_importance_at_least,
            "breaking_per_hour": p.breaking.max_per_hour,
            "max_posts": p.publish.max_posts_per_run,
            "ai_calls": p.ai.max_calls_per_run,
            "review_cards": b.editorial.review.max_cards_per_run,
            "daily_hour": p.digest.daily_hour if p.digest.daily_hour is not None else "—",
        }

    # ---------------------------------------------------------------- sources / sports
    async def sources(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        parts = args.split()
        off = set(await repos.settings.get(SOURCES_OFF_KEY) or [])
        if len(parts) >= 2 and parts[0].lower() in ("on", "off"):
            source = self._base.source(parts[1].lower())
            if source is None:
                return f"منبعی با شناسهٔ {esc(parts[1])} نیست."
            if parts[0].lower() == "off":
                off.add(source.id)
            else:
                if not source.active:
                    return (
                        f"⛔ {esc(source.name)} در sources.yaml غیرفعال است "
                        f"({esc(source.inactive_reason or '—')}); فقط مالک با ویرایش فایل روشنش "
                        "می‌کند."
                    )
                off.discard(source.id)
            await repos.settings.set(SOURCES_OFF_KEY, sorted(off), ctx.now())
            await ctx.event(repos, "info", "admin_source", source=source.id, op=parts[0], by=sender)
            await repos.commit()
            word = "خاموش" if parts[0].lower() == "off" else "روشن"
            return f"✅ {esc(source.name)} {word} شد (از اجرای بعدی)."
        health = await repos.sources.all_health()
        outcomes = await repos.sources.outcomes_since(ctx.now() - timedelta(days=30))
        lines = ["📡 <b>منابع</b> (اعتبار · وضعیت)"]
        for s in self._base.sources.sources:
            h = health.get(s.id)
            if not s.active:
                state = "⛔ غیرفعال در فایل"
            elif s.id in off:
                state = "⏹ خاموش (ادمین)"
            elif h is None:
                state = "⏳ هنوز خوانده نشده"
            else:
                state = ("✅ " if h.state == "closed" else "⚠️ ") + STATE_FA.get(h.state, h.state)
                if h.consecutive_failures:
                    state += f" · {fa(h.consecutive_failures)} خطای پیاپی"
            line = f"• <code>{s.id}</code> {esc(s.name)} · {fa(s.reliability_score)} · {state}"
            tip = reliability.suggest(s.reliability_score, outcomes.get(s.id, {}))
            if tip is not None:
                sign = "+" if tip.delta > 0 else "−"
                line += f"\n   💡 پیشنهاد: {sign}{fa(abs(tip.delta))} ({esc(tip.reason_fa)})"
            lines.append(line)
        history = await repos.sources.reliability_history(limit=5)
        if history:
            lines.append("\n🕘 <b>آخرین تغییرهای اعتبار</b>")
            for row in history:
                old = "—" if row.old_score is None else fa(row.old_score)
                lines.append(f"• {esc(row.source_id)}: {old} → {fa(row.new_score)}")
        lines.append(
            "\n/sources off ID · /sources on ID — اعتبار فقط در sources.yaml و به دست مالک "
            "تغییر می‌کند؛ پیشنهادها فقط نمایش داده می‌شوند."
        )
        return "\n".join(lines)

    async def sports(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        parts = args.split()
        off = set(await repos.settings.get(SPORTS_OFF_KEY) or [])
        if len(parts) >= 2 and parts[0].lower() in ("on", "off"):
            sport = self._base.sports.get(parts[1].lower())
            if sport is None:
                return f"رشته‌ای با شناسهٔ {esc(parts[1])} نیست. /sports"
            if parts[0].lower() == "off":
                off.add(sport.id)
            else:
                off.discard(sport.id)
            await repos.settings.set(SPORTS_OFF_KEY, sorted(off), ctx.now())
            await ctx.event(repos, "info", "admin_sport", sport=sport.id, op=parts[0], by=sender)
            await repos.commit()
            word = "خاموش" if parts[0].lower() == "off" else "روشن"
            return (
                f"✅ {emoji(sport.id)} {esc(sport.name_fa)} {word} شد (خبرهای تازه از اجرای بعدی)."
            )
        counts = await repos.articles.counts_by("sport", ctx.now() - timedelta(hours=24))
        lines = ["🏟 <b>رشته‌ها</b> (خبر ۲۴ ساعت)"]
        for s in self._base.sports.sports:
            mark = "⏹" if s.id in off or not s.active else "✅"
            lines.append(
                f"{mark} {emoji(s.id)} <code>{s.id}</code> {esc(s.name_fa)}"
                f" · {fa(counts.get(s.id, 0))}"
            )
        lines.append("\n/sports off ID · /sports on ID")
        return "\n".join(lines)

    async def leagues(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        lines = ["🏆 <b>لیگ‌ها و مسابقات</b>"]
        data = {v: k for k, v in self._cfg.pipeline.sports_data.competitions.items()}
        for s in self._cfg.sports.sports:
            if not s.competitions:
                continue
            names = []
            for c in s.competitions:
                code = f" [{data[c.id]}]" if c.id in data else ""
                names.append(f"{esc(c.name_fa)}{esc(code)}")
            lines.append(f"{emoji(s.id)} <b>{esc(s.name_fa)}</b>: " + "، ".join(names))
        lines.append("\n[کد] = نتیجه/جدول از football-data.org · /standings کد")
        return "\n".join(lines)

    async def channel(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        paused = bool(await repos.settings.get(PAUSED_KEY))
        lines = ["📣 <b>کانال</b>", esc(self._channel or "—")]
        lines.append("⏸ متوقف (/resume)" if paused else "▶️ فعال")
        lines.append(
            "تغییر کانال و حالت انتشار فقط با متغیرهای WANGER_SPORTS_PUBLISH_MODE و "
            "WANGER_SPORTS_TELEGRAM_CHANNEL_ID به دست مالک (امنیت: ربات خودش کانال عوض نمی‌کند)."
        )
        return "\n".join(lines)

    # ---------------------------------------------------------------- analytics
    async def stats(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        since = ctx.now() - timedelta(hours=24)
        status = await repos.articles.status_counts(since)
        posts = await repos.posts.sent_count(since)
        sports = await repos.articles.counts_by("sport", since)
        sources = await repos.articles.counts_by("source", since)
        events = await repos.articles.counts_by("event", since)
        total = sum(status.values())
        lines = [
            "📈 <b>آمار ۲۴ ساعت گذشته</b>",
            f"خبر تازه: {fa(total)} · پست خبری: {fa(posts['news'])}"
            f" · پست دیگر: {fa(posts['other'])}",
        ]
        for key, label in (
            ("published", "منتشرشده"),
            ("merged", "ادغام در داستان"),
            ("pending_review", "منتظر بررسی"),
            ("rejected", "ردشده"),
            ("duplicate", "تکراری"),
            ("expired", "منقضی"),
            ("skipped", "کنارگذاشته"),
        ):
            if status.get(key):
                lines.append(f"• {label}: {fa(status[key])}")
        if sports:
            top = list(sports.items())[:6]
            lines.append("رشته‌ها: " + "، ".join(f"{emoji(k)} {fa(v)}" for k, v in top))
        if sources:
            top = list(sources.items())[:5]
            lines.append("منابع پرکار: " + "، ".join(f"{esc(k)} {fa(v)}" for k, v in top))
        if events:
            top = [(k, v) for k, v in events.items() if k != "—"][:5]
            if top:
                lines.append("رویدادها: " + "، ".join(f"{esc(k)} {fa(v)}" for k, v in top))
        return "\n".join(lines)

    async def ai(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        ai = self._cfg.pipeline.ai
        today = quota_day_start(ctx.now(), ai.quota_reset_timezone)
        quota = await daily_quota(repos, ai)
        lines = ["🤖 <b>مصرف AI</b>"]
        for label, since in (
            ("امروز (روز سهمیه)", today),
            ("۷ روز", ctx.now() - timedelta(days=7)),
        ):
            usage = await repos.ai_runs.usage(since)
            calls = sum(u.calls for u in usage)
            tokens_in = sum(u.input_tokens for u in usage)
            tokens_out = sum(u.output_tokens for u in usage)
            cost = sum(u.cost_usd for u in usage)
            lines.append(
                f"\n<b>{label}</b>: {fa(calls)} درخواست · ورودی {fa(tokens_in)} · "
                f"خروجی {fa(tokens_out)} توکن · برآورد هزینه ${cost:.4f}"
            )
            for u in usage:
                bad = f" ({fa(u.failed)} ناموفق)" if u.failed else ""
                lines.append(f"• {esc(u.operation)}: {fa(u.calls)}{bad}")
        used = await repos.ai_runs.count_since(today)
        lines.append(f"\nسهمیهٔ امروز: {fa(used)} از {fa(quota)}")
        lines.append(
            "هزینه فقط برآورد است (قیمت‌های pipeline.yaml)؛ لایهٔ رایگان Gemini پولی نمی‌گیرد."
        )
        return "\n".join(lines)

    async def live(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        from wanger_sports.domain.matches import LIVE, tehran_time
        from wanger_sports.services.sports_data import fa_team

        codes = list(self._cfg.pipeline.sports_data.competitions)
        now = ctx.now()
        matches = await repos.sports_data.scheduled_between(
            now - timedelta(hours=3), now + timedelta(hours=1), codes
        )
        lines = [
            "🔴 <b>نتایج زنده</b>",
            "نتیجهٔ لحظه‌ای در پلن رایگان football-data.org نیست (با تأخیر است) و ربات "
            "حدس نمی‌زند؛ این‌ها آخرین داده‌های ذخیره‌شده‌اند:",
        ]
        shown = 0
        for m in matches:
            home = await fa_team(repos, m.home_name, m.home_short)
            away = await fa_team(repos, m.away_name, m.away_short)
            score = (
                f" {fa(m.home_score)}-{fa(m.away_score)}"
                if m.home_score is not None and m.away_score is not None
                else ""
            )
            mark = "🔴" if m.status == LIVE else "•"
            lines.append(f"{mark} {tehran_time(m.scheduled_at)} {esc(home)} – {esc(away)}{score}")
            shown += 1
        if not shown:
            lines.append("بازی‌ای در این ساعت‌ها ذخیره نشده.")
        return "\n".join(lines)

    async def recommend(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        from wanger_sports.services.insights import InsightsService

        return await InsightsService(self._cfg).recommend_text(repos, ctx.now(), args)

    async def rules(self, repos: Repositories, ctx: RunContext, sender: int, args: str) -> str:
        rules = self._cfg.rules.rules
        if not rules:
            return "قاعده‌ای در config/rules.yaml نیست."
        lines = ["📏 <b>قواعد سردبیری</b> (config/rules.yaml)"]
        for r in rules:
            mark = "✅" if r.enabled else "⏹"
            actions = ", ".join(f"{k}={v}" for k, v in r.then.items())
            lines.append(f"{mark} <b>{esc(r.name)}</b>\n   اگر {esc(r.when)} → {esc(actions)}")
        lines.append("\nقواعد فقط سخت‌گیرتر می‌کنند؛ قواعد ایمنی همیشه اول اجرا می‌شوند.")
        return "\n".join(lines)
