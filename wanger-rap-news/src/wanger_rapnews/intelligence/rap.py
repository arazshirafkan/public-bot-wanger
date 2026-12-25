"""Phase 4, rap-specific (spec §11; docs/DECISIONS.md D-37 … D-41).

``RapIntel`` works inside the status service's transactions (``status.py``):

- **importance** (0–100, ``processing/importance.py``) after each refresh and at publish time;
- **breaking news** «🚨 خبر فوری»: decided at publish time (the post goes out with the mark)
  or later, when a second source raised the event's line (the published message is edited in
  place, ``breaking.edit_published``); never for a rumour or one unconfirmed report;
- **disses** (``processing/disses.py``): one row per event whose claims SAY there was a diss
  or a beef — never from similar texts; «تأییدنشده» unless that claim is official / confirmed;
- **release intelligence** (``processing/releases.py``): the works the event names get their
  fields from all the evidence collected about them, each field with its own status.

``TrendService`` computes what is trending (``processing/trending.py``) for /trending and stores
a snapshot (``trending_topics``) from the collector every ``trending.snapshot_minutes``.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta
from typing import Any

from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.enums import EntityKind, EntityRole, ReleaseStatus
from wanger_rapnews.ports import Clock
from wanger_rapnews.processing.disses import (
    ClaimLine,
    diss_claim,
    diss_kind,
    diss_status,
    target_names,
)
from wanger_rapnews.processing.facts import CheckedRelease
from wanger_rapnews.processing.importance import (
    BreakingCheck,
    Scored,
    Signals,
    breaking_refusals,
    importance,
)
from wanger_rapnews.processing.releases import consolidate, platform_name, platform_of_url
from wanger_rapnews.processing.similarity import name_key
from wanger_rapnews.processing.trending import Count, Trend, trends
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import (
    Album,
    Article,
    Claim,
    Event,
    EventMember,
    TelegramPost,
    Track,
)
from wanger_rapnews.storage.repositories import Repos

log = logging.getLogger("wanger_rapnews.rap")

#: the admins' switch (``/settings breaking off``)
BREAKING_ENABLED_KEY = "breaking.enabled"
TRENDING_SNAPSHOT_KEY = "trending.last_snapshot"
#: evidence entries kept per work (the oldest go first)
MAX_WORK_EVIDENCE = 50
_URL = re.compile(r"https?://[^\s<>\"'«»]+", re.IGNORECASE)
#: D-58: the columns of a work an admin can set by hand (``/release <a12> <field> <value>``);
#: kept in ``facts.admin`` and applied after every consolidation, so a source never undoes them
ADMIN_FIELDS = (
    "release_date",
    "status",
    "official_url",
    "featured",
    "producers",
    "platforms",
    "artist_id",
)
ADMIN_LISTS = ("featured", "producers", "platforms")


def _iso_day(value: Any) -> date | None:
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def apply_admin(work: Album | Track) -> None:
    """D-58: an admin's own values win over what the sources said (the work's title, kind and
    key never change: they are what later news is matched by)."""
    for name, entry in ((work.facts or {}).get("admin") or {}).items():
        if name not in ADMIN_FIELDS or not isinstance(entry, dict):
            continue
        value = entry.get("value")
        if name == "release_date":
            day = _iso_day(value)
            if day is not None or value is None:  # a broken value changes nothing
                work.release_date = day
        elif name == "status":
            if value in {s.value for s in ReleaseStatus}:
                work.status = str(value)
        elif name == "official_url":
            work.official_url = str(value) if value else None
        elif name in ADMIN_LISTS:
            setattr(work, name, [str(v) for v in value] if isinstance(value, list) else [])
        elif name == "artist_id":
            work.artist_id = int(value) if isinstance(value, int) else None


def _ai_importance(item: TelegramPost | Article | None) -> int | None:
    value = ((item.scores or {}) if item is not None else {}).get("importance")
    return int(value) if isinstance(value, int | float) else None


def item_urls(item: TelegramPost | Article) -> list[str]:
    """The links an item shows: written in its text, or behind its text links."""
    if isinstance(item, Article):
        return []
    text = (item.text or "") + "\n" + (item.caption or "")
    found = [m.group(0).rstrip(".,;:!?)]}") for m in _URL.finditer(text)]
    for entity in item.entities or []:
        if entity.get("type") == "text_link" and isinstance(entity.get("url"), str):
            found.append(str(entity["url"]))
    out: list[str] = []
    for url in found:
        if url not in out:
            out.append(url)
    return out


def origin_key(member: EventMember) -> str:
    """Same channel / site, or a forward of a channel: the same origin (D-35, without the
    SimHash part, which only the event's own members can use)."""
    return f"chat:{member.forwarded_from}" if member.forwarded_from else member.source_key


class RapIntel:
    def __init__(self, cfg: AppConfig, clock: Clock) -> None:
        self._cfg = cfg
        self._clock = clock

    # ---------------------------------------------------------------- importance
    async def score(
        self,
        repos: Repos,
        event: Event,
        lead: TelegramPost | Article | None = None,
        *,
        store: bool = True,
    ) -> Scored | None:
        """``store`` False: computed only (the publish transaction never writes the event row:
        the collector's refresh locks the event before the items, the publisher the other way
        round, D-38)."""
        cfg = self._cfg.pipeline.importance
        if not cfg.enabled:
            return None
        if lead is None:
            lead = await self._lead(repos, event)
        signals = Signals(
            categories=tuple(event.categories or ()),
            artist_priority=await repos.rap.artist_priority(event.id),
            origins=max(event.origin_count or 0, 1),
            line=event.verification or (lead.verification if lead is not None else None),
            source_priority=await repos.rap.source_priority(event.id),
            ai=_ai_importance(lead),
        )
        scored = importance(signals, cfg)
        if store:
            event.importance = scored.score
            event.importance_details = scored.details()
        return scored

    @staticmethod
    async def _lead(repos: Repos, event: Event) -> TelegramPost | Article | None:
        if event.lead_post_id is not None:
            return await repos.posts.get(event.lead_post_id)
        if event.lead_article_id is not None:
            return await repos.articles.get(event.lead_article_id)
        return None

    # ---------------------------------------------------------------- breaking
    async def breaking_on(self, repos: Repos) -> bool:
        cfg = self._cfg.pipeline.breaking
        return cfg.enabled and bool(await repos.settings.get(BREAKING_ENABLED_KEY, True))

    async def refusals(
        self, repos: Repos, event: Event, score: int | None, line: str | None, now: datetime
    ) -> list[str]:
        """Why the event is not breaking news now (empty: it is, D-38)."""
        if event.breaking_at is not None:
            return ["already"]
        if score is None:
            return ["no_importance"]
        if not await self.breaking_on(repos):
            return ["switched_off"]
        check = BreakingCheck(
            importance=score,
            line=line,
            categories=tuple(event.categories or ()),
            age_minutes=(now - event.first_seen_at).total_seconds() / 60,
            last_hour=await repos.rap.breaking_since(event.scene, now - timedelta(hours=1)),
            last_day=await repos.rap.breaking_since(event.scene, now - timedelta(days=1)),
        )
        return breaking_refusals(check, self._cfg.pipeline.breaking)

    async def _log_refusal(
        self, repos: Repos, event: Event, refusals: list[str], score: int | None, now: datetime
    ) -> None:
        if refusals and set(refusals) <= {"hourly_cap", "daily_cap"}:  # only the caps held it
            await repos.logs.add(
                "breaking_capped", now, event_id=event.id, importance=score, caps=refusals
            )

    async def make_breaking(
        self, repos: Repos, event: Event, line: str | None, now: datetime
    ) -> bool:
        """Mark the (locked) event as breaking news now, if it qualifies."""
        found = await self.refusals(repos, event, event.importance, line, now)
        if found:
            await self._log_refusal(repos, event, found, event.importance, now)
            return False
        event.breaking_at = now
        await repos.logs.add(
            "breaking", now, event_id=event.id, importance=event.importance, line=line
        )
        return True

    def fresh_breaking(self, event: Event, now: datetime) -> bool:
        """An item of a breaking event that goes out now still carries «🚨» — unless the
        event is no longer fresh (an admin approved it much later)."""
        if event.breaking_at is None:
            return False
        limit = self._cfg.pipeline.breaking.max_age_minutes * 60
        return (now - event.breaking_at).total_seconds() <= limit

    async def before_publish(
        self, repos: Repos, item: TelegramPost | Article, event: Event, now: datetime
    ) -> None:
        """In the publish transaction, before the message is built: only the ITEM is written
        («🚨» on it); the event gets its mark in ``after_publish``."""
        if item.breaking_at is not None:
            return
        if event.breaking_at is not None:
            if self.fresh_breaking(event, now):
                item.breaking_at = now
            return
        is_lead = item.id in (event.lead_post_id, event.lead_article_id)
        scored = await self.score(repos, event, item if is_lead else None, store=False)
        score = scored.score if scored is not None else None
        line = event.verification or item.verification
        found = await self.refusals(repos, event, score, line, now)
        if found:
            await self._log_refusal(repos, event, found, score, now)
            return
        item.breaking_at = now
        await repos.logs.add(
            "breaking", now, event_id=event.id, importance=score, line=line,
            post_id=item.id if isinstance(item, TelegramPost) else None,
            article_id=item.id if isinstance(item, Article) else None,
        )  # fmt: skip

    async def after_publish(
        self, repos: Repos, item: TelegramPost | Article | None, event: Event
    ) -> None:
        """In ``StatusService.after_publish`` (the event is locked there): its importance, and
        the breaking mark its item went out with."""
        await self.score(repos, event)
        if item is not None and item.breaking_at is not None and event.breaking_at is None:
            event.breaking_at = item.breaking_at

    # ---------------------------------------------------------------- after a refresh
    async def on_refresh(
        self, repos: Repos, event: Event, claims: list[Claim], now: datetime
    ) -> bool:
        """Importance, disses and releases of the event; True when it just became breaking
        news (its published items then get «🚨» by an edit, status.py)."""
        await self.score(repos, event)
        await self.update_diss(repos, event, claims, now)
        await self.update_releases(repos, event, now)
        if event.published_at is None:
            return False  # not out yet: decided at publish time (before_publish)
        return await self.make_breaking(repos, event, event.verification, now)

    # ---------------------------------------------------------------- disses
    async def update_diss(
        self, repos: Repos, event: Event, claims: list[Claim], now: datetime
    ) -> None:
        cfg = self._cfg.pipeline.disses
        if not cfg.enabled:
            return
        lines = [
            ClaimLine(c.kind, c.slot, c.status, c.origins, value=_top_value(c)) for c in claims
        ]
        stand = diss_claim(lines)
        kind = diss_kind(lines, event.categories or [])
        if stand is None or kind is None:
            return
        entities = await repos.events.entities(event.id)
        artists = [e for e in entities if e.kind == EntityKind.ARTIST.value]
        main = next((e.entity_id for e in artists if e.role == EntityRole.MAIN.value), None)
        to_id = None
        for name in target_names(lines):  # the other side as the claim's quote names it
            key = name_key(name)
            found = (await repos.artists.by_keys(event.scene, [key])).get(key) if key else None
            if found is not None:
                to_id = found.id
                break
        if to_id is None:
            to_id = next((e.entity_id for e in artists if e.role == EntityRole.TARGET.value), None)
        if to_id == main:
            to_id = None
        claim = next((c for c in claims if c.kind == stand.kind and c.slot == stand.slot), None)
        track = next(
            (
                e.entity_id
                for e in entities
                if e.kind == EntityKind.TRACK.value and e.role == EntityRole.MAIN.value
            ),
            None,
        )
        await repos.rap.put_diss(
            {
                "scene": event.scene,
                "event_id": event.id,
                "from_artist_id": main,
                "to_artist_id": to_id,
                "kind": kind.value,
                "status": diss_status(stand.status, cfg).value,
                "claim_id": claim.id if claim is not None else None,
                "line": stand.status,
                "origins": stand.origins,
                "track_id": track,
                "first_seen_at": event.first_seen_at,
                "created_at": now,
                "updated_at": now,
            }
        )

    # ---------------------------------------------------------------- releases
    def release_evidence(
        self,
        member: EventMember,
        event: Event,
        release: CheckedRelease | None,
        item: TelegramPost | Article | None,
        *,
        single_work: bool,
    ) -> dict[str, Any] | None:
        """One item's evidence about one work (stored in the work's ``facts``)."""
        cfg = self._cfg.pipeline.releases
        if not cfg.enabled:
            return None
        platforms = (
            [platform_name(p, cfg.platform_names) for p in release.platforms] if release else []
        )
        urls: list[str] = []
        if item is not None and single_work:  # a link belongs to the work only in a one-work text
            for url in item_urls(item):
                platform = platform_of_url(url, cfg.platform_hosts)
                if platform is not None:
                    urls.append(url[:2048])
                    if platform not in platforms:
                        platforms.append(platform)
        if release is None and not urls:
            return None
        return {
            "member": member.id,
            "event": event.id,
            "origin": origin_key(member),
            # D-35: the origin is worked out again from these (with the SimHash part)
            "source_key": member.source_key,
            "forwarded_from": member.forwarded_from,
            "simhash": member.simhash,
            "source": member.source_name,
            "reliability": member.reliability,
            "hedged": bool(release.hedged) if release else False,
            "status": release.status if release else None,
            "release_date": release.release_date if release else None,
            "featured": list(release.featured) if release else [],
            "producers": list(release.producers) if release else [],
            "label": release.label if release else None,
            "platforms": platforms,
            "urls": urls[:5],
            "quote": release.quote[:300] if release else None,
        }

    @staticmethod
    def add_evidence(work: Album | Track, entry: dict[str, Any]) -> None:
        facts = dict(work.facts or {})
        kept = [e for e in facts.get("evidence") or [] if e.get("member") != entry["member"]]
        facts["evidence"] = [*kept, entry][-MAX_WORK_EVIDENCE:]
        work.facts = facts

    async def update_releases(self, repos: Repos, event: Event, now: datetime) -> None:
        if not self._cfg.pipeline.releases.enabled:
            return
        intelligence = self._cfg.pipeline.intelligence
        for work in await repos.rap.works_for_update(event.id):
            evidence = list((work.facts or {}).get("evidence") or [])
            if not evidence:
                continue
            view = consolidate(evidence, intelligence)
            work.status = view.status.value
            work.release_date = view.release_date
            work.featured = view.featured
            work.producers = view.producers
            work.platforms = view.platforms
            work.official_url = view.official_url
            if view.label is not None:
                key = name_key(view.label)
                labels = await repos.labels.by_keys(work.scene, [key]) if key else {}
                if key in labels:
                    work.label_id = labels[key].id
            work.facts = {**(work.facts or {}), "fields": view.facts()}
            apply_admin(work)  # D-58
            work.updated_at = now


def _top_value(claim: Claim) -> str | None:
    """The value most origins give (``claims.versions``, written by the status refresh)."""
    best: tuple[int, str] | None = None
    for version in claim.versions or []:
        value = version.get("value")
        if not value or version.get("key") == "denied":
            continue
        origins = int(version.get("origins") or 0)
        if best is None or origins > best[0]:
            best = (origins, str(value))
    return best[1] if best else None


class TrendService:
    def __init__(self, db: Database, cfg: AppConfig, clock: Clock) -> None:
        self._db = db
        self._cfg = cfg
        self._clock = clock

    async def compute(self, repos: Repos, scene: str, hours: float | None = None) -> list[Trend]:
        cfg = self._cfg.pipeline.trending
        window = hours or cfg.window_hours
        now = self._clock.now()
        start = now - timedelta(hours=window)
        base_start = start - timedelta(days=cfg.baseline_days)
        found = await repos.rap.mentions(scene, start, now, include_end=True)
        before = {(k, i): n for k, i, n, _ in await repos.rap.mentions(scene, base_start, start)}
        removed = await repos.rap.inactive_artists(
            [i for k, i, _, _ in found if k == EntityKind.ARTIST.value]
        )
        counts = [
            Count((k, i), n, before.get((k, i), 0), tuple(events))
            for k, i, n, events in found
            if not (k == EntityKind.ARTIST.value and i in removed)
        ]
        return trends(counts, window_hours=window, baseline_hours=cfg.baseline_days * 24, cfg=cfg)

    async def snapshot(self) -> int:
        """The collector's step: a snapshot per channel language when one is due."""
        cfg = self._cfg.pipeline.trending
        if not cfg.enabled:
            return 0
        now = self._clock.now()
        stored = 0
        async with self._db.tx() as repos:
            last = await repos.settings.get(TRENDING_SNAPSHOT_KEY, None)
            if isinstance(last, str):
                try:
                    if now - datetime.fromisoformat(last) < timedelta(minutes=cfg.snapshot_minutes):
                        return 0
                except ValueError:
                    pass
            await repos.settings.set(TRENDING_SNAPSHOT_KEY, now.isoformat(), now)
            for scene in self._cfg.languages.codes:
                found = await self.compute(repos, scene)
                names = await repos.rap.entity_names([t.key for t in found])
                rows = [
                    {
                        "scene": scene,
                        "entity_kind": t.key[0],
                        "entity_id": t.key[1],
                        "name": names.get(t.key, "-")[:300],
                        "window_hours": cfg.window_hours,
                        "mentions": t.mentions,
                        "baseline": t.baseline,
                        "score": t.score,
                        "rank": rank,
                        "events": list(t.events)[:50],
                        "computed_at": now,
                    }
                    for rank, t in enumerate(found, start=1)
                ]
                await repos.rap.add_trends(rows)
                stored += len(rows)
            await repos.rap.purge_trends(now - timedelta(days=cfg.keep_days))
        return stored
