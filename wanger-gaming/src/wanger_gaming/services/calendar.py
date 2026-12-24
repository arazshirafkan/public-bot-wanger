"""CALENDAR: upcoming releases from IGDB, and one post a week about them.

The bot's own news comes first: a game whose release date in our approved news differs from the
calendar's is left out of the post, never shown with a date we know to be doubtful.

The weekly post holds names, platforms and dates only, so it needs no AI: its text in every
language is made from the language pack and stored like a checked translation. Then it goes through
the same queues as any other item (claim → send → record).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

from wanger_gaming.adapters.igdb import CalendarError
from wanger_gaming.config.models import AppConfig
from wanger_gaming.db.repositories import Repositories
from wanger_gaming.db.tables import BaseTextRow, CalendarRow, Translation
from wanger_gaming.domain.base_text import Certainty
from wanger_gaming.domain.enums import ArticleStatus, EventType
from wanger_gaming.domain.feed import RawEntry
from wanger_gaming.domain.gaming import GamingClassifier
from wanger_gaming.domain.languages import LanguageRules, PartialDate
from wanger_gaming.domain.normalize import entry_to_draft, url_policy
from wanger_gaming.domain.releases import Relation, Step, current_date, date_of, relation
from wanger_gaming.domain.stories import game_key
from wanger_gaming.ports import CalendarSource
from wanger_gaming.services.context import RunContext
from wanger_gaming.services.languages import Rules
from wanger_gaming.services.releases import by_game

SOURCE_ID = "igdb"
SITE = "https://www.igdb.com/"
TRIED_KEY = "calendar_tried_at"
DONE_KEY = "calendar_done_at"
RETRY = timedelta(hours=1)
#: made by rules: stored under this version instead of a prompt's
VERSION = "calendar_v1"
AGREES = (Relation.SAME, Relation.NARROWER)


def line(rules: LanguageRules, row: CalendarRow, *, year: bool = False) -> str:
    date = date_of(row.release)
    assert date is not None
    shown = date if year else PartialDate(None, date.month, date.day)
    names = [rules.cfg.platform_names.get(p, p) for p in row.platforms]
    return f"• {rules.format_date(shown)} — {row.game}" + (
        f" ({', '.join(names)})" if names else ""
    )


class CalendarService:
    def __init__(self, config: AppConfig, source: CalendarSource | None, rules: Rules) -> None:
        self._cfg = config
        self._c = config.pipeline.calendar
        self._source = source
        self._rules = rules

    @property
    def on(self) -> bool:
        return self._source is not None and self._c.enabled

    # ---------------------------------------------------------------- refresh
    async def refresh(self, repos: Repositories, ctx: RunContext) -> int | None:
        """Once a day; after a failure again an hour later. None: nothing was due."""
        if self._source is None or not self._c.enabled:
            return None
        now = ctx.now()
        for key, wait in ((DONE_KEY, timedelta(hours=self._c.refresh_hours)), (TRIED_KEY, RETRY)):
            last = await repos.settings.get(key)
            if last and now - datetime.fromisoformat(str(last)) < wait:
                return None
        await repos.settings.set(TRIED_KEY, now.isoformat(), now)
        await repos.commit()
        try:
            entries = await self._source.upcoming(now)
        except CalendarError as exc:
            ctx.error(f"calendar: {exc}")
            await ctx.event(repos, "warning", "calendar_failed", error=str(exc))
            await repos.commit()
            return None
        if entries:  # an empty answer is a problem of theirs: the last calendar stays
            aliases = self._cfg.pipeline.stories.game_aliases
            await repos.calendar.replace(
                [
                    CalendarRow(
                        game=e.game,
                        game_key=game_key(e.game, aliases),
                        platforms=list(e.platforms),
                        release={
                            "year": e.date.year,
                            "month": e.date.month,
                            "day": e.date.day,
                            "quarter": e.date.quarter,
                        },
                        day=f"{e.date.year:04d}-{e.date.month:02d}-{e.date.day:02d}"
                        if e.date.month and e.date.day
                        else None,
                        hypes=e.hypes,
                        url=e.url[:500],
                        updated_at=now,
                    )
                    for e in entries
                ]
            )
        await repos.settings.set(DONE_KEY, now.isoformat(), now)
        await repos.commit()
        return len(entries)

    # ---------------------------------------------------------------- against our own news
    async def undisputed(
        self, repos: Repositories, rows: Sequence[CalendarRow]
    ) -> list[CalendarRow]:
        """Without the games whose date in our news is different, withdrawn or cancelled."""
        doubtful: set[str] = set()
        for _, statements, changes in await by_game(repos, sorted({r.game_key for r in rows})):
            key, ours = statements[0].game_key, current_date(changes)
            if ours is None or ours.statement.date is None:
                if any(c.step in (Step.CANCELLED, Step.UNDATED) for c in changes):
                    doubtful.add(key)
                continue
            for theirs in (date_of(r.release) for r in rows if r.game_key == key):
                same = theirs and relation(ours.statement.date, theirs) in AGREES
                if not same:
                    doubtful.add(key)
        return [r for r in rows if r.game_key not in doubtful]

    # ---------------------------------------------------------------- the weekly post
    async def weekly(self, repos: Repositories, ctx: RunContext, languages: Sequence[str]) -> bool:
        """True: this week's post was put into the queues."""
        now = ctx.now()
        source = self._cfg.source(SOURCE_ID)
        due = now.weekday() == self._c.weekly_weekday and now.hour >= self._c.weekly_hour_utc
        if not (self.on and self._c.weekly_post and due and languages) or source is None:
            return False
        week = now.isocalendar()
        external_id = f"calendar:{week.year}-W{week.week:02d}"
        if await repos.articles.known_external_ids(SOURCE_ID, [external_id]):
            return False
        last = now + timedelta(days=self._c.weekly_days - 1)
        rows = await repos.calendar.between(now.date().isoformat(), last.date().isoformat())
        rows = await self.undisputed(repos, rows)
        chosen = sorted(rows, key=lambda r: -r.hypes)[: self._c.weekly_max_games]
        if len({r.game for r in chosen}) < self._c.weekly_min_games:
            return False
        chosen.sort(key=lambda r: (str(r.day), -r.hypes))

        def text(code: str) -> tuple[str, str]:
            rules = self._rules[code]
            return rules.cfg.labels["calendar"], "\n".join(line(rules, r) for r in chosen)

        title, summary = text("en")
        cfg = self._cfg.pipeline
        entry = RawEntry(external_id, SITE, title, "", "", None, now)
        draft = entry_to_draft(entry, source, now, cfg.ingest, cfg.dedup, url_policy(cfg.dedup))
        found = GamingClassifier(self._cfg.gaming, cfg.classification).classify(
            title, "", [], language="en", scope=source.scope
        )
        article = await repos.articles.insert(
            draft, ArticleStatus.QUEUED, now, reason="weekly calendar", classification=found
        )
        article.event_type = EventType.RELEASE_DATE.value
        article.certainty = Certainty.REPORT.value
        article.importance_score = self._c.weekly_priority
        base = await repos.texts.add_base(
            BaseTextRow(
                article_id=article.id,
                origin="rules",
                prompt_version=VERSION,
                title=title,
                summary=summary,
                platforms=[],
                names=[r.game for r in chosen],
                created_at=now,
            )
        )
        article.base_text_id = base.id
        for code in self._cfg.languages.languages:
            if code != "en":
                shown, body = text(code)
                await repos.texts.add_translation(
                    Translation(
                        base_text_id=base.id,
                        language=code,
                        prompt_version=VERSION,
                        title=shown,
                        summary=body,
                        status="ok",
                        created_at=now,
                    )
                )
        await repos.deliveries.open(article, languages, now, self._c.weekly_priority)
        await ctx.event(repos, "info", "weekly_calendar", article=article.id, games=len(chosen))
        await repos.commit()
        return True
