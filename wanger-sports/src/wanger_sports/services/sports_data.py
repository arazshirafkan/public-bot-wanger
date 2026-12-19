"""SPORTS DATA (Phase 4, spec C7): fixtures, results and standings from football-data.org.

Separate from the news pipeline: no key, a provider error or a rate limit only skips this stage
(the news stages never wait for it). Per run, at most ``max_requests_per_run`` requests:
1. matches (one request covers every tracked competition, yesterday → tomorrow), every
   ``matches_interval_minutes``;
2. standings of a few leagues, each every ``standings_interval_hours``;
3. a result post for each tracked match the provider newly reports as finished (from the data
   only: no AI, nothing added), at most ``result_post_max_age_hours`` after it was seen;
4. once a day after ``fixtures_post_hour`` (Tehran): today's matches.
Every post uses the never-twice claim (``PublishService.publish_text``).

``check_news`` compares a news report's score with a finished match both of whose teams it
names: a different score goes to a human (spec A6: never pick a side), the same score counts as
one more independent source.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from wanger_sports.adapters.sportsdata.football_data import (
    SportsDataError,
    SportsDataRateLimited,
    SportsDataUnavailable,
)
from wanger_sports.config.models import AppConfig
from wanger_sports.db.repositories import Repositories
from wanger_sports.db.tables import Match
from wanger_sports.domain.matches import (
    DataCheck,
    KnownMatch,
    MatchData,
    NamedMatch,
    StandingRow,
    cross_check,
    fa,
)
from wanger_sports.domain.text import normalize_for_match
from wanger_sports.formatting.templates_fa import (
    DATA_SOURCE_NAME,
    render_fixtures,
    render_result_post,
)
from wanger_sports.services.context import RunContext
from wanger_sports.services.publish import PublishService, Target

log = logging.getLogger("wanger_sports.sports_data")
MATCHES_KEY = "sports_data.matches_at"
STANDINGS_KEY = "sports_data.standings_at:"
FIXTURES_KEY = "sports_data.fixtures_posted:"
WEEKDAYS_FA = ("دوشنبه", "سه‌شنبه", "چهارشنبه", "پنجشنبه", "جمعه", "شنبه", "یکشنبه")


class MatchSource(Protocol):
    name: str

    async def matches(
        self, date_from: Any, date_to: Any, competitions: list[str]
    ) -> tuple[list[MatchData], int]: ...

    async def standings(self, competition: str) -> list[StandingRow]: ...


@dataclass(slots=True)
class DataReport:
    requests: int = 0
    matches: int = 0
    skipped_items: int = 0
    newly_finished: int = 0
    standings: list[str] = field(default_factory=list)
    results: dict[str, int] = field(default_factory=dict)
    fixtures: str | None = None
    skipped: str | None = None
    stopped: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "requests": self.requests,
            "matches": self.matches,
            "skipped_items": self.skipped_items,
            "newly_finished": self.newly_finished,
            "standings": list(self.standings),
            "results": dict(self.results),
            "fixtures": self.fixtures,
            "skipped": self.skipped,
            "stopped": self.stopped,
        }


async def _due(repos: Repositories, key: str, now: datetime, every: timedelta) -> bool:
    last = await repos.settings.get(key)
    if not last:
        return True
    try:
        return now - datetime.fromisoformat(str(last)) >= every
    except ValueError:
        return True


async def fa_team(repos: Repositories, name: str, short: str = "") -> str:
    """The glossary's Persian name (by name or short name), else the original."""
    for spelling in (name, short):
        key = normalize_for_match(spelling)
        row = await repos.glossary.by_key(key) if key else None
        if row is not None:
            return row.name_fa
    return short or name


