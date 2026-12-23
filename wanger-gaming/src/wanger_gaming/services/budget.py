"""The AI budget of a run: a per-run cap, and the daily quota spread over the day. Every request is
an ``ai_runs`` row. Shared by the base-text and the translation stage."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from wanger_gaming.ai.provider import (
    AIBudgetExhausted,
    AIError,
    AIProvider,
    AIResult,
    AIUnavailable,
    AIUsage,
)
from wanger_gaming.config.models import AIConfig
from wanger_gaming.db.repositories import Repositories
from wanger_gaming.db.tables import AIRun
from wanger_gaming.domain.quota import paced_allowance
from wanger_gaming.services.context import RunContext

DAILY_QUOTA_KEY = "ai.daily_quota"  # a daily limit Google stated in a 429 (lowers the config's)


def quota_day_start(now: datetime, timezone: str) -> datetime:
    local = now.astimezone(ZoneInfo(timezone))
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(now.tzinfo)


async def daily_quota(repos: Repositories, ai: AIConfig) -> int:
    value = await repos.settings.get(DAILY_QUOTA_KEY)
    return min(value, ai.max_calls_per_day) if isinstance(value, int) else ai.max_calls_per_day


class AICaller:
    """Makes and records the requests of one run. ``stopped``: why no more are made."""

    def __init__(
        self,
        provider: AIProvider,
        ai: AIConfig,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.provider = provider
        self._ai = ai
        self._sleep = sleep
        self.left = 0
        self.calls = 0
        self.stopped: str | None = None

    async def start(self, repos: Repositories, ctx: RunContext) -> None:
        now = ctx.now()
        reset = quota_day_start(now, self._ai.quota_reset_timezone)
        used = await repos.ai_runs.count_since(reset)
        quota = await daily_quota(repos, self._ai)
        if ctx.dry_run:
            allowed = self._ai.dry_run_max_calls
        elif self._ai.pace_daily_quota:
            allowed = paced_allowance(
                quota=quota,
                used=used,
                elapsed_fraction=(now - reset) / timedelta(days=1),
                interval_fraction=self._ai.run_interval_minutes / (24 * 60),
                per_run_cap=self._ai.max_calls_per_run,
            )
        else:
            allowed = self._ai.max_calls_per_run
        self.left = max(0, min(allowed, quota - used))
        self.calls = 0
        self.stopped = None

    def fits(self, calls: int) -> bool:
        """Room for ``calls`` more? Otherwise the stage stops until the next run."""
        if self.stopped is None and self.left < calls:
            self.stopped = "budget"
        return self.stopped is None

    async def call[T: BaseModel](
        self,
        repos: Repositories,
        ctx: RunContext,
        operation: str,
        article_ids: Sequence[int],
        work: Callable[[], Awaitable[AIResult[T]]],
    ) -> AIResult[T] | AIError:
        """The answer, or the (recorded) error. A quota error or an outage sets ``stopped``."""
        if self.calls:
            await self._sleep(60.0 / self._ai.requests_per_minute)
        self.calls += 1
        self.left -= 1
        record = AIRun(
            run_id=ctx.run_id,
            provider=self.provider.name,
            model=self.provider.model_for(operation),
            operation=operation,
            prompt_version=self.provider.prompt_version(operation),
            article_ids=list(article_ids),
            started_at=ctx.now(),
        )
        outcome: AIResult[T] | AIError
        usage: AIUsage | None
        try:
            outcome = await work()
            record.status, usage = "ok", outcome.usage
        except AIError as exc:
            outcome, usage = exc, exc.usage
            record.status, record.error = exc.status, str(exc)[:2000]
            if isinstance(exc, (AIBudgetExhausted, AIUnavailable)):
                self.stopped = f"{exc.status}: {str(exc)[:150]}"
            if isinstance(exc, AIBudgetExhausted) and exc.daily_limit:
                await repos.settings.set(DAILY_QUOTA_KEY, exc.daily_limit, ctx.now())
        if usage is not None:
            record.model, record.prompt_version = usage.model, usage.prompt_version
            record.input_tokens, record.output_tokens = usage.input_tokens, usage.output_tokens
            record.thinking_tokens, record.cost_usd = usage.thinking_tokens, usage.cost_usd
        record.finished_at = ctx.now()
        await repos.ai_runs.add(record)
        await repos.commit()
        return outcome
