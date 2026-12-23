"""Every AI call goes through here (spec §9): timeout, retries with exponential backoff and
jitter, Pydantic-validated output, one ``ai_runs`` row per attempt (model, prompt version,
tokens, cost, latency, error).

Phase 2 (D-21): the admins' switch (``/settings ai off``), a daily call budget counted from
``ai_runs`` since the provider's quota day began, a per-minute pace shared by every process
(also counted from ``ai_runs``), ``article_id`` on each row, and ``meta`` — the caller gets each
successful call's model and prompt version for the ``translations`` / ``summaries`` rows.

Phase 3: embeddings (``embed``) use another model with a quota of its own — with
``embed_calls_per_day`` set they are counted against that budget only, and the daily and
per-minute budget of the other calls no longer counts them.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ValidationError

from wanger_rapnews.ai.provider import (
    AIBlocked,
    AIBudgetExhausted,
    AICall,
    AIFailed,
    AIProvider,
    AIUnavailable,
)
from wanger_rapnews.config.models import AIConfig
from wanger_rapnews.ports import Clock
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import AIRun

log = logging.getLogger("wanger_rapnews.ai")
T = TypeVar("T", bound=BaseModel)
#: ``settings`` key of the admins' switch (``/settings ai on|off``); missing = on
AI_ENABLED_KEY = "ai.enabled"
#: what ``meta`` collects: (operation, the provider's answer)
CallMeta = tuple[str, AICall[Any]]
#: Phase 3: the operation with a budget of its own (the embedding model)
EMBED = "embed"


def quota_day_start(now: datetime, zone: str) -> datetime:
    """Midnight of the provider's quota day (Gemini: Pacific time), in UTC."""
    local = now.astimezone(ZoneInfo(zone))
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)


