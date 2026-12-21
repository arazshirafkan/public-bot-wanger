"""The job queue runner: due jobs (``processing_jobs``) → handlers, with exponential backoff and
jitter, and dead letters the admins can see (``/failed``)."""

from __future__ import annotations

import logging
import random
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from wanger_rapnews.bot.notify import Notifier
from wanger_rapnews.config.models import PublishConfig
from wanger_rapnews.core.telegram_html import esc
from wanger_rapnews.enums import JobKind, PostStatus
from wanger_rapnews.ports import Clock
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.repositories import short_id
from wanger_rapnews.workers.errors import Deferred, PermanentFailure, RetryLater

log = logging.getLogger("wanger_rapnews.jobs")

JobHandler = Callable[[uuid.UUID, dict[str, Any]], Awaitable[str]]


def backoff(attempt: int, cfg: PublishConfig, jitter: float) -> float:
    """5 s, 10 s, 20 s … (≤ backoff_max), each × 0.5–1.5 so retries do not line up."""
    base = min(cfg.backoff_max_seconds, cfg.backoff_base_seconds * (2 ** max(0, attempt - 1)))
    return base * (0.5 + jitter)


class JobRunner:
    def __init__(
        self,
        db: Database,
        handlers: dict[str, JobHandler],
        cfg: PublishConfig,
        notifier: Notifier,
        clock: Clock,
        worker_id: str,
        *,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self._db = db
        self._handlers = handlers
        self._cfg = cfg
        self._notifier = notifier
        self._clock = clock
        self._worker = worker_id
        self._jitter = jitter

    async def run_due(
        self, limit: int, *, before_each: Callable[[], Awaitable[object]] | None = None
    ) -> dict[str, int]:
        """Claims up to ``limit`` due jobs and runs them in order. ``before_each`` runs before
        every job (the worker extends its lease lock there)."""
        async with self._db.tx() as repos:
            jobs = [
                (j.id, j.kind, j.telegram_post_id, dict(j.details or {}), j.attempts,
                 j.max_attempts, j.job_key)
                for j in await repos.jobs.claim_due(self._clock.now(), self._worker, limit)
            ]  # fmt: skip
        counts: Counter[str] = Counter()
        for job_id, kind, post_id, details, attempts, max_attempts, key in jobs:
            if before_each is not None:
                await before_each()
            outcome = await self._run_one(
                job_id, kind, post_id, details, attempts, max_attempts, key
            )
            counts[f"{kind}:{outcome.split(':', 1)[0]}"] += 1
        return dict(counts)

    async def _run_one(
        self,
        job_id: int,
        kind: str,
        post_id: uuid.UUID | None,
        details: dict[str, Any],
        attempts: int,
        max_attempts: int,
        key: str,
    ) -> str:
        handler = self._handlers.get(kind)
        now = self._clock.now()
        if handler is None or post_id is None:
            async with self._db.tx() as repos:
                await repos.jobs.dead(job_id, now, f"no handler for {kind}")
            return "dead"
        try:
            outcome = await handler(post_id, details)
        except Deferred as exc:
            async with self._db.tx() as repos:
                await repos.jobs.retry(
                    job_id, now, now + timedelta(seconds=exc.delay), exc.reason, refund=True
                )
            return f"deferred:{exc.reason}"
        except PermanentFailure as exc:
            await self._dead(job_id, kind, post_id, str(exc), key)
            return "dead"
        except Exception as exc:
            reason = exc.reason if isinstance(exc, RetryLater) else f"{type(exc).__name__}: {exc}"
            if not isinstance(exc, RetryLater):
                log.exception("job_failed", extra={"job": key})
            if attempts >= max_attempts:
                await self._dead(job_id, kind, post_id, reason, key)
                return "dead"
            delay = (
                exc.delay
                if isinstance(exc, RetryLater) and exc.delay is not None
                else backoff(attempts, self._cfg, self._jitter())
            )
            async with self._db.tx() as repos:
                await repos.jobs.retry(
                    job_id, now, now + timedelta(seconds=delay), reason, refund=False
                )
            return "retry"
        async with self._db.tx() as repos:
            await repos.jobs.done(job_id, self._clock.now(), {**details, "outcome": outcome})
        return outcome

    async def _dead(
        self, job_id: int, kind: str, post_id: uuid.UUID, reason: str, key: str
    ) -> None:
        now = self._clock.now()
        async with self._db.tx() as repos:
            await repos.jobs.dead(job_id, now, reason)
            post = await repos.posts.get(post_id)
            if (
                post is not None
                and kind in (JobKind.PROCESS.value, JobKind.PUBLISH.value)
                and (
                    post.processing_status
                    in (
                        PostStatus.PROCESSING.value,
                        PostStatus.APPROVED.value,
                        PostStatus.RECEIVED.value,
                    )
                )
            ):
                post.processing_status = PostStatus.FAILED.value
                post.status_reason = reason[:500]
                post.updated_at = now
            await repos.logs.add(
                "job_dead", now, level="error", post_id=post_id, job=key, error=reason[:500]
            )
        await self._notifier.send(
            f"🛑 کار «{esc(kind)}» برای پست <code>{short_id(post_id)}</code> بعد از چند تلاش "
            f"ناموفق ماند: {esc(reason[:300])}\nفهرست: /failed"
        )
