"""AI stage: a Persian text for every item that may go out or waits for the owner.

Per batch of ``ai.articles_per_call`` items:
1. ``summarize`` (one call): title, summary, funding, conditions, each with the source's words;
2. the guard (domain/guard.py); what passed gets a second look by ``verify`` (one call);
3. ONE ``rewrite`` (+ guard + verify) for any issue; what still fails goes to the owner;
4. the route: an item the screening let through is ``queued`` when nothing objects, else ``held``.
   A ``held`` item stays held, whatever the AI says; its card then shows the Persian text.

Every call is an ``ai_runs`` row. The daily cap is spread over the day (core/ai/quota.py). Quota
used up or provider down: the items go back unchanged and the stage stops. An item that fails
``ai.max_attempts`` times goes to the owner without a Persian text.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from wanger_study.ai.schemas import DraftedItem, DraftsOutput, VerifyOutput
from wanger_study.config.models import AppConfig
from wanger_study.core.ai.provider import (
    AIBudgetExhausted,
    AIError,
    AIProvider,
    AIResult,
    AIUnavailable,
    AIUsage,
)
from wanger_study.core.ai.quota import paced_allowance
from wanger_study.core.config import AIConfig
from wanger_study.db.repositories import Repositories
from wanger_study.db.tables import AIRun, Article, ProcessingJob, Summary
from wanger_study.domain.draft import Draft
from wanger_study.domain.editorial import AI_FAILED, join_reasons, reasons_to_hold
from wanger_study.domain.enums import ArticleStatus, JobStatus, Stage, SummaryOrigin
from wanger_study.domain.freshness import too_old
from wanger_study.domain.guard import GuardReport, StudyGuard, problems
from wanger_study.services.context import RunContext
from wanger_study.services.ingest import deadline_passed
from wanger_study.services.posts import source_text

log = logging.getLogger("wanger_study.ai")

RETRY_AFTER_MINUTES = 10
DAILY_QUOTA_KEY = "ai.daily_quota"  # a daily limit Google stated in a 429 (lowers the config's)
#: the items this stage writes for
WAITING = frozenset({ArticleStatus.AI_PENDING.value, ArticleStatus.HELD.value})


@dataclass(slots=True)
class AIReport:
    calls: int = 0
    written: int = 0
    failed: int = 0
    expired: int = 0
    routed: dict[str, int] = field(default_factory=dict)
    skipped: str | None = None
    stopped: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "written": self.written,
            "failed": self.failed,
            "expired": self.expired,
            "routed": dict(self.routed),
            "skipped": self.skipped,
            "stopped": self.stopped,
        }


@dataclass(slots=True)
class Item:
    job: ProcessingJob
    article: Article
    key: str  # the id the model sees
    text: str  # exactly what the model saw; the guard compares with it
    draft: Draft | None = None
    report: GuardReport = field(default_factory=GuardReport)
    origin: SummaryOrigin = SummaryOrigin.AI
    model: str | None = None

    def data(self) -> dict[str, Any]:
        return {"id": self.key, "language": self.article.language, "source_text": self.text}


def quota_day_start(now: datetime, timezone: str) -> datetime:
    local = now.astimezone(ZoneInfo(timezone))
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(now.tzinfo)


async def daily_quota(repos: Repositories, ai: AIConfig) -> int:
    value = await repos.settings.get(DAILY_QUOTA_KEY)
    return min(value, ai.max_calls_per_day) if isinstance(value, int) else ai.max_calls_per_day


async def used_today(repos: Repositories, ai: AIConfig, now: datetime) -> int:
    return await repos.ai_runs.count_since(quota_day_start(now, ai.quota_reset_timezone))


class AIStage:
    def __init__(
        self,
        config: AppConfig,
        provider: AIProvider | None,
        guard: StudyGuard,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._cfg = config
        self._ai = config.pipeline.ai
        self._provider = provider
        self._guard = guard
        self._sleep = sleep
        self._calls = 0
        self._left = 0
        self._stop: str | None = None

    @property
    def active(self) -> bool:
        """Persian texts are written in this run (switched on, and a key is there)."""
        return self._ai.enabled and self._provider is not None

    # ---------------------------------------------------------------- the stage
    async def run(self, repos: Repositories, ctx: RunContext) -> AIReport:
        report = AIReport()
        if not self.active:
            report.skipped = "disabled" if not self._ai.enabled else "no_api_key"
            return report
        self._calls, self._stop = 0, None
        self._left = await self._allowance(repos, ctx)
        lease = timedelta(minutes=max(10, self._cfg.pipeline.locks.run_ttl_minutes))
        while self._stop is None:
            jobs = await repos.jobs.claim(
                Stage.AI, ctx.run_id, ctx.now(), lease, self._ai.articles_per_call
            )
            await repos.commit()
            if not jobs:
                break
            items = await self._items(repos, ctx, jobs, report)
            if not items:
                continue
            if self._left < 2:  # a text without its second look is of no use
                await self._release(repos, ctx, items)
                self._stop = "budget"
                break
            await self._batch(repos, ctx, items, report)
        report.calls, report.stopped = self._calls, self._stop
        return report

    async def _allowance(self, repos: Repositories, ctx: RunContext) -> int:
        now, ai = ctx.now(), self._ai
        used, quota = await used_today(repos, ai, now), await daily_quota(repos, ai)
        cap = ai.dry_run_max_calls if ctx.dry_run else ai.max_calls_per_run
        if ctx.dry_run or not ai.pace_daily_quota:
            return max(0, min(cap, quota - used))
        reset = quota_day_start(now, ai.quota_reset_timezone)
        return paced_allowance(
            quota=quota,
            used=used,
            elapsed_fraction=(now - reset) / timedelta(days=1),
            interval_fraction=ai.run_interval_minutes / (24 * 60),
            per_run_cap=cap,
        )

    async def _items(
        self, repos: Repositories, ctx: RunContext, jobs: list[ProcessingJob], report: AIReport
    ) -> list[Item]:
        items: list[Item] = []
        pipeline = self._cfg.pipeline
        for job in jobs:
            article = await repos.articles.get(job.article_id)
            now = ctx.now()
            if article is None or article.status not in WAITING:
                await repos.jobs.finish(job, JobStatus.SKIPPED, now, error="not waiting")
                continue
            held = article.status == ArticleStatus.HELD.value
            limit = (
                pipeline.review.max_wait_hours if held else pipeline.publish.max_article_age_hours
            )
            deadlines = await repos.deadlines.current(article.id)
            passed = deadline_passed(article.category, deadlines, now)
            if passed or too_old(article.effective_at, now, limit):  # no call for old news
                reason = "the deadline has passed" if passed else "too old before its text"
                await repos.articles.set_status(article, ArticleStatus.EXPIRED, now, reason)
                await repos.jobs.finish(job, JobStatus.SKIPPED, now, error=reason)
                report.expired += 1
                continue
            text = source_text(article, self._ai.max_input_chars_per_article)
            items.append(Item(job=job, article=article, key=str(article.id), text=text))
        await repos.commit()
        return items

    async def _release(
        self, repos: Repositories, ctx: RunContext, items: Sequence[Item], *, counted: bool = False
    ) -> None:
        """Back to the queue for a later run (budget, quota, provider down)."""
        now = ctx.now()
        for item in items:
            if not counted:
                item.job.attempts = max(0, item.job.attempts - 1)
            await repos.jobs.finish(item.job, JobStatus.PENDING, now, retry_at=now)
        await repos.commit()

    # ---------------------------------------------------------------- one call
    async def _call[T: BaseModel](
        self,
        repos: Repositories,
        ctx: RunContext,
        operation: str,
        items: Sequence[Item],
        payload: list[dict[str, Any]],
        output: type[T],
    ) -> AIResult[T]:
        """One provider call: budget, spacing and its ``ai_runs`` row."""
        assert self._provider is not None
        if self._calls:
            await self._sleep(60.0 / self._ai.requests_per_minute)
        self._calls += 1
        self._left -= 1
        record = AIRun(
            run_id=ctx.run_id,
            provider=self._provider.name,
            model=self._provider.model_for(operation),
            operation=operation,
            prompt_version=self._provider.prompt_version(operation),
            article_ids=[i.article.id for i in items],
            started_at=ctx.now(),
        )
        try:
            result = await self._provider.generate(operation, payload, output)
        except AIError as exc:
            record.error = str(exc)[:2000]
            await self._record(repos, ctx, record, exc.status, exc.usage, exc.raw)
            if isinstance(exc, AIBudgetExhausted) and exc.daily_limit:
                await repos.settings.set(DAILY_QUOTA_KEY, exc.daily_limit, ctx.now())
            if isinstance(exc, AIBudgetExhausted | AIUnavailable):
                self._stop = f"{exc.status}: {str(exc)[:150]}"
            await repos.commit()
            raise
        await self._record(repos, ctx, record, "ok", result.usage, result.raw)
        await repos.commit()
        return result

    @staticmethod
    async def _record(
        repos: Repositories,
        ctx: RunContext,
        record: AIRun,
        status: str,
        usage: AIUsage | None,
        raw: str,
    ) -> None:
        record.status = status
        record.response_excerpt = raw[:4000] or None
        record.finished_at = ctx.now()
        if usage is not None:
            record.model = usage.model
            record.input_tokens = usage.input_tokens
            record.output_tokens = usage.output_tokens
            record.thinking_tokens = usage.thinking_tokens
        await repos.ai_runs.add(record)

    # ---------------------------------------------------------------- batch
    async def _batch(
        self, repos: Repositories, ctx: RunContext, items: list[Item], report: AIReport
    ) -> None:
        try:
            result = await self._call(
                repos, ctx, "summarize", items, [i.data() for i in items], DraftsOutput
            )
        except AIError as exc:
            if self._stop is not None:
                await self._release(repos, ctx, items)
                return
            for item in items:
                await self._failed(repos, ctx, item, f"{exc.status}: {exc}", report)
            await repos.commit()
            return
        self._take(result, items, SummaryOrigin.AI)
        ready = [i for i in items if i.draft is not None]
        if not await self._verify(repos, ctx, [i for i in ready if i.report.passed]):
            await self._release(repos, ctx, items, counted=True)
            return
        failing = [i for i in ready if not i.report.passed]
        if failing and self._left >= 2:
            await self._rewrite(repos, ctx, failing)
        for item in items:
            if item.draft is None:
                await self._failed(repos, ctx, item, "no answer for this item", report)
            else:
                await self._finish(repos, ctx, item, report)
            await repos.commit()

    def _take(
        self, result: AIResult[DraftsOutput], items: Sequence[Item], origin: SummaryOrigin
    ) -> list[Item]:
        """The answers for the ids we asked for (the model cannot add items), through the guard."""
        answers: dict[str, DraftedItem] = {}
        for answer in result.data.items:
            answers.setdefault(answer.id, answer)
        taken = []
        for item in items:
            found = answers.get(item.key)
            if found is None:
                continue
            item.draft = Draft.model_validate(found.model_dump(exclude={"id"})).cleaned()
            item.report = self._guard.check(
                item.draft,
                item.text,
                item.article.language,
                countries=item.article.countries,
                levels=item.article.levels,
            )
            item.origin, item.model = origin, result.usage.model
            taken.append(item)
        return taken

    async def _verify(self, repos: Repositories, ctx: RunContext, items: list[Item]) -> bool:
        """The second look. A missing verdict is an issue, never a pass. False: the provider
        cannot be asked now."""
        if not items:
            return True
        payload = [
            {
                "id": i.key,
                "source_text": i.text,
                "statements": [
                    {"index": n, "text": s.text}
                    for n, s in enumerate(i.draft.statements() if i.draft else [])
                ],
            }
            for i in items
        ]
        try:
            result = await self._call(repos, ctx, "verify", items, payload, VerifyOutput)
        except AIError as exc:
            for item in items:
                item.report.add("not_verified", str(exc)[:120])
            return self._stop is None
        verdicts = {v.id: v for v in result.data.items}
        for item in items:
            assert item.draft is not None
            found = verdicts.get(item.key)
            judged = [(v.index, v.supported) for v in found.statements] if found else []
            for n, statement in enumerate(item.draft.statements()):
                answers = [ok for index, ok in judged if index == n]
                if not answers:
                    item.report.add("not_verified", statement.text)
                elif not all(answers):
                    item.report.add("unsupported", statement.text)
        return True

    async def _rewrite(self, repos: Repositories, ctx: RunContext, items: list[Item]) -> None:
        payload = [
            {
                **i.data(),
                "draft": i.draft.model_dump() if i.draft else {},
                "problems": problems(i.report),
            }
            for i in items
        ]
        try:
            result = await self._call(repos, ctx, "rewrite", items, payload, DraftsOutput)
        except AIError:  # the failed drafts keep their reports: the owner takes them
            return
        rewritten = self._take(result, items, SummaryOrigin.REWRITE)
        await self._verify(repos, ctx, [i for i in rewritten if i.report.passed])

    # ---------------------------------------------------------------- results
    async def _failed(
        self, repos: Repositories, ctx: RunContext, item: Item, error: str, report: AIReport
    ) -> None:
        now, article = ctx.now(), item.article
        report.failed += 1
        await ctx.event(repos, "warning", "ai_item_failed", article=article.id, error=error[:200])
        if item.job.attempts < self._ai.max_attempts:
            retry = now + timedelta(minutes=RETRY_AFTER_MINUTES)  # not in this run's loop
            await repos.jobs.finish(item.job, JobStatus.PENDING, now, error=error, retry_at=retry)
            return
        waiting = article.status_reason if article.status == ArticleStatus.HELD.value else None
        await repos.articles.set_status(
            article, ArticleStatus.HELD, now, join_reasons(waiting, AI_FAILED)
        )
        await repos.jobs.finish(item.job, JobStatus.FAILED, now, error=error)

    async def _finish(
        self, repos: Repositories, ctx: RunContext, item: Item, report: AIReport
    ) -> None:
        assert item.draft is not None
        assert self._provider is not None
        now, article = ctx.now(), item.article
        rewritten = item.origin is SummaryOrigin.REWRITE
        summary = await repos.summaries.add(
            Summary(
                article_id=article.id,
                language=self._ai.output_language,
                origin=item.origin.value,
                prompt_version=self._provider.prompt_version(
                    "rewrite" if rewritten else "summarize"
                ),
                model=item.model,
                draft=item.draft.model_dump(),
                guard=item.report.as_dict(),
                valid=item.report.passed,
                created_at=now,
            )
        )
        article.summary_id = summary.id
        held = article.status == ArticleStatus.HELD.value
        doubts = reasons_to_hold(item.draft, guard_passed=item.report.passed)
        if held or doubts:
            before = article.status_reason if held else None
            status = ArticleStatus.HELD
            await repos.articles.set_status(article, status, now, join_reasons(before, *doubts))
        else:
            status = ArticleStatus.QUEUED
            await repos.articles.set_status(article, status, now, "checked Persian text")
            await repos.jobs.enqueue(article.id, Stage.PUBLISH, now, item.job.priority, reset=True)
        await repos.jobs.finish(
            item.job, JobStatus.DONE, now, details={"route": status.value, "doubts": doubts}
        )
        report.written += 1
        report.routed[status.value] = report.routed.get(status.value, 0) + 1
