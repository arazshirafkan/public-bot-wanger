"""Phase 5 reports for the admins (spec §11, docs/DECISIONS.md D-45, D-46): ``/analytics
[days]``, ``/sourcehealth`` and the weekly report. Read-only: every number comes from the
database (published items, sends, logs, ``ai_runs``, ``source_health``) — nothing is estimated,
and nothing here reaches a channel.

The weekly report goes to every admin once a week, at ``weekly.weekday`` / ``weekly.time`` in
the admins' time zone (the default language's ``timezone``); ``/weekly`` shows it at any time.
D-59: each part to each admin is its own claim → send → record (``weekly:<week>:<admin>:<part>``),
so a send error is tried again and no admin ever gets a part twice.
"""

from __future__ import annotations

import logging
import statistics
from collections import Counter
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from wanger_rapnews.bot import texts
from wanger_rapnews.bot.notify import Notifier, split_reply
from wanger_rapnews.channel_settings import DestinationConfig
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.telegram_html import esc
from wanger_rapnews.core.text import to_persian_digits, truncate
from wanger_rapnews.destinations import every_active
from wanger_rapnews.enums import (
    ArticleStatus,
    EntityKind,
    PostStatus,
    SendKind,
    SendStatus,
    Verification,
)
from wanger_rapnews.ports import Clock
from wanger_rapnews.processing.digest import date_text
from wanger_rapnews.publishing.planner import SendOp
from wanger_rapnews.publishing.publisher import PublishService
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Article, PublishedPost, TelegramPost
from wanger_rapnews.storage.repositories import Repos
from wanger_rapnews.workers.errors import Deferred

log = logging.getLogger("wanger_rapnews.reports")

#: /settings weekly on|off
WEEKLY_ENABLED_KEY = "weekly.enabled"
#: the ISO week ("2026-W52") whose report went out
WEEKLY_LAST_KEY = "weekly.last"
#: D-59: the week's report as it is being sent ({"week", "parts", "at"}): every retry sends
#: these same parts, so a part's number always means the same text
WEEKLY_PARTS_KEY = "weekly.parts"


def weekly_key(week: str, admin_id: int, index: int) -> str:
    """D-59: one part of one week's report to one admin."""
    return f"weekly:{week}:{admin_id}:{index}"


#: the log events the review numbers come from (processing/review.py, article_review.py)
REVIEW_EVENTS = (
    "pending_review",
    "approved_by_admin",
    "approved_semi_auto",
    "rejected_by_admin",
    "approved",
)


def fa(n: int | float) -> str:
    return to_persian_digits(f"{n:g}" if isinstance(n, float) else str(n))


