"""The worker role: stored updates → album flush → due jobs → review cards, in one cycle under
the ``worker`` lease lock (one worker at a time: updates must be handled in order). Woken at once
by new work (``WakeBus``), otherwise by its next timer (album window, job ``run_after``) or after
``worker.idle_seconds``."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Protocol

from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.enums import INTEL_JOB_KINDS, JobKind
from wanger_rapnews.ingestion.albums import flush_due
from wanger_rapnews.ingestion.processor import UpdateProcessor
from wanger_rapnews.ports import WORK_TOPIC, Clock, WakeBus
from wanger_rapnews.processing.review import ReviewService
from wanger_rapnews.storage.db import Database
from wanger_rapnews.workers.jobs import JobRunner

log = logging.getLogger("wanger_rapnews.worker")


class ArticleCards(Protocol):
    """Phase 2: review cards of public-source articles (``ArticleReviewService``)."""

    async def send_cards(self) -> int: ...

    #: Phase 5 (D-42): semi-automatic articles whose moment has come
    async def approve_due(self) -> int: ...


WORKER_LOCK = "worker"
#: Phase 2 (D-22): article jobs (fetching, AI) belong to the collector in the scheduler role, so
#: a slow site or AI never delays channel posts; an approved article's publish job runs here
#: Phase 3: facts (an AI call each) and status-line edits run in the collector too
WORKER_EXCLUDES: tuple[str, ...] = (JobKind.ARTICLE.value, *sorted(INTEL_JOB_KINDS))
#: shortest sleep between cycles while there is work left
MIN_WAIT_SECONDS = 0.2
ALBUMS_PER_CYCLE = 50


class Worker:
    def __init__(
        self,
        db: Database,
        processor: UpdateProcessor,
        runner: JobRunner,
        review: ReviewService,
        cfg: AppConfig,
        clock: Clock,
        wake: WakeBus,
        worker_id: str,
        *,
        shared_wakeups: bool = True,
        article_review: ArticleCards | None = None,
    ) -> None:
        self._db = db
        self._processor = processor
        self._runner = runner
        self._review = review
        self._cfg = cfg
        self._clock = clock
        self._wake = wake
        self._id = worker_id
        self._article_review = article_review
        worker = cfg.pipeline.worker
        #: without a wake-up channel shared with the app (separate processes and no Redis) the
        #: worker cannot hear about new updates: it looks every ``poll_seconds`` instead
        self._max_sleep = worker.idle_seconds if shared_wakeups else worker.poll_seconds

    async def _extend(self) -> bool:
        ttl = timedelta(seconds=self._cfg.pipeline.locks.process_ttl_seconds)
        async with self._db.tx() as repos:
            return await repos.locks.acquire(WORKER_LOCK, self._id, self._clock.now(), ttl)

    async def cycle(self) -> dict[str, Any]:
        """One pass over all work. ``{"locked": True}`` when another worker holds the lock."""
        if not await self._extend():
            return {"locked": True}
        cfg = self._cfg.pipeline
        out: dict[str, Any] = {}
        try:
            out["updates"] = await self._processor.run(cfg.worker.updates_per_cycle)
            await self._extend()
            out["albums"] = await flush_due(
                self._db, self._clock.now(), limit=ALBUMS_PER_CYCLE,
                attempts=cfg.publish.max_attempts,
            )  # fmt: skip
            # Phase 5 (D-42): semi-automatic items nobody rejected in time — approved before
            # the jobs run, so they are published in this cycle
            out["semi"] = await self._review.approve_due()
            if self._article_review is not None:
                out["article_semi"] = await self._article_review.approve_due()
            out["jobs"] = await self._runner.run_due(
                cfg.worker.jobs_per_cycle, before_each=self._extend, exclude=WORKER_EXCLUDES
            )
            await self._extend()
            out["cards"] = await self._review.send_cards()
            if self._article_review is not None:
                await self._extend()
                out["article_cards"] = await self._article_review.send_cards()
        finally:
            async with self._db.tx() as repos:
                await repos.locks.release(WORKER_LOCK, self._id)
        return out

    async def next_wait(self) -> float:
        """Seconds until the next timer (album window, job retry), at most the idle time."""
        now = self._clock.now()
        async with self._db.tx() as repos:
            if await repos.updates.count_pending():
                return MIN_WAIT_SECONDS
            moments = [
                moment
                for moment in (
                    await repos.posts.next_buffer_due(),
                    await repos.jobs.next_due(exclude=WORKER_EXCLUDES),
                )
                if moment is not None
            ]
        if not moments:
            return self._max_sleep
        soonest = (min(moments) - now).total_seconds() + 0.05
        return max(MIN_WAIT_SECONDS, min(self._max_sleep, soonest))

    async def run_forever(self) -> None:
        busy_keys = ("updates", "albums", "jobs")
        while True:
            try:
                counts = await self.cycle()
                if counts.get("locked"):
                    wait = self._max_sleep
                else:
                    if any(counts.get(key) for key in busy_keys):
                        log.info("worker_cycle", extra={"counts": counts})
                    wait = await self.next_wait()
            except Exception:
                log.exception("worker_cycle_failed")
                wait = self._cfg.pipeline.worker.poll_seconds * 5
            await self._wake.wait(WORK_TOPIC, wait)
