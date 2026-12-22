"""Status, statistics and health (``/status``, ``/stats``, ``/failed``, ``/post``, ``/health``).
Read-only."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from wanger_rapnews import PHASE, __version__
from wanger_rapnews.bot import texts
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.heartbeat import Heartbeat, age, alive
from wanger_rapnews.core.telegram_html import esc
from wanger_rapnews.core.text import to_persian_digits, truncate
from wanger_rapnews.destinations import Destination, active_destinations
from wanger_rapnews.enums import JobStatus, PostStatus
from wanger_rapnews.ports import Clock
from wanger_rapnews.processing.review import ReviewService
from wanger_rapnews.publishing.edits import post_text
from wanger_rapnews.publishing.publisher import PAUSED_KEY
from wanger_rapnews.settings import ROLES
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
    ) -> None:
        self._db = db
        self._cfg = cfg
        self._clock = clock
        self._mode = telegram_mode
        self._ai = ai_provider
        self._redis_check = redis_check
        self._review = review

    async def status_text(self) -> str:
        now = self._clock.now()
        async with self._db.tx() as repos:
            paused = bool(await repos.settings.get(PAUSED_KEY, False))
            destinations = await active_destinations(repos, self._cfg)
            sources = await repos.channels.sources(active_only=True)
            counts = await repos.posts.status_counts()
            jobs = await repos.jobs.counts()
            pending_updates = await repos.updates.count_pending()
            beats = await heartbeats(repos)
            last = await repos.posts.last_published()
        lines = ["<b>🎤 وضعیت ربات اخبار رپ</b>"]
        lines.append("انتشار: ⏸ متوقف (پردازش ادامه دارد)" if paused else "انتشار: ▶️ فعال")
        lines.extend(destination_lines(destinations, self._cfg))
        lines.append(f"منابع فعال: {to_persian_digits(str(len(sources)))}")
        lines.append(f"دریافت به‌روزرسانی: {'وب‌هوک' if self._mode == 'webhook' else 'polling'}")
        lines.append(f"هوش مصنوعی: {'ندارد' if self._ai == 'none' else esc(self._ai)}")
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
        return "\n".join(lines)

    async def failed_text(self) -> str:
        async with self._db.tx() as repos:
            dead = await repos.jobs.by_status(JobStatus.DEAD, 15)
            failed_posts = await repos.posts.by_status(PostStatus.FAILED, 10)
            uncertain = await repos.posts.by_status(PostStatus.UNCERTAIN, 10)
        if not dead and not failed_posts and not uncertain:
            return "✅ کار ناموفقی نیست."
        lines = ["<b>⚠️ کارهای ناموفق</b>"]
        for job in dead:
            target = (
                f" پست <code>{job.telegram_post_id.hex[:8]}</code>" if job.telegram_post_id else ""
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
