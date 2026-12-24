"""Trends for the owner: which asset or institution is in the news much more than usual. A private
message (once per subject in ``alert_every_hours``) and /trending; never a channel post.

The stored news are read at most every ``every_minutes``: a free database also counts traffic."""

from __future__ import annotations

import contextlib
from collections.abc import Sequence
from datetime import datetime, timedelta

from wanger_trade.adapters.telegram.client import TelegramError
from wanger_trade.config.models import AppConfig
from wanger_trade.db.repositories import Repositories
from wanger_trade.db.tables import TrendingTopic
from wanger_trade.domain.text import to_persian_digits
from wanger_trade.domain.trending import Mention, Trend, trends
from wanger_trade.formatting.telegram_html import esc
from wanger_trade.services.context import RunContext

LAST_KEY = "trending.last_run"
#: with less history than this nothing is "more than usual"
MIN_HISTORY = timedelta(hours=24)
FOOTER = "فقط تعداد خبرهاست؛ دربارهٔ جهت قیمت چیزی نمی‌گوید."


def trend_line(name: str, count: int, minutes: int, ratio: float) -> str:
    text = f"• {name}: {count} ماجرا در {minutes // 60} ساعت، {ratio:.0f} برابر معمول"
    return esc(to_persian_digits(text))


class InsightsService:
    def __init__(self, config: AppConfig) -> None:
        self._settings = config.pipeline.trending
        self._assets = {a.symbol: f"{a.name_fa} ({a.symbol})" for a in config.markets.assets}
        self._institutions = {
            s.id: (s.fa[0] if s.fa else s.id) for s in config.stories.institutions
        }

    async def current(self, repos: Repositories, now: datetime) -> list[Trend]:
        cfg = self._settings
        longest = timedelta(minutes=max(cfg.windows_minutes))
        since = now - longest - timedelta(hours=cfg.baseline_hours)
        rows = await repos.trending.news_since(since)
        if not rows:
            return []
        history = now - longest - min(row.at for row in rows)
        if history < MIN_HISTORY:
            return []
        mentions = []
        for row in rows:
            story = f"s{row.story_id}" if row.story_id else f"a{row.article_id}"
            for symbol in row.assets:
                if name := self._assets.get(symbol):
                    mentions.append(Mention(row.at, f"asset:{symbol}", name, "asset", story))
            for institution in row.institutions:
                if name := self._institutions.get(institution):
                    key = f"institution:{institution}"
                    mentions.append(Mention(row.at, key, name, "institution", story))
        return trends(
            mentions,
            now,
            windows_minutes=cfg.windows_minutes,
            baseline_hours=min(cfg.baseline_hours, history / timedelta(hours=1)),
            min_count=cfg.min_count,
            min_ratio=cfg.min_ratio,
        )

    async def run(self, repos: Repositories, ctx: RunContext) -> list[str]:
        """The subjects the admins were told about in this run."""
        cfg, now = self._settings, ctx.now()
        if not cfg.enabled or ctx.dry_run or cfg.max_alerts_per_run == 0:
            return []
        last = await repos.settings.get(LAST_KEY)
        if last and now - datetime.fromisoformat(last) < timedelta(minutes=cfg.every_minutes):
            return []
        await repos.settings.set(LAST_KEY, now.isoformat(), now)
        told = await repos.trending.recent(now - timedelta(hours=cfg.alert_every_hours))
        known = {topic.key for topic in told}
        new = [t for t in await self.current(repos, now) if t.key not in known]
        new = new[: cfg.max_alerts_per_run]
        for trend in new:
            await repos.trending.add(
                TrendingTopic(
                    key=trend.key,
                    name=trend.name,
                    kind=trend.kind,
                    window_minutes=trend.window_minutes,
                    count=trend.count,
                    baseline=trend.baseline,
                    ratio=trend.ratio,
                    detected_at=now,
                )
            )
        await repos.commit()  # recorded first: a crash costs one message, never repeats it
        if new:
            await self._tell(ctx, new)
        return [trend.key for trend in new]

    @staticmethod
    async def _tell(ctx: RunContext, new: Sequence[Trend]) -> None:
        lines = [trend_line(t.name, t.count, t.window_minutes, t.ratio) for t in new]
        text = "\n".join(["📈 <b>ترند خبری</b>", *lines, FOOTER])
        for admin in sorted(ctx.admin_ids):
            if ctx.bot is None:
                return
            with contextlib.suppress(TelegramError):  # an admin who never started the bot
                await ctx.bot.call(
                    "sendMessage", {"chat_id": admin, "text": text, "parse_mode": "HTML"}
                )

    async def text(self, repos: Repositories, now: datetime) -> str:
        """The answer to /trending."""
        found = await self.current(repos, now)
        if not found:
            return "📈 الان موضوعی بیشتر از معمول در خبرها نیست (دست‌کم ۲۴ ساعت سابقه لازم است)."
        lines = [trend_line(t.name, t.count, t.window_minutes, t.ratio) for t in found]
        return "\n".join(["📈 <b>ترند خبری</b>", *lines, FOOTER])