class AIService:
    def __init__(
        self,
        provider: AIProvider,
        cfg: AIConfig,
        db: Database | None,
        clock: Clock,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
        embed_calls_per_day: int | None = None,
    ) -> None:
        self.provider = provider
        self._cfg = cfg
        self._db = db
        self._clock = clock
        self._sleep = sleep
        self._jitter = jitter
        #: Phase 3: the embedding model's own daily budget (None: counted with the others)
        self._embed_budget = embed_calls_per_day

    @property
    def available(self) -> bool:
        return self.provider.name != "none"

    async def switched_on(self) -> bool:
        """The admins' switch (``/settings ai off`` stops every AI call; D-21)."""
        if self._db is None:
            return True
        async with self._db.tx() as repos:
            return bool(await repos.settings.get(AI_ENABLED_KEY, True))

    async def usable(self, operation: str | None = None) -> str | None:
        """None when AI calls can be made now, else why not (``none`` / ``off`` / ``budget``).
        Phase 3: ``operation="embed"`` asks about the embedding budget."""
        if not self.available:
            return "none"
        if not await self.switched_on():
            return "off"
        used, _ = await self._usage_today(operation)
        if used >= self._limit(operation):
            return "budget"
        return None

    async def calls_today(self) -> int:
        """Calls since the provider's quota day began (``/settings``, ``/status``)."""
        return (await self._usage_today())[0]

    async def embeds_today(self) -> int:
        """Phase 3: embedding calls since the quota day began (``/status``)."""
        return (await self._usage_today(EMBED))[0]

    def _own_budget(self, operation: str | None) -> bool:
        return self._embed_budget is not None and operation == EMBED

    def _limit(self, operation: str | None) -> int:
        if self._own_budget(operation):
            return int(self._embed_budget or 0)
        return self._cfg.max_calls_per_day

    async def _usage_today(self, operation: str | None = None) -> tuple[int, int]:
        """(calls since the quota day began, calls in the last minute) of the budget the
        operation is counted in."""
        if self._db is None:
            return 0, 0
        if self._own_budget(operation):
            only: tuple[str, ...] = (EMBED,)
            exclude: tuple[str, ...] = ()
        else:
            only, exclude = (), ((EMBED,) if self._embed_budget is not None else ())
        now = self._clock.now()
        async with self._db.tx() as repos:
            day = await repos.ai_runs.count_calls_since(
                quota_day_start(now, self._cfg.quota_reset_timezone),
                self.provider.name,
                only=only,
                exclude=exclude,
            )
            minute = await repos.ai_runs.count_calls_since(
                now - timedelta(minutes=1), self.provider.name, only=only, exclude=exclude
            )
        return day, minute

    async def _admit(self, operation: str | None = None) -> None:
        """Before each attempt: the daily budget (raise) and the per-minute pace (wait once).
        The embedding model is not paced here (its per-minute limit is far higher)."""
        used, last_minute = await self._usage_today(operation)
        limit = self._limit(operation)
        if used >= limit:
            raise AIBudgetExhausted(f"the daily AI budget ({limit}) is used up")
        if self._own_budget(operation):
            return
        if last_minute >= self._cfg.requests_per_minute:
            await self._sleep(60.0 / self._cfg.requests_per_minute * (1 + self._jitter()))

    async def run(
        self,
        operation: str,
        post_id: uuid.UUID | None,
        call: Callable[[], Awaitable[AICall[T]]],
        *,
        article_id: uuid.UUID | None = None,
        meta: list[CallMeta] | None = None,
    ) -> T:
        if not await self.switched_on():
            raise AIUnavailable("AI is switched off by an admin (/settings ai on)")
        last_error = "no attempt"
        ids = (post_id, article_id)
        for attempt in range(1, self._cfg.max_attempts + 1):
            await self._admit(operation)
            started = time.monotonic()
            try:
                result = await asyncio.wait_for(call(), timeout=self._cfg.timeout_seconds)
                output = type(result.output).model_validate(result.output.model_dump())
            except AIBudgetExhausted as exc:
                await self._record(operation, ids, "quota", started, error=str(exc))
                raise
            except AIUnavailable as exc:
                await self._record(operation, ids, "unavailable", started, error=str(exc))
                raise
            except AIBlocked as exc:  # retrying will not change a safety block: a human decides
                await self._record(operation, ids, "blocked", started, error=str(exc)[:500])
                raise
            except (TimeoutError, AIFailed, ValidationError, ValueError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"[:500]
                await self._record(operation, ids, "error", started, error=last_error)
                if attempt < self._cfg.max_attempts:
                    delay = min(30.0, 2.0 ** (attempt - 1)) * (0.5 + self._jitter())
                    await self._sleep(delay)
                continue
            await self._record(operation, ids, "ok", started, call_result=result)
            if meta is not None:
                meta.append((operation, result))
            return output
        raise AIFailed(last_error)

    async def _record(
        self,
        operation: str,
        ids: tuple[uuid.UUID | None, uuid.UUID | None],
        status: str,
        started: float,
        *,
        error: str | None = None,
        call_result: AICall[T] | None = None,
    ) -> None:
        if self._db is None:
            return
        latency = int((time.monotonic() - started) * 1000)
        post_id, article_id = ids
        try:
            async with self._db.tx() as repos:
                await repos.ai_runs.add(
                    AIRun(
                        telegram_post_id=post_id,
                        article_id=article_id,
                        provider=self.provider.name,
                        model=call_result.model if call_result else "-",
                        operation=operation,
                        prompt_version=call_result.prompt_version if call_result else "-",
                        input_tokens=call_result.input_tokens if call_result else None,
                        output_tokens=call_result.output_tokens if call_result else None,
                        cost_usd=call_result.cost_usd if call_result else None,
                        latency_ms=latency,
                        status=status,
                        error=error,
                        created_at=self._clock.now(),
                    )
                )
        except Exception:  # bookkeeping must never fail the pipeline
            log.exception("ai_run_not_recorded")