def ago_fa(seconds: float) -> str:
    """«۱۰ دقیقه پیش», «۳ ساعت پیش», «۲ روز پیش»."""
    minutes = int(max(0, seconds) // 60)
    if minutes < 1:
        return "همین حالا"
    if minutes < 60:
        return f"{fa(minutes)} دقیقه پیش"
    if minutes < 48 * 60:
        return f"{fa(minutes // 60)} ساعت پیش"
    return f"{fa(minutes // (24 * 60))} روز پیش"


def _minutes(values: list[float]) -> str:
    if not values:
        return "-"
    ordered = sorted(values)
    p90 = ordered[min(len(ordered) - 1, round(0.9 * (len(ordered) - 1)))]
    return (
        f"میانه {fa(round(statistics.median(ordered), 1))} دقیقه · "
        f"۹۰٪ زیر {fa(round(p90, 1))} دقیقه"
    )


def _top(counter: Counter[str], labels: dict[str, str], limit: int) -> str:
    if not counter:
        return "-"
    return " · ".join(f"{labels.get(k, k)} {fa(v)}" for k, v in counter.most_common(limit))


class ReportService:
    def __init__(
        self,
        db: Database,
        cfg: AppConfig,
        clock: Clock,
        notifier: Notifier,
        publisher: PublishService | None = None,
    ) -> None:
        self._db = db
        self._cfg = cfg
        self._clock = clock
        self._notifier = notifier
        #: D-59: the claim → send → record of each part (None: the scheduler sends nothing)
        self._publisher = publisher

    @property
    def _zone(self) -> str:
        """The admins' time zone: the default language's."""
        return self._cfg.languages.pack(None).timezone

    # ---------------------------------------------------------------- /analytics
    async def analytics_text(self, days: int | None = None) -> str:
        cfg = self._cfg.pipeline.analytics
        days = min(max(1, days or cfg.default_days), cfg.max_days)
        now = self._clock.now()
        async with self._db.tx() as repos:
            body = await self._analytics_lines(repos, now - timedelta(days=days), now)
        return "\n".join([f"<b>📈 آمار {fa(days)} روز گذشته</b>", *body])

    async def _other_channel(self, repos: Repos, chat_id: int) -> tuple[str, str]:
        """A chat that is not an active main channel, by its name and language — never a bare
        number when the bot knows the channel."""
        channel = await repos.channels.by_chat_id(chat_id)
        if channel is None:
            return str(chat_id), ""
        name = f"@{channel.username}" if channel.username else (channel.title or str(chat_id))
        settings = DestinationConfig.of(
            await repos.channels.destination_settings(channel.id),
            self._cfg.pipeline.defaults.destination,
        )
        language = self._cfg.languages.describe(settings.default_language)
        routed = await repos.routes.for_channel(channel.id) is not None
        return name, f" ({language}، {'کانال مسیر' if routed else 'مقصد قبلی'})"

    async def _analytics_lines(self, repos: Repos, start: datetime, now: datetime) -> list[str]:
        top = self._cfg.pipeline.analytics.top
        posts = await repos.reports.published_posts(start)
        articles = await repos.reports.published_articles(start)
        items: list[TelegramPost | Article] = [*posts, *articles]
        by_chat = await repos.reports.sent_by_chat(start)
        destinations = {d.channel.chat_id: d for d in await every_active(repos, self._cfg)}
        logs = await repos.reports.log_counts(REVIEW_EVENTS, start)
        corrections = await repos.corrections.counts_since(start)
        ai = await repos.reports.ai_usage(start)
        pending_posts = await repos.posts.count_status(PostStatus.PENDING_REVIEW)
        pending_articles = await repos.articles.count_status(ArticleStatus.PENDING_REVIEW)
        channels = {c.chat_id: c for c in await repos.channels.sources()}
        public = {s.id: s for s in await repos.sources.all()}

        lines = [
            f"منتشرشده: {fa(len(items))} خبر (پست کانال‌ها {fa(len(posts))} · "
            f"سایت‌ها و RSS {fa(len(articles))})"
        ]
        if by_chat:
            lines.append("\n<b>کانال‌های مقصد</b>")
            for chat_id, kinds in sorted(by_chat.items(), key=lambda kv: -sum(kv[1].values())):
                target = destinations.get(chat_id)
                name = (
                    f"@{target.channel.username}"
                    if target is not None and target.channel.username
                    else str(chat_id)
                )
                language = f" ({self._cfg.languages.describe(target.language)})" if target else ""
                if target is None:  # a routed channel (D-47) or a former main channel
                    name, language = await self._other_channel(repos, chat_id)
                news = kinds.get(SendKind.POST.value, 0) + kinds.get(SendKind.ARTICLE.value, 0)
                extra = [
                    f"{label} {fa(kinds[k])}"
                    for k, label in (
                        (SendKind.CORRECTION.value, "اصلاحیه"),
                        (SendKind.DAILY.value, "گزارش روزانه"),
                        (SendKind.EDIT.value, "ویرایش"),
                        (SendKind.ROUTED.value, "نسخهٔ کانال مسیر"),  # Phase 6 (D-47)
                    )
                    if kinds.get(k)
                ]
                lines.append(
                    f"• {esc(name)}{esc(language)}: {fa(news)} پیام خبر"
                    + (f" · {' · '.join(extra)}" if extra else "")
                )
        categories: Counter[str] = Counter()
        for item in items:
            for name in (item.classification or {}).get("categories") or []:
                categories[str(name)] += 1
        lines.append(f"\nدسته‌ها: {_top(categories, texts.CATEGORY_FA, top)}")
        lines_by: Counter[str] = Counter(
            str(item.verification or Verification.UNVERIFIED.value) for item in items
        )
        lines.append(
            "📌 وضعیت: "
            + _top(lines_by, {v.value: v.label_fa for v in Verification}, len(Verification))
        )
        breaking = sum(1 for item in items if item.breaking_at is not None)
        lines.append(f"🚨 خبر فوری: {fa(breaking)}")
        lines.append(
            "\n<b>بازبینی</b>\n"
            f"منتظر بازبینی شد: {fa(logs.get('pending_review', 0))} · تأیید ادمین "
            f"{fa(logs.get('approved_by_admin', 0))} · نیمه‌خودکار "
            f"{fa(logs.get('approved_semi_auto', 0))} · رد "
            f"{fa(logs.get('rejected_by_admin', 0))} · "
            f"خودکار {fa(logs.get('approved', 0))}\n"
            f"الان منتظر: {fa(pending_posts + pending_articles)}"
        )
        if corrections:
            lines.append("✏️ اصلاحیه‌ها: " + _top(Counter(corrections), texts.CORRECTION_KIND_FA, 10))
        delays = [
            (item.published_at - item.created_at).total_seconds() / 60
            for item in posts
            if item.published_at is not None
        ]
        lines.append(f"⏱ رسیدن تا انتشار (پست کانال‌ها): {_minutes(delays)}")
        article_delays = [
            (item.published_at - item.created_at).total_seconds() / 60
            for item in articles
            if item.published_at is not None
        ]
        if article_delays:
            lines.append(f"⏱ رسیدن تا انتشار (سایت‌ها): {_minutes(article_delays)}")
        if ai:
            calls = sum(v[0] for v in ai.values())
            failed = sum(v[1] for v in ai.values())
            cost = sum(v[2] for v in ai.values())
            busiest = ", ".join(
                f"{esc(op)} {fa(v[0])}" for op, v in sorted(ai.items(), key=lambda kv: -kv[1][0])
            )
            lines.append(
                f"\n🤖 هوش مصنوعی: {fa(calls)} فراخوانی ({fa(failed)} ناموفق) · "
                f"هزینهٔ گزارش‌شده ${cost:.4f}\n  ↳ {busiest}"
            )
        sources: Counter[str] = Counter()
        for post in posts:
            channel = channels.get(post.chat_id)
            username = post.chat_username or (channel.username if channel else None)
            title = (channel.title if channel else None) or str(post.chat_id)
            sources[f"@{username}" if username else title] += 1
        for article in articles:
            source = public.get(article.source_id) if article.source_id else None
            sources[source.name if source else (article.site_name or "-")] += 1
        if sources:
            lines.append(
                "\n<b>منابع پرخبر</b>\n"
                + " · ".join(f"{esc(k)} {fa(v)}" for k, v in sources.most_common(top))
            )
        return lines

    # ---------------------------------------------------------------- /sourcehealth
    async def source_health_text(self, *, warnings_only: bool = False) -> str:
        cfg = self._cfg.pipeline.source_health
        now = self._clock.now()
        since = now - timedelta(days=cfg.window_days)
        silent = timedelta(days=cfg.silent_days)
        async with self._db.tx() as repos:
            channels = await repos.channels.sources()
            activity = await repos.reports.channel_activity(since)
            last_post = await repos.reports.last_post_at()
            sites = await repos.sources.all()
            stats = await repos.reports.fetch_stats(since)
            last_ok = await repos.reports.last_ok_fetch()
            last_item = await repos.reports.last_item_at()
        lines: list[str] = []
        warned = 0
        channel_lines: list[str] = []
        for channel in channels:
            name = f"@{channel.username}" if channel.username else (channel.title or "")
            name = name or str(channel.chat_id)
            if not channel.active:
                if not warnings_only:
                    channel_lines.append(f"• ⛔️ {esc(name)} — غیرفعال")
                continue
            received, published = activity.get(channel.chat_id, (0, 0))
            last = last_post.get(channel.chat_id)
            quiet = last is None or now - last > silent
            mark = "💤" if quiet else "✅"
            warned += quiet
            if warnings_only and not quiet:
                continue
            seen = (
                f"آخرین پست: {ago_fa((now - last).total_seconds())}" if last else "هنوز پستی نیامده"
            )
            channel_lines.append(
                f"• {mark} {esc(name)} — {seen} · {fa(cfg.window_days)} روز: {fa(received)} پست، "
                f"{fa(published)} منتشر"
            )
        site_lines: list[str] = []
        for site in sites:
            if not site.active:
                if not warnings_only:
                    site_lines.append(f"• ⛔️ {esc(site.name)} — غیرفعال")
                continue
            stat = stats.get(site.id)
            ok_at = last_ok.get(site.id)
            newest = last_item.get(site.id)
            failing = stat is not None and stat.streak >= cfg.failure_streak
            quiet = newest is None or now - newest > silent
            mark = "⚠️" if failing else ("💤" if quiet else "✅")
            warned += failing or quiet
            if warnings_only and not (failing or quiet):
                continue
            parts = [
                f"آخرین خواندن موفق: {ago_fa((now - ok_at).total_seconds())}"
                if ok_at
                else "هنوز خواندن موفقی نداشته"
            ]
            if stat is not None and stat.fetches:
                rate = round(100 * (stat.fetches - stat.failures) / stat.fetches)
                parts.append(
                    f"{fa(cfg.window_days)} روز: {fa(rate)}٪ موفق ({fa(stat.failures)} خطا از "
                    f"{fa(stat.fetches)}) · {fa(stat.new_items)} خبر تازه"
                )
            if failing and stat is not None:
                parts.append(f"{fa(stat.streak)} خطای پشت‌سرهم")
                if stat.last_error:
                    parts.append(f"خطا: {esc(truncate(stat.last_error, 80))}")
            elif quiet:
                parts.append(
                    f"آخرین خبر: {ago_fa((now - newest).total_seconds())}"
                    if newest
                    else "هنوز خبری نیاورده"
                )
            site_lines.append(f"• {mark} {esc(site.name)} — " + " · ".join(parts))
        limit = cfg.list_limit
        if channel_lines:
            lines += ["<b>کانال‌های تلگرام</b>", *channel_lines[:limit]]
        if site_lines:
            lines += ["<b>سایت‌ها و RSS</b>", *site_lines[:limit]]
        if warnings_only:
            return "\n".join(lines) if lines else "✅ همهٔ منابع سالم‌اند."
        if not lines:
            return "هنوز هیچ منبعی اضافه نشده است."
        head = f"<b>🩺 سلامت منابع</b> ({fa(cfg.window_days)} روز) — " + (
            f"⚠️ {fa(warned)} منبع نیاز به توجه دارد" if warned else "همه سالم"
        )
        legend = (
            f"\n✅ سالم · 💤 بیش از {fa(cfg.silent_days)} روز بی‌خبر · ⚠️ دست‌کم "
            f"{fa(cfg.failure_streak)} خطای پشت‌سرهم · ⛔️ غیرفعال"
        )
        return "\n".join([head, *lines, legend])

    # ---------------------------------------------------------------- the weekly report
    async def weekly_text(self) -> str:
        cfg = self._cfg.pipeline.weekly
        now = self._clock.now()
        start = now - timedelta(days=7)
        pack = self._cfg.languages.pack(None)
        zone = ZoneInfo(self._zone)
        async with self._db.tx() as repos:
            body = await self._analytics_lines(repos, start, now)
            top_lines: list[str] = []
            artist_lines: list[str] = []
            diss_count = 0
            work_count = 0
            for target in await every_active(repos, self._cfg):
                scene = target.language
                label = self._cfg.languages.describe(scene)
                for i, event in enumerate(await repos.reports.top_events(start, scene, cfg.top), 1):
                    status = Verification(event.verification or Verification.UNVERIFIED.value)
                    if status is Verification.CONFLICTING:
                        status_text = "⚠️ متناقض (نزد ادمین‌ها)"
                    else:
                        status_text = status.label_fa
                    top_lines.append(
                        f"{fa(i)}. [{esc(label)}] {esc(truncate(event.title, 90))} — اهمیت "
                        f"{fa(int(event.importance or 0))} · 📌 {status_text}"
                    )
                mentions = await repos.rap.mentions(scene, start, now, include_end=True)
                artists = sorted(
                    (m for m in mentions if m[0] == EntityKind.ARTIST.value),
                    key=lambda m: (-m[2], m[1]),
                )[: cfg.top]
                names = await repos.rap.entity_names([(m[0], m[1]) for m in artists])
                if artists:
                    artist_lines.append(
                        f"[{esc(label)}] "
                        + " · ".join(
                            f"{esc(names.get((m[0], m[1]), '?'))} ({fa(m[2])} منبع)"
                            for m in artists
                        )
                    )
                diss_count += sum(
                    1 for d in await repos.rap.disses(scene, limit=200) if d.first_seen_at >= start
                )
                work_count += sum(
                    1 for w in await repos.rap.recent_works(scene, 200) if w.last_seen_at >= start
                )
        health = await self.source_health_text(warnings_only=True)
        first = start.astimezone(zone).date()
        last = now.astimezone(zone).date()
        lines = [
            f"<b>🗓 گزارش هفتگی ربات اخبار رپ</b>\n{date_text(first, pack)} تا "
            f"{date_text(last, pack)}",
            *body,
        ]
        if top_lines:
            lines += ["\n<b>مهم‌ترین خبرهای هفته</b>", *top_lines]
        if artist_lines:
            lines += ["\n<b>هنرمندان پرخبر</b> (منبع‌های مستقل)", *artist_lines]
        lines.append(
            f"\n🎤 آثار تازه یا به‌روزشده: {fa(work_count)} · 🥊 دیس و بیف تازه: {fa(diss_count)}"
        )
        lines += ["\n<b>🩺 سلامت منابع</b>", health]
        lines.append("\nجزئیات: /analytics · /sourcehealth · /trending · /releases · /disses")
        return "\n".join(lines)

    async def weekly_tick(self) -> str:
        """The scheduler's step: once per ISO week, at its day and time (the admins' zone).

        D-59: every part to every admin under its own claim (``weekly:<week>:<admin>:<part>``,
        kind ``report``). A part Telegram refused is tried again ``weekly.retry_minutes`` later
        (``publish.max_attempts`` in all) while the week lasts, an admin's parts in order; one
        whose outcome is unknown (a timeout, a crash mid-send) is never sent again. The week is
        done — ``weekly.last`` — when nothing waits."""
        cfg = self._cfg.pipeline.weekly
        if not cfg.enabled:
            return "off"
        if self._publisher is None or not self._publisher.can_send:
            return "no_bot_token"  # nothing marked: the server sends it
        now = self._clock.now()
        local = now.astimezone(ZoneInfo(self._zone))
        year, week, _ = local.isocalendar()
        key = f"{year}-W{week:02d}"
        async with self._db.tx() as repos:
            if not await repos.settings.get(WEEKLY_ENABLED_KEY, True):
                return "off"
            if await repos.settings.get(WEEKLY_LAST_KEY) == key:
                return "sent"
            stored = await repos.settings.get(WEEKLY_PARTS_KEY)
        started = isinstance(stored, dict) and stored.get("week") == key
        if not started and (
            local.isoweekday() != cfg.weekday or local.strftime("%H:%M") < cfg.time
        ):
            return "not_due"
        if isinstance(stored, dict) and started:
            parts = [str(part) for part in stored.get("parts") or []]
        else:
            parts = split_reply(await self.weekly_text())
            async with self._db.tx() as repos:
                await repos.settings.set(
                    WEEKLY_PARTS_KEY, {"week": key, "parts": parts, "at": now.isoformat()}, now
                )
        try:
            states = await self._send_week(key, parts, now)
        except Deferred:
            return "busy"  # a 429 or a claim held elsewhere: the next tick goes on
        if states.get("wait"):
            return f"waiting:{key}"
        async with self._db.tx() as repos:
            await repos.settings.set(WEEKLY_LAST_KEY, key, self._clock.now())
            await repos.logs.add(
                "weekly_report_sent",
                self._clock.now(),
                level="info" if set(states) <= {"sent"} else "warning",
                week=key,
                parts=len(parts),
                counts=dict(states),
            )
        return f"sent:{key}"

    async def _send_week(self, week: str, parts: list[str], now: datetime) -> Counter[str]:
        """Each admin's parts in order: «sent», «uncertain» and «failed» (out of attempts) are
        final; «wait» — refused, tried again later — holds that admin's later parts too."""
        assert self._publisher is not None
        states: Counter[str] = Counter()
        for admin in self._notifier.admins:
            for index, part in enumerate(parts):
                key = weekly_key(week, admin, index)
                state = await self._part_state(key, now)
                if state == "todo":
                    await self._publisher.send_op(
                        key,
                        _admin_message(admin, part),
                        None,
                        SendKind.REPORT,
                        admin,
                        None,
                        None,
                        {"weekly": week, "part": index, "parts": len(parts)},
                    )
                    state = await self._part_state(key, now, just_sent=True)
                if state == "wait":
                    states["wait"] += len(parts) - index  # this one and the ones after it
                    break
                states[state] += 1
        return states

    async def _part_state(self, key: str, now: datetime, *, just_sent: bool = False) -> str:
        async with self._db.tx() as repos:
            row: PublishedPost | None = await repos.published.get(key)
        if row is None:
            return "todo"
        if row.status == SendStatus.FAILED.value:
            if row.attempts >= self._cfg.pipeline.publish.max_attempts:
                return "failed"
            retry = timedelta(minutes=self._cfg.pipeline.weekly.retry_minutes)
            return "wait" if just_sent or now - row.updated_at < retry else "todo"
        if row.status == SendStatus.CLAIMED.value:
            return "todo"  # send_op: held elsewhere (Deferred), or the sweep makes it «uncertain»
        return row.status  # sent | uncertain

    async def send_weekly(self) -> int:
        """``/weekly send``: the admins asked for it now — every admin, no claims."""
        text = await self.weekly_text()
        sent = 0
        for part in split_reply(text):
            sent += len(await self._notifier.send(part, everyone=True))
        return sent


def _admin_message(chat_id: int, text: str) -> SendOp:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    return SendOp("sendMessage", payload, "text", "text", text)
