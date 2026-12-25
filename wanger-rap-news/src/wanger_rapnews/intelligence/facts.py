"""Entities and claims of one event member (spec §11 Phase 3; docs/DECISIONS.md D-32, D-34).

One AI call per item (``extract_facts``), in the scheduler role with the article jobs (slow
calls never delay a channel post). Its answer is checked against THE ITEM'S OWN TEXT
(processing/facts.py) before anything is stored:

- names → the registry: a known spelling links the artist / label; an unknown one becomes a
  candidate (``verified`` false, shown in /artists as «پیشنهادی») — never a fact about a person
  (golden rule 9: real names, cities and countries come from admins only);
- works → ``tracks`` / ``albums`` rows (their release fields are Phase 4's, from claims);
- claims → ``claims`` of the event with this item's ``evidence`` (a verbatim quote);
then the event's status is computed again (``status.py``).
"""

from __future__ import annotations

import logging
from datetime import datetime

from wanger_rapnews.ai.provider import AIBlocked, AIBudgetExhausted, AIFailed, AIUnavailable
from wanger_rapnews.ai.service import AIService
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.enums import (
    ArtistCategory,
    EntityKind,
    EntityRole,
    MemberRole,
    ReleaseStatus,
    Verification,
)
from wanger_rapnews.intelligence.edited import edit_mark
from wanger_rapnews.intelligence.events import merge_names
from wanger_rapnews.intelligence.items import ItemRef, describe
from wanger_rapnews.intelligence.mentions import registry_mentions
from wanger_rapnews.intelligence.rap import RapIntel, item_urls
from wanger_rapnews.intelligence.status import StatusService
from wanger_rapnews.ports import Clock
from wanger_rapnews.processing.classify import KeywordSet
from wanger_rapnews.processing.facts import CheckedFacts, check_facts, still_quoted
from wanger_rapnews.processing.similarity import name_key
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Album, Article, Event, EventMember, TelegramPost, Track
from wanger_rapnews.storage.repositories import Repos
from wanger_rapnews.workers.errors import Deferred, RetryLater

log = logging.getLogger("wanger_rapnews.facts")

FACTS = "extract_facts"


