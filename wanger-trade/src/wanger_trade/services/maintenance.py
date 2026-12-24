"""Once a day: free space in the small free database (pipeline.yaml → retention). Items, posts,
stories and costs stay; run logs, handled Telegram updates, feed bodies and raw AI answers go."""

from __future__ import annotations

from datetime import timedelta

from wanger_trade.config.models import RetentionConfig
from wanger_trade.db.repositories import Repositories
from wanger_trade.services.context import RunContext

DAY_KEY = "maintenance.last_day"


async def clean(repos: Repositories, ctx: RunContext, cfg: RetentionConfig) -> dict[str, int]:
    now = ctx.now()
    today = now.date().isoformat()
    if ctx.dry_run or await repos.settings.get(DAY_KEY) == today:
        return {}
    logs, texts = now - timedelta(days=cfg.logs_days), now - timedelta(days=cfg.texts_days)
    removed = {
        "logs": await repos.logs.purge(logs),
        "updates": await repos.updates.purge(logs),
        "bodies": await repos.articles.forget_texts(texts),
        "ai_answers": await repos.ai_runs.forget_texts(texts),
    }
    await repos.settings.set(DAY_KEY, today, now)
    await repos.commit()
    return removed
