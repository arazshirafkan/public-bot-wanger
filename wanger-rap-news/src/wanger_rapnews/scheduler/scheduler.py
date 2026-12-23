"""The scheduler role: housekeeping that no update triggers.

- a send claimed longer ago than ``publish.stale_claim_minutes`` (a crash between "claim" and
  "record") becomes ``uncertain`` — never re-sent, the admins are told (core rule)
- jobs left ``running`` by a crashed worker go back to the queue
- webhook mode: the webhook is registered again when getWebhookInfo shows it missing (the
  GitHub Actions fallback removes it to read getUpdates while the server is down)
- old updates, logs and finished jobs are purged once a day
- Phase 5: ``steps`` — the daily brief and the weekly report (each due by its own clock)
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from wanger_rapnews.bot.notify import Notifier
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.telegram_client import TelegramError
from wanger_rapnews.enums import ArticleStatus, JobStatus, PostStatus, SendStatus
from wanger_rapnews.ports import BotApi, Clock
from wanger_rapnews.settings import Settings
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.repositories import short_id

log = logging.getLogger("wanger_rapnews.scheduler")

SCHEDULER_LOCK = "scheduler"
PURGE_KEY = "maintenance.last_purge"
WEBHOOK_CHECK_KEY = "telegram.webhook_checked"


def webhook_payload(settings: Settings, cfg: AppConfig) -> dict[str, Any]:
    """setWebhook with the secret Telegram sends back in X-Telegram-Bot-Api-Secret-Token."""
    if settings.webhook_secret is None or not settings.webhook_url:
        raise ValueError("webhook mode needs WEBHOOK_URL and WEBHOOK_SECRET")
    return {
        "url": settings.webhook_url,
        "secret_token": settings.webhook_secret.get_secret_value(),
        "allowed_updates": cfg.pipeline.telegram.allowed_updates,
        "max_connections": cfg.pipeline.telegram.webhook_max_connections,
        "drop_pending_updates": False,
    }


def parse_moment(value: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


class Scheduler:
    def __init__(
        self,
        db: Database,
        api: BotApi | None,
        settings: Settings,
        cfg: AppConfig,
        notifier: Notifier,
        clock: Clock,
        worker_id: str,
    ) -> None:
        self._db = db
        self._api = api
        self._settings = settings
        self._cfg = cfg
        self._notifier = notifier
        self._clock = clock
        self._id = worker_id
        #: Phase 5: periodic steps (the daily brief, the weekly report), each due by its own
        #: clock; one failing never stops the housekeeping (set by runtime.py)
        self.steps: list[tuple[str, Callable[[], Awaitable[Any]]]] = []

    async def tick(self) -> dict[str, Any]:
        now = self._clock.now()
        ttl = timedelta(minutes=self._cfg.pipeline.locks.run_ttl_minutes)
        async with self._db.tx() as repos:
            if not await repos.locks.acquire(SCHEDULER_LOCK, self._id, now, ttl):
                return {"locked": True}
        out: dict[str, Any] = {}
        try:
            out["stale_claims"] = await self.reconcile_claims()
            out["stuck_jobs"] = await self.requeue_stuck()
            out["webhook"] = await self.check_webhook()
            out["purged"] = await self.purge()
            for name, step in self.steps:
                try:
                    out[name] = await step()
                except Exception:  # a report never stops the housekeeping
                    log.exception("scheduler step %s failed", name)
                    out[name] = "error"
        finally:
            async with self._db.tx() as repos:
                await repos.locks.release(SCHEDULER_LOCK, self._id)
        return out

    async def reconcile_claims(self) -> int:
        now = self._clock.now()
        older = now - timedelta(minutes=self._cfg.pipeline.publish.stale_claim_minutes)
        posts: dict[str, str] = {}
        articles: list[str] = []
        async with self._db.tx() as repos:
            stale = await repos.published.stale_claims(older)
            for row in stale:
                await repos.published.finish(
                    row, SendStatus.UNCERTAIN, now, error="claimed but never recorded (crash?)"
                )
                if row.article_id is not None:  # Phase 2: a public-source article
                    article = await repos.articles.get(row.article_id)
                    if article is not None:
                        if article.status == ArticleStatus.APPROVED.value:
                            article.status = ArticleStatus.UNCERTAIN.value
                            article.status_reason = "a send was interrupted"
                            article.updated_at = now
                        await repos.logs.add(
                            "send_uncertain", now, level="error", article_id=article.id,
                            key=row.idempotency_key, kind=row.kind,
                        )  # fmt: skip
                        articles.append(short_id(article.id))
                    continue
                if row.telegram_post_id is None:
                    continue
                post = await repos.posts.get(row.telegram_post_id)
                if post is None:
                    continue
                if post.processing_status == PostStatus.APPROVED.value:
                    post.processing_status = PostStatus.UNCERTAIN.value
                    post.status_reason = "a send was interrupted"
                    post.updated_at = now
                await repos.logs.add(
                    "send_uncertain", now, level="error", post_id=post.id,
                    key=row.idempotency_key, kind=row.kind,
                )  # fmt: skip
                posts[short_id(post.id)] = row.kind
        for sid, kind in posts.items():
            what = "ویرایش" if kind == "edit" else "ارسال"
            await self._notifier.send(
                f"⚠️ {what} پست <code>{sid}</code> نیمه‌کاره ماند و معلوم نیست انجام شد یا نه. "
                "دوباره فرستاده نمی‌شود (تا تکراری نشود)؛ لطفاً کانال مقصد را بررسی کنید. "
                f"جزئیات: /post {sid}"
            )
        for sid in dict.fromkeys(articles):
            await self._notifier.send(
                f"⚠️ ارسال خبر <code>{sid}</code> نیمه‌کاره ماند و معلوم نیست انجام شد یا نه. "
                "دوباره فرستاده نمی‌شود (تا تکراری نشود)؛ لطفاً کانال مقصد را بررسی کنید. "
                f"جزئیات: /post {sid}"
            )
        return len(stale)

    async def requeue_stuck(self) -> int:
        now = self._clock.now()
        older = now - timedelta(seconds=self._cfg.pipeline.locks.process_ttl_seconds * 2)
        async with self._db.tx() as repos:
            stuck = await repos.jobs.stuck(older)
            for job in stuck:
                job.status = JobStatus.PENDING.value
                job.locked_by = None
                job.locked_at = None
                job.run_after = now
                job.updated_at = now
                job.last_error = "the worker stopped while running this job"
            return len(stuck)

    async def check_webhook(self) -> str:
        if self._settings.telegram_mode != "webhook" or self._api is None:
            return "off"
        if self._settings.webhook_problems():
            return "misconfigured"
        now = self._clock.now()
        every = timedelta(minutes=self._cfg.pipeline.telegram.webhook_check_minutes)
        async with self._db.tx() as repos:
            last = parse_moment(await repos.settings.get(WEBHOOK_CHECK_KEY))
            if last is not None and now - last < every:
                return "recent"
            await repos.settings.set(WEBHOOK_CHECK_KEY, now.isoformat(), now)
        try:
            info = await self._api.call("getWebhookInfo", idempotent=True)
            if (info or {}).get("url") == self._settings.webhook_url:
                return "ok"
            await self._api.call(
                "setWebhook", webhook_payload(self._settings, self._cfg), idempotent=True
            )
            log.warning("webhook_registered_again")
            return "registered"
        except TelegramError as exc:
            log.warning("webhook_check_failed", extra={"error": exc.description})
            return "error"

    async def purge(self) -> dict[str, int] | str:
        now = self._clock.now()
        retention = self._cfg.pipeline.retention
        async with self._db.tx() as repos:
            last = parse_moment(await repos.settings.get(PURGE_KEY))
            if last is not None and now - last < timedelta(days=1):
                return "recent"
            counts = await repos.maintenance.purge(
                updates_before=now - timedelta(days=retention.updates_days),
                logs_before=now - timedelta(days=retention.logs_days),
                jobs_before=now - timedelta(days=retention.jobs_days),
                health_before=now - timedelta(days=self._cfg.pipeline.sources.health_days),
            )
            await repos.settings.set(PURGE_KEY, now.isoformat(), now)
        if any(counts.values()):
            log.info("purged", extra={"counts": counts})
        return counts