class SportsDataStage:
    def __init__(
        self, config: AppConfig, provider: MatchSource | None, publisher: PublishService
    ) -> None:
        self._cfg = config
        self._d = config.pipeline.sports_data
        self._provider = provider
        self._publisher = publisher

    @property
    def active(self) -> bool:
        return self._d.enabled and self._provider is not None

    def competition_fa(self, code: str, fallback: str = "") -> str:
        comp = self._cfg.sports.competition(self._d.competitions.get(code))
        return comp.name_fa if comp else (fallback or code)

    async def run(self, repos: Repositories, ctx: RunContext, target: Target) -> DataReport:
        report = DataReport()
        if not self.active:
            report.skipped = "disabled" if not self._d.enabled else "no_api_key"
            return report
        try:
            await self._fetch(repos, ctx, report)
        except (SportsDataRateLimited, SportsDataUnavailable) as exc:
            report.stopped = str(exc)[:200]
            await ctx.event(repos, "warning", "sports_data_unavailable", error=report.stopped)
            await repos.commit()
        except SportsDataError as exc:
            report.stopped = str(exc)[:200]
            await ctx.event(repos, "error", "sports_data_failed", error=report.stopped)
            await repos.commit()
        if self._d.result_posts:
            await self._results(repos, ctx, target, report)
        if self._d.fixtures_post_hour is not None:
            await self._fixtures(repos, ctx, target, report)
        return report

    # ------------------------------------------------------------------ fetching
    async def _fetch(self, repos: Repositories, ctx: RunContext, report: DataReport) -> None:
        assert self._provider is not None
        now = ctx.now()
        budget = self._d.max_requests_per_run
        if await _due(repos, MATCHES_KEY, now, timedelta(minutes=self._d.matches_interval_minutes)):
            found, skipped = await self._provider.matches(
                (now - timedelta(days=self._d.days_back)).date(),
                (now + timedelta(days=self._d.days_ahead)).date(),
                list(self._d.competitions),
            )
            budget -= 1
            report.requests += 1
            report.skipped_items += skipped
            for data in found:
                _, newly = await repos.sports_data.upsert_match(
                    data, self._d.competitions.get(data.competition_code), now
                )
                report.matches += 1
                report.newly_finished += int(newly)
            await repos.settings.set(MATCHES_KEY, now.isoformat(), now)
            await repos.commit()
        every = timedelta(hours=self._d.standings_interval_hours)
        for code in self._d.standings_competitions:
            if budget <= 0:
                break
            if not await _due(repos, STANDINGS_KEY + code, now, every):
                continue
            rows = await self._provider.standings(code)
            budget -= 1
            report.requests += 1
            if rows:
                await repos.sports_data.save_standings(
                    self._provider.name, code, self._d.competitions.get(code), rows, now
                )
                report.standings.append(code)
            await repos.settings.set(STANDINGS_KEY + code, now.isoformat(), now)
            await repos.commit()

    # ------------------------------------------------------------------ posts
    async def named(self, repos: Repositories, match: Match) -> NamedMatch:
        return NamedMatch(
            home_fa=await fa_team(repos, match.home_name, match.home_short),
            away_fa=await fa_team(repos, match.away_name, match.away_short),
            competition_fa=self.competition_fa(match.competition_code),
            scheduled_at=match.scheduled_at,
            status=match.status,
            home_score=match.home_score,
            away_score=match.away_score,
        )

    def _hashtags(self, match: Match) -> list[str]:
        tags: list[str] = []
        sport = self._cfg.sports.get(match.sport)
        if sport is not None:
            tags.append(sport.hashtag)
        comp = self._cfg.sports.competition(match.competition)
        if comp is not None and comp.hashtag:
            tags.append(comp.hashtag)
        tags.append("نتیجه")
        return tags

    async def _results(
        self, repos: Repositories, ctx: RunContext, target: Target, report: DataReport
    ) -> None:
        since = ctx.now() - timedelta(hours=self._d.result_post_max_age_hours)
        # kick-off + ~3 h of play: a match first seen long after it ended is old news
        oldest_kickoff = since - timedelta(hours=3)
        for match in await repos.sports_data.result_pending(
            since, self._d.result_post_competitions
        ):
            if match.scheduled_at < oldest_kickoff:
                continue
            text = render_result_post(await self.named(repos, match), self._hashtags(match))
            outcome = await self._publisher.publish_text(
                repos, ctx, target, f"result:{match.provider}:{match.external_id}", text
            )
            report.results[outcome] = report.results.get(outcome, 0) + 1
            if outcome in ("sent", "exists", "uncertain"):
                match.result_posted_at = ctx.now()
                await repos.commit()
            if outcome == "rate_limited":
                break

    async def _fixtures(
        self, repos: Repositories, ctx: RunContext, target: Target, report: DataReport
    ) -> None:
        assert self._d.fixtures_post_hour is not None
        tz = ZoneInfo(self._cfg.pipeline.timezone)
        local = ctx.now().astimezone(tz)
        if local.hour < self._d.fixtures_post_hour:
            return
        day = local.date()
        key = FIXTURES_KEY + day.isoformat()
        if await repos.settings.get(key):
            return
        start = datetime.combine(day, time.min, tz).astimezone(ctx.now().tzinfo)
        matches = await repos.sports_data.scheduled_between(
            start, start + timedelta(days=1), self._d.fixtures_competitions
        )
        upcoming = [m for m in matches if m.scheduled_at >= ctx.now() - timedelta(hours=2)]
        if not upcoming:
            return
        named = [await self.named(repos, m) for m in upcoming]
        day_fa = f"{WEEKDAYS_FA[day.weekday()]} {fa(day.isoformat())}"
        text = render_fixtures(day_fa, named, self._cfg.pipeline.publish.message_limit)
        outcome = await self._publisher.publish_text(
            repos, ctx, target, f"fixtures:{day.isoformat()}", text
        )
        report.fixtures = outcome
        if outcome in ("sent", "exists", "uncertain"):
            await repos.settings.set(key, ctx.now().isoformat(), ctx.now())
            await repos.commit()


# ------------------------------------------------------------------ news cross-check


async def check_news(
    repos: Repositories, config: AppConfig, text: str, scores: list[str], at: datetime
) -> DataCheck | None:
    """Spec C7: a report's score against a finished match from the data (None = nothing to
    compare). Only football, only with the data stage configured."""
    if not config.pipeline.sports_data.cross_check or not scores:
        return None
    rows = await repos.sports_data.finished_between(
        at - timedelta(hours=36), at + timedelta(hours=3)
    )
    known: list[KnownMatch] = []
    for m in rows:
        if m.home_score is None or m.away_score is None:
            continue
        known.append(
            KnownMatch(
                match_id=m.id,
                home=frozenset(await _spellings(repos, m.home_name, m.home_short)),
                away=frozenset(await _spellings(repos, m.away_name, m.away_short)),
                home_score=m.home_score,
                away_score=m.away_score,
                home_name=m.home_short or m.home_name,
                away_name=m.away_short or m.away_name,
            )
        )
    return cross_check(text, scores, known)


async def _spellings(repos: Repositories, name: str, short: str) -> set[str]:
    out = {k for k in (normalize_for_match(name), normalize_for_match(short)) if len(k) >= 3}
    for key in list(out):
        row = await repos.glossary.by_key(key)
        if row is not None:
            out |= {normalize_for_match(a) for a in (row.original_name, *(row.aliases or ()))}
    return {s for s in out if len(s) >= 3}


def data_contradiction(check: DataCheck, source_name: str) -> dict[str, str]:
    return {
        "field": "score",
        "a_source": DATA_SOURCE_NAME,
        "a_value": f"{check.home} {check.data_score} {check.away}",
        "b_source": source_name,
        "b_value": "، ".join(check.news_scores),
    }
