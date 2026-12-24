"""Status, statistics and health (``/status``, ``/stats``, ``/failed``, ``/post``, ``/health``).
Read-only. Phase 2: public sources and their articles too, the AI's use of its daily budget and
every destination channel with its language (D-26)."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from wanger_rapnews import PHASE, __version__
from wanger_rapnews.ai.service import AI_ENABLED_KEY
from wanger_rapnews.bot import texts
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.heartbeat import Heartbeat, age, alive
from wanger_rapnews.core.telegram_html import esc
from wanger_rapnews.core.text import to_persian_digits, truncate
from wanger_rapnews.destinations import Destination, active_destinations
from wanger_rapnews.enums import ArticleStatus, JobStatus, PostStatus
from wanger_rapnews.ports import Clock
from wanger_rapnews.processing.review import ReviewService
from wanger_rapnews.publishing.edits import post_text
from wanger_rapnews.publishing.publisher import PAUSED_KEY
from wanger_rapnews.settings import ROLES
from wanger_rapnews.sources.collector import SOURCES_ENABLED_KEY
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.repositories import Repos, short_id

HEARTBEAT_KEY = "server.heartbeat"


def heartbeat_key(role: str) -> str:
    return f"{HEARTBEAT_KEY}.{role}"


def destination_lines(destinations: list[Destination], cfg: AppConfig) -> list[str]:
    """One line per channel and its language (D-26), or how to set the first one."""
    if not destinations:
        return ["مقصد: ⚠️ تعیین نشده (/setdestination)"]
    if len(destinations) == 1:
        d = destinations[0]
        return [f"مقصد: {esc(d.label)} — {esc(cfg.languages.describe(d.language))}"]
    lines = ["مقصدها:"]
    lines += [f"• {esc(cfg.languages.describe(d.language))}: {esc(d.label)}" for d in destinations]
    return lines


async def heartbeats(repos: Repos) -> dict[str, Heartbeat | None]:
    return {
        role: Heartbeat.from_value(await repos.settings.get(heartbeat_key(role))) for role in ROLES
    }


def _ago(seconds: float) -> str:
    if seconds < 60:
        return "همین الان"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{to_persian_digits(str(minutes))} دقیقه پیش"
    return f"{to_persian_digits(str(minutes // 60))} ساعت پیش"


class StatsService:
    def __init__(
        self,
        db: Database,
        cfg: AppConfig,
        clock: Clock,
        *,
        telegram_mode: str,
        ai_provider: str,
        redis_check: Callable[[], Awaitable[str]] | None = None,
        review: ReviewService | None = None,
        ai_calls_today: Callable[[], Awaitable[int]] | None = None,
        ai_note: str | None = None,
    ) -> None:
        self._db = db
        self._cfg = cfg
        self._clock = clock
        self._mode = telegram_mode
        self._ai = ai_provider
        self._redis_check = redis_check
        self._review = review
        #: Phase 2: the AI calls of the provider's quota day (the daily budget, D-21), and why
        #: there is no AI (a missing key …)
        self._ai_calls_today = ai_calls_today
        self._ai_note = ai_note

    async def status_text(self, *, own_update: int | None = None) -> str:
        """``own_update``: the ``/status`` request itself, never counted as waiting."""
        now = self._clock.now()
        async with self._db.tx() as repos:
            paused = bool(await repos.settings.get(PAUSED_KEY, False))
            destinations = await active_destinations(repos, self._cfg)
            sources = await repos.channels.sources(active_only=True)
            counts = await repos.posts.status_counts()
            jobs = await repos.jobs.counts()
            pending_updates = await repos.updates.count_pending(exclude=own_update)
            beats = await heartbeats(repos)
            last = await repos.posts.last_published()
            # Phase 2: public sources and their articles
            public = await repos.sources.all(active_only=True)
            article_counts = await repos.articles.status_counts()
            sources_on = bool(await repos.settings.get(SOURCES_ENABLED_KEY, True))
            ai_on = bool(await repos.settings.get(AI_ENABLED_KEY, True))
        lines = ["<b>🎤 وضعیت ربات اخبار رپ</b>"]
        lines.append("انتشار: ⏸ متوقف (پردازش ادامه دارد)" if paused else "انتشار: ▶️ فعال")
        lines.extend(destination_lines(destinations, self._cfg))
        lines.append(f"منابع فعال: {to_persian_digits(str(len(sources)))}")
        lines.append(f"دریافت به‌روزرسانی: {'وب‌هوک' if self._mode == 'webhook' else 'polling'}")
        ai_line = f"هوش مصنوعی: {'ندارد' if self._ai == 'none' else esc(self._ai)}"
        if self._ai == "none" and self._ai_note:
            ai_line += f" ({esc(self._ai_note)})"
        elif not ai_on:
            ai_line += " · ⏸ خاموش (/settings ai on)"
        if self._ai != "none" and self._ai_calls_today is not None:
            used = await self._ai_calls_today()
            budget = self._cfg.pipeline.ai.max_calls_per_day
            ai_line += (
                f" · امروز {to_persian_digits(str(used))} از {to_persian_digits(str(budget))}"
            )
        lines.append(ai_line)
        failing = sum(1 for s in public if s.consecutive_failures)
        sources_line = f"منابع عمومی (سایت و RSS): {to_persian_digits(str(len(public)))} فعال"
        if failing:
            sources_line += f" · ⚠️ {to_persian_digits(str(failing))} با خطا"
        if not sources_on:
            sources_line += " · ⏸ خواندن خاموش (/settings)"
        lines.append(sources_line)
        queue = [
            (PostStatus.BUFFERED, "آلبوم در انتظار"),
            (PostStatus.RECEIVED, "در صف پردازش"),
            (PostStatus.PROCESSING, "در حال پردازش"),
            (PostStatus.PENDING_REVIEW, "منتظر تأیید"),
            (PostStatus.APPROVED, "در صف انتشار"),
            (PostStatus.UNCERTAIN, "نامعلوم"),
        ]
        lines.append(
            "صف: "
            + " · ".join(
                f"{label} {to_persian_digits(str(counts.get(s.value, 0)))}" for s, label in queue
            )
        )
        article_queue = [
            (ArticleStatus.RECEIVED, "در صف"),
            (ArticleStatus.PROCESSING, "در حال پردازش"),
            (ArticleStatus.PENDING_REVIEW, "منتظر تأیید"),
            (ArticleStatus.APPROVED, "در صف انتشار"),
        ]
        if any(article_counts.get(s.value) for s, _ in article_queue):
            lines.append(
                "خبرهای سایت‌ها: "
                + " · ".join(
                    f"{label} {to_persian_digits(str(article_counts.get(s.value, 0)))}"
                    for s, label in article_queue
                )
            )
        dead = jobs.get(JobStatus.DEAD.value, 0)
        if dead:
            lines.append(f"⚠️ کار ناموفق: {to_persian_digits(str(dead))} (/failed)")
        if pending_updates:
            lines.append(f"به‌روزرسانی پردازش‌نشده: {to_persian_digits(str(pending_updates))}")
        fallback = self._cfg.pipeline.worker.fallback_after_minutes
        for role in ROLES:
            beat = beats[role]
            seen = age(beat, now)
            if beat is None or seen is None:
                lines.append(f"{role}: — (اجرای زمان‌بندی‌شده با GitHub Actions)")
            else:
                mark = "✅" if alive(beat, now, fallback) else "⚠️ خاموش"
                lines.append(f"{role}: {mark} {esc(beat.host)} — {_ago(seen.total_seconds())}")
        if last and last.published_at:
            lines.append(f"آخرین انتشار: {_ago((now - last.published_at).total_seconds())}")
        lines.append(f"نسخه {__version__} · فاز {to_persian_digits(str(PHASE))}")
        return "\n".join(lines)

    async def stats_text(self) -> str:
        now = self._clock.now()
        async with self._db.tx() as repos:
            day = await repos.posts.status_counts(now - timedelta(days=1))
            week = await repos.posts.status_counts(now - timedelta(days=7))
            sent_week = await repos.published.count_sent_since(now - timedelta(days=7))
            per_source = await repos.posts.counts_by_source(now - timedelta(days=7))
            channels = {c.chat_id: c for c in await repos.channels.sources()}
            # Phase 2: public sources' articles
            article_day = await repos.articles.status_counts(now - timedelta(days=1))
            article_week = await repos.articles.status_counts(now - timedelta(days=7))
            per_public = await repos.articles.counts_by_source(now - timedelta(days=7))
            public = {s.id: s for s in await repos.sources.all()}

        def row(counts: dict[str, int]) -> str:
            total = sum(counts.values())
            return (
                f"کل {to_persian_digits(str(total))} · منتشر "
                f"{to_persian_digits(str(counts.get('published', 0)))} · تکراری "
                f"{to_persian_digits(str(counts.get('ignored_duplicate', 0)))} · ردشده "
                f"{to_persian_digits(str(counts.get('rejected', 0)))} · منتظر "
                f"{to_persian_digits(str(counts.get('pending_review', 0)))}"
            )

        lines = [
            "<b>📊 آمار</b>",
            f"۲۴ ساعت: {row(day)}",
            f"۷ روز: {row(week)}",
            f"پیام‌های فرستاده‌شده در ۷ روز: {to_persian_digits(str(sent_week))}",
        ]
        if per_source:
            lines.append("\n<b>منابع (۷ روز)</b>")
            for chat_id, counts in sorted(per_source.items(), key=lambda kv: -sum(kv[1].values())):
                channel = channels.get(chat_id)
                name = (
                    f"@{channel.username}"
                    if channel and channel.username
                    else (channel.title if channel and channel.title else str(chat_id))
                )
                lines.append(f"• {esc(name)}: {row(counts)}")

        def article_row(counts: dict[str, int]) -> str:
            return (
                f"{row(counts)} · نامرتبط "
                f"{to_persian_digits(str(counts.get('ignored_irrelevant', 0)))}"
            )

        if sum(article_week.values()):
            lines.append("\n<b>خبرهای سایت‌ها و RSS</b>")
            lines.append(f"۲۴ ساعت: {article_row(article_day)}")
            lines.append(f"۷ روز: {article_row(article_week)}")
            for source_id, counts in sorted(
                per_public.items(), key=lambda kv: -sum(kv[1].values())
            ):
                source = public.get(source_id)
                name = source.name if source is not None else f"#{source_id}"
                lines.append(f"• {esc(name)}: {article_row(counts)}")
        return "\n".join(lines)

    async def failed_text(self) -> str:
        async with self._db.tx() as repos:
            dead = await repos.jobs.by_status(JobStatus.DEAD, 15)
            failed_posts = await repos.posts.by_status(PostStatus.FAILED, 10)
            uncertain = await repos.posts.by_status(PostStatus.UNCERTAIN, 10)
            failed_articles = await repos.articles.by_status(ArticleStatus.FAILED, 10)
            uncertain_articles = await repos.articles.by_status(ArticleStatus.UNCERTAIN, 10)
        if not (dead or failed_posts or uncertain or failed_articles or uncertain_articles):
            return "✅ کار ناموفقی نیست."
        lines = ["<b>⚠️ کارهای ناموفق</b>"]
        for job in dead:
            target = (
                f" پست <code>{job.telegram_post_id.hex[:8]}</code>"
                if job.telegram_post_id
                else f" خبر <code>{job.article_id.hex[:8]}</code>"
                if job.article_id
                else ""
            )
            lines.append(f"• {esc(job.kind)}{target}: {esc(truncate(job.last_error or '-', 120))}")
        for post in failed_posts:
            lines.append(
                f"• پست ناموفق <code>{short_id(post.id)}</code> — /retry {short_id(post.id)}"
            )
        for post in uncertain:
            lines.append(
                f"• نامعلوم <code>{short_id(post.id)}</code> "
                "(شاید منتشر شده؛ دوباره فرستاده نمی‌شود)"
            )
        for article in failed_articles:
            sid = short_id(article.id)
            lines.append(f"• خبر ناموفق <code>{sid}</code> — /retry {sid}")
        for article in uncertain_articles:
            lines.append(
                f"• خبر نامعلوم <code>{short_id(article.id)}</code> "
                "(شاید منتشر شده؛ دوباره فرستاده نمی‌شود)"
            )
        return "\n".join(lines)

    async def article_report(self, article_id: uuid.UUID) -> str:
        """``/post <id>`` of a public-source item: what it is, where it goes, what happened."""
        async with self._db.tx() as repos:
            article = await repos.articles.get(article_id)
            if article is None:
                return "خبری با این شناسه پیدا نشد."
            logs = await repos.logs.for_article(article.id)
            sent = await repos.published.for_article(article.id)
            source = await repos.sources.get(article.source_id) if article.source_id else None
        status = texts.STATUS_FA.get(article.status, article.status)
        origin = {"feed": "RSS", "web": "صفحهٔ وب", "manual": "/publish ادمین"}
        lines = [
            f"<b>📰 خبر <code>{short_id(article.id)}</code></b>",
            f"وضعیت: {esc(status)}"
            + (f" — {esc(article.status_reason)}" if article.status_reason else ""),
            f"منبع: {esc(source.name if source else (article.site_name or '-'))} · "
            f"{esc(origin.get(article.origin, article.origin))}",
            f"کانال: {esc(self._cfg.languages.describe(article.scene))} · زبان متن: "
            f"{esc(article.language or '-')}",
            f"لینک: {esc(article.url)}",
            f"عنوان: {esc(truncate(article.title, 200))}",
        ]
        if article.mode_used:
            lines.append(f"حالت: {esc(texts.MODE_FA.get(article.mode_used, article.mode_used))}")
        reasons = (article.review or {}).get("reasons") or []
        if reasons:
            lines.append("دلیل بازبینی: " + esc(" · ".join(str(r) for r in reasons)))
        if sent:
            lines.append("\n<b>پیام‌های ربات</b>")
            for row in sent:
                ids = ", ".join(str(i) for i in row.destination_message_ids or []) or "-"
                lines.append(f"• {esc(row.kind)}: {esc(row.status)} [{ids}]")
        if logs:
            lines.append("\n<b>رویدادها</b>")
            for entry in sorted(logs, key=lambda e: e.id)[-40:]:
                when = entry.created_at.strftime("%m-%d %H:%M:%S")
                lines.append(f"• {when} {esc(entry.event)}")
        return "\n".join(lines)

    async def post_report(self, raw: str) -> str:
        if self._review is None:
            return "-"
        async with self._db.tx() as repos:
            post = await self._review.find(repos, raw)
            if isinstance(post, str):
                return post
            logs = await repos.logs.for_post(post.id, 40)
            sent = await repos.published.for_post(post.id)
        status = texts.STATUS_FA.get(post.processing_status, post.processing_status)
        lines = [
            f"<b>📄 پست <code>{short_id(post.id)}</code></b>",
            f"وضعیت: {status}" + (f" — {esc(post.status_reason)}" if post.status_reason else ""),
            f"منبع: {esc('@' + post.chat_username if post.chat_username else str(post.chat_id))}"
            f" · پیام {post.source_message_id}",
        ]
        if post.source_message_url:
            lines.append(f"لینک: {esc(post.source_message_url)}")
        if post.media:
            lines.append("رسانه: " + ", ".join(esc(str(m.get("type"))) for m in post.media))
        lines.append(f"متن: {esc(truncate(' '.join(post_text(post).split()), 200)) or '-'}")
        if sent:
            lines.append("\n<b>پیام‌های ربات</b>")
            for row in sent:
                ids = ", ".join(str(i) for i in row.destination_message_ids or []) or "-"
                lines.append(
                    f"• {esc(row.kind)} {esc(row.method or '')}: {esc(row.status)} [{ids}]"
                )
        if logs:
            lines.append("\n<b>رویدادها</b>")
            for entry in logs:
                when = entry.created_at.strftime("%m-%d %H:%M:%S")
                lines.append(f"• {when} {esc(entry.event)}")
        return "\n".join(lines)

    async def health(self) -> tuple[bool, dict[str, Any]]:
        """For ``GET /health``: (healthy, body). Never contains a secret."""
        body: dict[str, Any] = {"version": __version__, "phase": PHASE, "mode": self._mode}
        ok = True
        try:
            async with self._db.tx() as repos:
                now = self._clock.now()
                beats = await heartbeats(repos)
                body["paused"] = bool(await repos.settings.get(PAUSED_KEY, False))
                body["heartbeats"] = {
                    role: (
                        int(seen.total_seconds()) if (seen := age(beat, now)) is not None else None
                    )
                    for role, beat in beats.items()
                }
            body["database"] = "ok"
        except Exception as exc:
            ok = False
            body["database"] = f"error: {type(exc).__name__}"
        body["redis"] = await self._redis_check() if self._redis_check else "disabled"
        body["status"] = "ok" if ok else "error"
        return ok, body
