"""What the bot knows about its own work: trends and statistics (bot commands and dashboard)."""

from __future__ import annotations

from datetime import datetime, timedelta
from statistics import median
from typing import Any

from wanger_gaming.config.models import AppConfig
from wanger_gaming.db.repositories import Repositories
from wanger_gaming.domain.stories import game_key
from wanger_gaming.domain.trends import Mention, Trend, trends


class InsightsService:
    def __init__(self, config: AppConfig) -> None:
        self._cfg = config
        gaming = config.gaming
        self._series = {f.id: f.name for f in gaming.franchises}
        self._publishers = {p.id: p.name for p in gaming.publishers}

    async def trends(self, repos: Repositories, now: datetime, window: timedelta) -> list[Trend]:
        cfg = self._cfg.pipeline.trends
        if not cfg.enabled:
            return []
        aliases = self._cfg.pipeline.stories.game_aliases
        mentions: list[Mention] = []
        since = now - window - timedelta(days=cfg.baseline_days)
        rows = await repos.articles.mentions(since)
        for row in rows:
            story = f"s{row.story_id}" if row.story_id is not None else f"a{row.id}"
            about = {f"series:{f}": self._series[f] for f in row.franchises if f in self._series}
            if not about and row.game:
                about = {f"game:{game_key(row.game, aliases)}": row.game}
            about |= {
                f"publisher:{p}": self._publishers[p]
                for p in row.publishers
                if p in self._publishers
            }
            mentions += [Mention(row.at, key, name, story) for key, name in about.items()]
        return trends(mentions, now, window, cfg, min((row.at for row in rows), default=now))

    async def stats(self, repos: Repositories, now: datetime, days: int) -> dict[str, Any]:
        since = now - timedelta(days=days)
        statuses = await repos.articles.status_counts(since)
        statuses.pop("baseline", None)
        delays = await repos.posts.delays(since)
        return {
            "days": days,
            "new": sum(statuses.values()),
            "statuses": statuses,
            "posts": await repos.posts.sent_by_language(since),
            "breaking": len(await repos.articles.breaking_since(since)),
            "delay_minutes": round(median(delays)) if delays else None,
            "translations": await repos.texts.checked(since),
            "decisions": await repos.articles.decisions(since),
            "sources": await repos.articles.counts_by("source", since),
            "events": await repos.articles.counts_by("event", since),
        }
