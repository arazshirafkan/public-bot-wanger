"""Per-run context shared by the services: ids, clock, config, output, counters."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from wanger_sports.config.models import AppConfig
from wanger_sports.db.repositories import Repositories
from wanger_sports.ports import BotApi, Clock

log = logging.getLogger("wanger_sports")


@dataclass(slots=True)
class RunContext:
    run_id: str
    config: AppConfig
    clock: Clock
    dry_run: bool
    out: Callable[[str], None] = print
    counters: Counter[str] = field(default_factory=Counter)
    errors: list[str] = field(default_factory=list)
    only_sources: frozenset[str] | None = None
    #: Phase 2: who may decide (spec A4: numeric ids from the environment) and the bot to ask
    owner_id: int | None = None
    admin_ids: frozenset[int] = frozenset()
    bot: BotApi | None = None

    def now(self) -> datetime:
        return self.clock.now()

    def count(self, key: str, n: int = 1) -> None:
        self.counters[key] += n

    def error(self, message: str) -> None:
        self.errors.append(message[:300])

    async def event(self, repos: Repositories, level: str, event: str, **context: Any) -> None:
        """A JSON log line, plus a ``system_logs`` row for warnings and errors."""
        log.log(
            logging.getLevelName(level.upper()), event, extra={"run_id": self.run_id, **context}
        )
        if level in ("warning", "error"):
            await repos.logs.add(level, event, self.now(), self.run_id, context or None)
