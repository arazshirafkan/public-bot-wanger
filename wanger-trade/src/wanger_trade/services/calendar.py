"""The economic calendar: read the official schedules, post «رویدادهای امروز» once a Tehran day.

A source is read every ``refresh_hours``; a failure keeps the events read before and is tried again
after ``retry_minutes``. A day a source does not cover (never read, too old, or its schedule ends
before it) is named in the post and to the owner: a missing event is never silently "no event".
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from wanger_trade.adapters.http.fetcher import FetchError
from wanger_trade.adapters.http.robots import RobotsChecker
from wanger_trade.adapters.telegram.client import TelegramError
from wanger_trade.config.models import AppConfig, CalendarSource
from wanger_trade.db.repositories import Repositories
from wanger_trade.domain.calendar import (
    CalendarError,
    CalendarEvent,
    fixed_events,
    of_day,
    parse,
    select,
)
from wanger_trade.domain.enums import PostStatus
from wanger_trade.formatting.calendar import coverage_line, render_calendar
from wanger_trade.ports import FeedFetcher
from wanger_trade.services.context import RunContext
from wanger_trade.services.publish import PublishService, Target

WARNED_KEY = "calendar.warned"
KEEP_PAST_DAYS = 7


def state_key(source_id: str) -> str:
    return f"calendar.source:{source_id}"


@dataclass(frozen=True, slots=True)
class SourceState:
    ok_at: datetime | None = None
    tried_at: datetime | None = None
    until: date | None = None  # the last day in the institution's file
    error: str | None = None

    @classmethod
    def of(cls, stored: dict[str, Any] | None) -> SourceState:
        data = stored or {}
        return cls(
            ok_at=datetime.fromisoformat(data["ok_at"]) if data.get("ok_at") else None,
            tried_at=datetime.fromisoformat(data["tried_at"]) if data.get("tried_at") else None,
            until=date.fromisoformat(data["until"]) if data.get("until") else None,
            error=data.get("error"),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok_at": self.ok_at.isoformat() if self.ok_at else None,
            "tried_at": self.tried_at.isoformat() if self.tried_at else None,
            "until": self.until.isoformat() if self.until else None,
            "error": self.error,
        }


class CalendarService:
    def __init__(
        self, config: AppConfig, fetcher: FeedFetcher, robots: RobotsChecker | None
    ) -> None:
        self._cfg = config.calendar
        self._fetcher = fetcher
        self._robots = robots
        self.tz = ZoneInfo(config.pipeline.timezone)

    @property
    def _sources(self) -> list[CalendarSource]:
        return [s for s in self._cfg.sources if s.active]

    # ---------------------------------------------------------------- reading
    async def refresh(self, repos: Repositories, ctx: RunContext) -> dict[str, Any]:
        report: dict[str, Any] = {}
        if not self._cfg.enabled:
            return report
        today = ctx.now().astimezone(self.tz).date()
        for source in self._sources:
            state = SourceState.of(await repos.settings.get(state_key(source.id)))
            if not self._due(state, ctx.now()):
                continue
            await repos.commit()  # no open transaction while waiting for the network
            events: list[CalendarEvent] = []
            error, until = "", state.until
            try:
                events, until = await self._read(source)
            except (FetchError, CalendarError) as exc:
                error = str(exc)[:300]
            now = ctx.now()
            if error:
                state = SourceState(state.ok_at, now, state.until, error)
                await ctx.event(
                    repos, "warning", "calendar_source_failed", source=source.id, error=error
                )
                ctx.error(f"calendar {source.id}: {error[:150]}")
                report[source.id] = {"ok": False, "error": error}
            else:
                state = SourceState(now, now, until)
                last = today + timedelta(days=self._cfg.keep_days)
                kept = [e for e in events if e.day <= last]
                await repos.calendar.replace(source.id, kept, today - timedelta(days=1), now)
                report[source.id] = {"ok": True, "events": len(kept), "until": str(until)}
            await repos.settings.set(state_key(source.id), state.as_dict(), now)
            await repos.commit()
        if report:
            await repos.calendar.purge(
                [s.id for s in self._sources], today - timedelta(days=KEEP_PAST_DAYS)
            )
            await repos.commit()
        return report

    def _due(self, state: SourceState, now: datetime) -> bool:
        if state.tried_at is None:
            return True
        failed = state.error is not None
        wait = (
            timedelta(minutes=self._cfg.retry_minutes)
            if failed
            else timedelta(hours=self._cfg.refresh_hours)
        )
        return now - state.tried_at >= wait

    async def _read(self, source: CalendarSource) -> tuple[list[CalendarEvent], date]:
        if self._robots is not None:
            decision = await self._robots.check(source.url)
            if not decision.allowed:
                raise CalendarError(f"{source.id}: {decision.reason}")
        result = await self._fetcher.fetch(source.url)
        raw = parse(source, result.body)
        events = select(source, raw, self._cfg.events)
        if not events:  # the names changed: an empty list would look like "no events"
            raise CalendarError(f"{source.id}: none of the expected releases is in the file")
        return events, max(e.day for e in raw)

    # ---------------------------------------------------------------- the day
    async def events(self, repos: Repositories, day: date) -> list[CalendarEvent]:
        first, last = day - timedelta(days=1), day + timedelta(days=1)
        found = await repos.calendar.between(first, last)
        for schedule in self._cfg.fixed:
            found += fixed_events(schedule, first, last)
        return of_day(found, day, self.tz)

    async def missing(self, repos: Repositories, day: date, now: datetime) -> list[str]:
        """The institutions whose schedule for this day we do not have."""
        names = []
        for source in self._sources:
            state = SourceState.of(await repos.settings.get(state_key(source.id)))
            stale = (
                state.ok_at is None
                or now - state.ok_at > timedelta(days=self._cfg.stale_after_days)
                or state.until is None
                or state.until < day
            )
            if stale:
                names.append(source.name)
        names += [f.name for f in self._cfg.fixed if f.until < day]
        return list(dict.fromkeys(names))

    async def render(self, repos: Repositories, day: date, now: datetime) -> tuple[str, int]:
        events = await self.events(repos, day)
        pages = {s.id: (s.name, s.page) for s in self._cfg.sources}
        pages |= {f.id: (f.name, f.page) for f in self._cfg.fixed}
        missing = await self.missing(repos, day, now)
        return render_calendar(day, events, self.tz, pages=pages, missing=missing), len(events)

    # ---------------------------------------------------------------- the daily post
    async def post(
        self, repos: Repositories, ctx: RunContext, publisher: PublishService, target: Target
    ) -> str:
        """Returns what happened: outside_hours | no_events | already | sent | …"""
        local = ctx.now().astimezone(self.tz)
        opens, closes = map(time.fromisoformat, (self._cfg.post_at, self._cfg.post_until))
        if not self._cfg.enabled or not opens <= local.time() < closes:
            return "outside_hours"
        await self._tell_owner(repos, ctx, await self.missing(repos, local.date(), ctx.now()))
        text, count = await self.render(repos, local.date(), ctx.now())
        if not count and not self._cfg.post_when_empty:
            return "no_events"
        channel = await publisher.channel_row(repos, ctx, target)
        key = f"calendar:{channel.id}:{local.date()}"
        outcome = await publisher.post_text(repos, ctx, target, channel, key, text)
        if outcome.status is None:
            return "already"
        if outcome.status is PostStatus.FAILED:
            ctx.error("calendar: the post was not sent")
        return outcome.status.value

    async def _tell_owner(self, repos: Repositories, ctx: RunContext, missing: list[str]) -> None:
        """One private message when the list of uncovered sources changes, not one a day."""
        if ctx.dry_run or missing == (await repos.settings.get(WARNED_KEY) or []):
            return
        await repos.settings.set(WARNED_KEY, missing, ctx.now())
        await repos.commit()
        if not missing or ctx.bot is None or ctx.owner_id is None:
            return
        text = f"📅 تقویم اقتصادی\n{coverage_line(missing)}\nجزئیات: /calendar"
        try:
            await ctx.bot.call(
                "sendMessage", {"chat_id": ctx.owner_id, "text": text, "parse_mode": "HTML"}
            )
        except TelegramError as exc:
            await ctx.event(repos, "warning", "owner_not_told", error=str(exc)[:200])
            await repos.commit()