class FactsService:
    def __init__(
        self,
        db: Database,
        cfg: AppConfig,
        clock: Clock,
        ai: AIService,
        status: StatusService,
        rap: RapIntel | None = None,
    ) -> None:
        self._db = db
        self._cfg = cfg
        self._clock = clock
        self._ai = ai
        self._status = status
        #: Phase 4: release evidence of the works an item names (D-40)
        self._rap = rap
        #: D-57: words that say a work is still to come (config/classification.yaml)
        self._upcoming = KeywordSet.of(cfg.classification.upcoming)

    async def run(self, ref: ItemRef, *, edit: str | None = None) -> str:
        """The ``intel`` / ``article_intel`` job of one member (``edit``: D-56, a source edit —
        what the edited text no longer quotes goes first, then the AI reads it again)."""
        if edit is not None:
            stopped = await self._edited(ref, edit)
            if stopped is not None:
                return stopped
        cfg = self._cfg.pipeline.intelligence
        async with self._db.tx() as repos:
            member = await repos.events.member_for(**ref.ids())
            if member is None:
                return "no_event"
            if member.facts_status in ("done", "skipped", "failed"):
                event_id = member.event_id
                done = member.facts_status
            else:
                done = None
        if done is not None:  # a retried job: the facts are stored, the refresh is redone
            await self._status.refresh(event_id)
            return f"skip:{done}"
        async with self._db.tx() as repos:
            member = await repos.events.member_for(**ref.ids())
            if member is None:
                return "no_event"
            item = await describe(repos, self._cfg, ref)
            if item is None:
                return "missing"
            member_id = member.id
        why = await self._ai.usable()
        if why == "budget":
            raise Deferred(cfg.facts_retry_minutes * 60, "ai_budget")
        if why is not None:
            await self._finish(member_id, "skipped", why, item.text[: cfg.facts_text_chars])
            return f"skipped:{why}"
        text = item.text[: cfg.facts_text_chars]
        provider = self._ai.provider
        post_id, article_id = ref.ai_ids()
        try:
            output = await self._ai.run(
                FACTS, post_id, lambda: provider.extract_facts(text), article_id=article_id
            )
        except AIBudgetExhausted:
            raise Deferred(cfg.facts_retry_minutes * 60, "ai_budget") from None
        except AIUnavailable as exc:
            await self._finish(member_id, "skipped", type(exc).__name__, text)
            return "skipped:unavailable"
        except AIBlocked:  # a safety block will not change on a retry: the item keeps no facts
            await self._finish(member_id, "failed", "blocked", text)
            return "failed:blocked"
        except AIFailed:
            raise RetryLater("ai_failed", delay=cfg.facts_retry_minutes * 60) from None
        checked = check_facts(
            output, text, rumor_in_text=item.rumor, cfg=cfg, upcoming=self._upcoming
        )
        now = self._clock.now()
        async with self._db.tx() as repos:
            member = await repos.events.member(member_id)
            if member is None or member.facts_status == "done":
                return "stale"
            event = await repos.events.get_for_update(member.event_id)
            if event is None:
                return "no_event"
            row = await (repos.posts.get(ref.id) if ref.is_post else repos.articles.get(ref.id))
            await self._store(repos, event, member, checked, now, row)
            member.facts_status = "done"
            event_id = event.id
            post_id, article_id = ref.ai_ids()
            await repos.logs.add(
                "facts", now, post_id=post_id, article_id=article_id, event_id=event_id,
                found=checked.summary(),
            )  # fmt: skip
        outcome = await self._status.refresh(event_id)
        return f"facts:{len(checked.claims)}:{outcome}"

    async def _edited(self, ref: ItemRef, edit: str) -> str | None:
        """D-56, before the AI reads an edited post again: its evidence whose quote the edited
        text no longer has goes (a claim left without evidence too, unless a diss stands on
        it), and so does its evidence about a work. What it still quotes stays: the AI's new
        answer only adds and replaces. None = go on (the facts are pending again); a job for an
        older edit does nothing, the newest edit has its own."""
        now = self._clock.now()
        async with self._db.tx() as repos:
            member = await repos.events.member_for(**ref.ids())
            if member is None:
                return "no_event"
            post = await repos.posts.get(ref.id) if ref.is_post else None
            if post is None:
                return "missing"
            if edit_mark(post) != edit:
                return "stale"
            item = await describe(repos, self._cfg, ref)
            if item is None:
                return "missing"
            pieces = await repos.events.member_evidence(member.id)
            stands = still_quoted(item.text, [piece.quote for piece in pieces])
            gone = [piece.id for piece, ok in zip(pieces, stands, strict=True) if not ok]
            await repos.events.delete_evidence(gone)
            works = await self._forget_works(repos, member, item.text, post)
            member.facts_status = "pending"
            event_id = member.event_id
            await repos.logs.add(
                "facts_edited", now, post_id=post.id, event_id=event_id, edit=edit,
                dropped=len(gone), kept=len(pieces) - len(gone), works=works or None,
            )  # fmt: skip
        if gone or works:
            await self._status.refresh(event_id)
        return None

    @staticmethod
    async def _forget_works(
        repos: Repos, member: EventMember, text: str, item: TelegramPost
    ) -> int:
        """D-56: the member's evidence about its event's works that the edited post no longer
        has (its quote, or — for a link-only piece — its links). The works changed."""
        urls = set(item_urls(item))
        changed = 0
        for table in (Album, Track):
            for work in await repos.works.of_event(table, member.event_id):
                facts = dict(work.facts or {})
                entries = list(facts.get("evidence") or [])
                kept = [
                    entry
                    for entry in entries
                    if entry.get("member") != member.id
                    or (
                        still_quoted(text, [entry.get("quote")])[0]
                        if entry.get("quote")
                        else any(url in urls for url in entry.get("urls") or [])
                    )
                ]
                if len(kept) != len(entries):
                    facts["evidence"] = kept
                    work.facts = facts
                    changed += 1
        return changed

    async def _finish(self, member_id: int, status: str, why: str, text: str = "") -> None:
        """The item keeps no AI facts; D-63: the registry's safe spellings in ``text`` are
        linked instead (trends, timeline)."""
        async with self._db.tx() as repos:
            member = await repos.events.member(member_id)
            if member is not None and member.facts_status == "pending":
                member.facts_status = status
                now = self._clock.now()
                linked: list[int] = []
                event = await repos.events.get(member.event_id) if text else None
                if event is not None:
                    linked = await registry_mentions(repos, self._cfg, event, text, now)
                await repos.logs.add(
                    "facts_" + status, now, event_id=member.event_id, why=why, registry=linked
                )

    # ---------------------------------------------------------------- storing
    async def _store(
        self,
        repos: Repos,
        event: Event,
        member: EventMember,
        facts: CheckedFacts,
        now: datetime,
        item: TelegramPost | Article | None = None,
    ) -> None:
        cfg = self._cfg.pipeline.intelligence
        scene = event.scene
        names: list[str] = []
        # ---- artists
        keyed = [(name, role, name_key(name)) for name, role in facts.artists]
        known = await repos.artists.by_keys(scene, [k for _, _, k in keyed if k])
        artist_ids: dict[str, int] = {}
        for name, role, key in keyed:
            if not key:
                continue
            artist = known.get(key)
            if artist is None and cfg.auto_candidates:
                category = (
                    ArtistCategory.PRODUCER if role is EntityRole.PRODUCER else ArtistCategory.OTHER
                )
                artist = await repos.artists.add_candidate(scene, name, key, category.value, now)
            if artist is None:
                continue
            artist_ids[key] = artist.id
            names.append(artist.name_key)
            await repos.events.add_entity(
                event.id, EntityKind.ARTIST.value, artist.id, role.value, now
            )
        await repos.artists.mentioned(sorted(set(artist_ids.values())), now)
        # ---- labels
        label_keys = [(name, name_key(name)) for name in facts.labels]
        known_labels = await repos.labels.by_keys(scene, [k for _, k in label_keys if k])
        label_ids: list[int] = []
        for name, key in label_keys:
            if not key:
                continue
            label = known_labels.get(key)
            if label is not None:
                label_id = label.id
            elif cfg.auto_candidates:
                label_id = await repos.labels.add(scene, name, key, now)
            else:
                continue
            label_ids.append(label_id)
            names.append(key)
            await repos.events.add_entity(
                event.id, EntityKind.LABEL.value, label_id, EntityRole.MENTIONED.value, now
            )
        await repos.labels.mentioned(sorted(set(label_ids)), now)
        # ---- works (tracks / albums)
        main_artist = next(
            (artist_ids.get(k) for _, role, k in keyed if role is EntityRole.MAIN), None
        )
        releases = {r.title: r for r in facts.releases}
        for title, kind, artist_name in facts.works:
            title_key = name_key(title)
            if not title_key:
                continue
            artist_key = name_key(artist_name) if artist_name else ""
            artist_id = artist_ids.get(artist_key) if artist_key else main_artist
            table: type[Album] | type[Track] = Album if kind.is_album else Track
            work_id = await repos.works.upsert(
                table,
                {
                    "scene": scene,
                    "title": title[:300],
                    "title_key": title_key[:300],
                    "work_key": f"{artist_id or '-'}|{title_key}"[:420],
                    "kind": kind.value,
                    "artist_id": artist_id,
                    "featured": [],
                    "producers": [],
                    "release_date": None,
                    "platforms": [],
                    "official_url": None,
                    "status": ReleaseStatus.UNCONFIRMED.value,
                    "facts": {},
                    "event_id": event.id,
                    "first_seen_at": now,
                    "last_seen_at": now,
                    "created_at": now,
                    "updated_at": now,
                },
            )
            names.append(title_key)
            entity = EntityKind.ALBUM if kind.is_album else EntityKind.TRACK
            await repos.events.add_entity(
                event.id, entity.value, work_id, EntityRole.MAIN.value, now
            )
            if self._rap is not None:  # Phase 4: what this item says about the release
                entry = self._rap.release_evidence(
                    member, event, releases.get(title), item, single_work=len(facts.works) == 1
                )
                work = await repos.works.get(table, work_id) if entry is not None else None
                if work is not None and entry is not None:
                    self._rap.add_evidence(work, entry)
        names += [name_key(name) for name in facts.events]
        event.names = merge_names(event.names or [], names)
        event.updated_at = now
        # ---- claims and evidence
        lead = member.role == MemberRole.LEAD.value
        main_key: str | None = None
        for claim in facts.claims:
            claim_id = await repos.events.claim_id(
                event.id,
                claim.key,
                {
                    "kind": claim.kind.value,
                    "slot": claim.slot.value,
                    "main": False,
                    "status": Verification.UNVERIFIED.value,
                    "confidence": 0,
                    "origins": 0,
                    "versions": [],
                    "created_at": now,
                    "updated_at": now,
                },
            )
            await repos.events.put_evidence(
                {
                    "claim_id": claim_id,
                    "member_id": member.id,
                    "stance": claim.stance.value,
                    "value": claim.value,
                    "value_key": claim.value_key,
                    "quote": claim.quote,
                    "hedged": claim.hedged,
                    "attributed_to": claim.attributed_to,
                    "created_at": now,
                }
            )
            if lead and claim.main:
                main_key = claim.key
        if lead and main_key is None and facts.claims:
            main_key = facts.claims[0].key  # the lead's first claim is its headline fact
        if main_key is not None:  # the lead's headline fact is the event's main claim
            for row in await repos.events.claims(event.id):
                row.main = row.claim_key == main_key
