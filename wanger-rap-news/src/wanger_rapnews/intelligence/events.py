"""Events = story clusters (spec §6, §7, §11; docs/DECISIONS.md D-29, D-31).

Every item that passed the gates (a channel post after its dedup, an article after its
relevance check) joins ONE event of its scene, before any AI text is written for it:

1. its embedding (stored once per item and model; no AI or no embedding budget → no semantic
   match, the item opens its own event);
2. the open events of the scene seen in the last ``window_hours`` are compared with it
   (processing/similarity.py: cosine + names + time + categories), under a per-scene lock so two
   workers never open two events for one piece of news;
3. it joins the best match, or opens a new event as its lead.

An item that joins an event whose lead is still alive (waiting, approved, published — or
rejected by an admin) is a **semantic duplicate**: it is not published (``ignored_duplicate``,
level ``semantic``), it becomes one more source of the event, and an admin can still publish it
with /approve. Posts and articles meet in the same events (cross-type dedup). Exact and near
copies (Phase 1 dedup) join their original's event as duplicates too.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from wanger_rapnews.ai.provider import AIFailed, AIUnavailable
from wanger_rapnews.ai.service import EMBED, AIService
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.enums import (
    ArticleStatus,
    EntityKind,
    EntityRole,
    EventState,
    ItemKind,
    JobKind,
    LinkedBy,
    MemberRole,
    PostStatus,
    Reliability,
)
from wanger_rapnews.intelligence.items import Described, ItemRef, alive, describe
from wanger_rapnews.intelligence.mentions import registry_mentions
from wanger_rapnews.ports import Clock
from wanger_rapnews.processing.independence import Report, origins
from wanger_rapnews.processing.similarity import (
    add_to_centroid,
    best_match,
    latin_names,
    match,
    name_key,
    ngram_keys,
    normalize,
)
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Event, EventMember
from wanger_rapnews.storage.repositories import Repos

log = logging.getLogger("wanger_rapnews.events")

#: names kept on an event (the "shared names" signal)
MAX_EVENT_NAMES = 60
#: D-55: an item in one of these is out, or on its way out (a human or the semi-automatic rule
#: decided it): an admin's merge never touches it (the same values for posts and articles)
OUT = frozenset(
    {
        PostStatus.APPROVED.value,
        PostStatus.PUBLISHED.value,
        PostStatus.UNCERTAIN.value,
        ArticleStatus.APPROVED.value,
        ArticleStatus.PUBLISHED.value,
        ArticleStatus.UNCERTAIN.value,
    }
)
#: D-55: still undecided (in the pipeline, or waiting for an admin): after a merge it is a
#: duplicate of the merged event's live lead, as if it had joined that event by itself
WAITING = frozenset(
    {
        PostStatus.PROCESSING.value,
        PostStatus.PENDING_REVIEW.value,
        ArticleStatus.PROCESSING.value,
        ArticleStatus.PENDING_REVIEW.value,
    }
)


@dataclass(frozen=True, slots=True)
class Clustered:
    event_id: int
    member_id: int
    role: MemberRole
    linked_by: LinkedBy
    #: a semantic duplicate: the event's lead (the item that is, or will be, its post)
    duplicate_of: ItemRef | None = None
    similarity: dict[str, Any] | None = None
    created: bool = False

    @property
    def duplicate(self) -> bool:
        return self.role is MemberRole.DUPLICATE


@dataclass(frozen=True, slots=True)
class Split:
    """An admin's ``/event <id> split <item>`` (D-52): the item's new event, or why nothing
    changed (``refused``: missing, merged, not_member, lead, copy)."""

    new_event: int | None = None
    refused: str | None = None
    #: the item's status: a semantic duplicate stays one (an admin's /approve publishes it)
    status: str | None = None


@dataclass(frozen=True, slots=True)
class MergeSettled:
    """What an admin's ``/event <keep> merge <other>`` did to the two leads (D-55)."""

    #: the merged event's lead: the item that is (or will be) its post
    lead: ItemRef | None = None
    #: the lead is the other event's: ``out`` (it was out and the kept lead was not) or
    #: ``dead`` (the kept lead will never be the event's post: failed, ignored)
    lead_changed: str | None = None
    #: undecided items that are semantic duplicates of the lead now (only /approve publishes)
    duplicates: tuple[ItemRef, ...] = ()
    #: items already decided (approved, published, uncertain) besides the lead: never touched
    decided: tuple[ItemRef, ...] = ()


def lead_of(event: Event) -> ItemRef | None:
    if event.lead_post_id is not None:
        return ItemRef.post(event.lead_post_id)
    if event.lead_article_id is not None:
        return ItemRef.article(event.lead_article_id)
    return None


def reports_of(members: Sequence[EventMember]) -> list[Report]:
    return [
        Report(m.id, m.source_key, Reliability(m.reliability), m.simhash, m.forwarded_from)
        for m in members
    ]


def ref_of(member: EventMember) -> ItemRef:
    if member.telegram_post_id is not None:
        return ItemRef.post(member.telegram_post_id)
    assert member.article_id is not None
    return ItemRef.article(member.article_id)


def merge_names(current: Sequence[str], new: Sequence[str]) -> list[str]:
    out = list(current)
    for key in new:
        if key and key not in out:
            out.append(key)
    return out[:MAX_EVENT_NAMES]


class EventService:
    def __init__(self, db: Database, cfg: AppConfig, clock: Clock, ai: AIService | None) -> None:
        self._db = db
        self._cfg = cfg
        self._clock = clock
        self._ai = ai

    @property
    def enabled(self) -> bool:
        return self._cfg.pipeline.intelligence.enabled

    # ---------------------------------------------------------------- EventsPort
    async def join(self, kind: str, item_id: uuid.UUID) -> bool:
        ref = ItemRef(ItemKind(kind), item_id)
        try:
            clustered = await self.cluster(ref)
        except Exception:  # a clustering problem must never stop a post or an article
            log.exception("clustering_failed", extra={"item": ref.short})
            return False
        return clustered is not None and clustered.duplicate

    async def join_copy(
        self, repos: Any, kind: str, item_id: uuid.UUID, original_id: uuid.UUID, level: str
    ) -> None:
        linked = LinkedBy.EXACT if level == "exact" else LinkedBy.NEAR
        item_kind = ItemKind(kind)
        await self.attach_copy(
            repos, ItemRef(item_kind, item_id), ItemRef(item_kind, original_id), linked
        )

    # ---------------------------------------------------------------- clustering
    async def cluster(self, ref: ItemRef) -> Clustered | None:
        """Join the item to its event (idempotent: a retried job finds its membership)."""
        if not self.enabled:
            return None
        async with self._db.tx() as repos:
            existing = await repos.events.member_for(**ref.ids())
            if existing is not None:  # processed again (a source edit before publishing)
                return await self._again(repos, ref, existing)
            item = await describe(repos, self._cfg, ref)
            if item is None:
                return None
        vector = await self._vector(item)
        cfg = self._cfg.pipeline.intelligence
        now = self._clock.now()
        async with self._db.tx() as repos:
            await repos.events.lock_scene(item.scene)
            existing = await repos.events.member_for(**ref.ids())
            if existing is not None:
                return await self._again(repos, ref, existing)
            names = await self.names_in(repos, item)
            found = None
            if vector is not None:
                candidates = await repos.events.candidates(
                    item.scene, item.when - timedelta(hours=cfg.window_hours), cfg.max_candidates
                )
                found = best_match(
                    (
                        event,
                        match(
                            vector=vector,
                            names=names,
                            categories=item.categories,
                            when=item.when,
                            centroid=event.centroid or [],
                            event_names=event.names or [],
                            event_categories=event.categories or [],
                            event_time=event.last_seen_at,
                            cfg=cfg,
                        ),
                    )
                    for event in candidates
                )
            if found is None:
                return await self._open(repos, item, vector, names, now)
            event, how = found
            return await self._join(repos, event, item, vector, names, how.as_dict(), now)

    async def _open(
        self,
        repos: Repos,
        item: Described,
        vector: list[float] | None,
        names: list[str],
        now: datetime,
    ) -> Clustered:
        event = await repos.events.add(
            Event(
                scene=item.scene,
                state=EventState.OPEN.value,
                title=item.title,
                categories=list(item.categories),
                names=names[:MAX_EVENT_NAMES],
                lead_post_id=item.ref.id if item.ref.is_post else None,
                lead_article_id=None if item.ref.is_post else item.ref.id,
                centroid=vector,
                embedded_members=1 if vector is not None else 0,
                member_count=0,
                origin_count=0,
                first_seen_at=item.when,
                last_seen_at=item.when,
                created_at=now,
                updated_at=now,
            )
        )
        member_id = await self._add_member(
            repos, event, item, MemberRole.LEAD, LinkedBy.NEW, None, now
        )
        await repos.logs.add(
            "event_opened", now, event_id=event.id, **self._log_ids(item.ref), scene=item.scene
        )
        return Clustered(event.id, member_id, MemberRole.LEAD, LinkedBy.NEW, created=True)

    async def _join(
        self,
        repos: Repos,
        event: Event,
        item: Described,
        vector: list[float] | None,
        names: list[str],
        similarity: dict[str, Any] | None,
        now: datetime,
        *,
        linked_by: LinkedBy = LinkedBy.SEMANTIC,
    ) -> Clustered:
        lead = lead_of(event)
        lead_alive = lead is not None and await self._alive(repos, lead)
        role = MemberRole.DUPLICATE if lead_alive else MemberRole.LEAD
        if role is MemberRole.LEAD:  # the former lead failed: this item takes its place
            event.lead_post_id = item.ref.id if item.ref.is_post else None
            event.lead_article_id = None if item.ref.is_post else item.ref.id
            event.title = item.title
        if vector is not None:
            event.centroid = add_to_centroid(event.centroid, event.embedded_members, vector)
            event.embedded_members += 1
        event.names = merge_names(event.names or [], names)
        event.categories = merge_names(event.categories or [], list(item.categories))
        event.last_seen_at = max(event.last_seen_at, item.when)
        event.updated_at = now
        member_id = await self._add_member(repos, event, item, role, linked_by, similarity, now)
        duplicate_of = lead if role is MemberRole.DUPLICATE else None
        if duplicate_of is not None:
            await self._mark_duplicate(repos, item, event, duplicate_of, similarity, now)
        await repos.logs.add(
            "event_joined", now, event_id=event.id, **self._log_ids(item.ref),
            role=role.value, linked_by=linked_by.value, match=similarity,
        )  # fmt: skip
        return Clustered(event.id, member_id, role, linked_by, duplicate_of, similarity)

    async def attach_copy(
        self, repos: Repos, ref: ItemRef, original: ItemRef, linked_by: LinkedBy
    ) -> int | None:
        """An exact / near copy (Phase 1 dedup, already ``ignored_duplicate``) joins its
        original's event as a duplicate — inside the caller's transaction. None when the
        original has no event (it came before Phase 3)."""
        if not self.enabled:
            return None
        member = await repos.events.member_for(**original.ids())
        if member is None or await repos.events.member_for(**ref.ids()) is not None:
            return None
        event = await repos.events.get_for_update(member.event_id)
        item = await describe(repos, self._cfg, ref)
        if event is None or item is None:
            return None
        now = self._clock.now()
        event.last_seen_at = max(event.last_seen_at, item.when)
        event.updated_at = now
        member_id = await self._add_member(
            repos, event, item, MemberRole.DUPLICATE, linked_by, None, now, facts=False
        )
        return event.id if member_id else None

    async def _add_member(
        self,
        repos: Repos,
        event: Event,
        item: Described,
        role: MemberRole,
        linked_by: LinkedBy,
        similarity: dict[str, Any] | None,
        now: datetime,
        *,
        facts: bool = True,
    ) -> int:
        cfg = self._cfg.pipeline.intelligence
        wants_facts = (
            facts
            and cfg.facts
            and (role is MemberRole.LEAD or cfg.facts_for_duplicates)
            and self._ai is not None
            and self._ai.available
        )
        member_id = await repos.events.add_member(
            {
                **item.ref.columns(),
                "event_id": event.id,
                "role": role.value,
                "linked_by": linked_by.value,
                "similarity": similarity,
                "source_key": item.source_key,
                "source_name": item.source_name,
                "reliability": item.reliability.value,
                "simhash": item.simhash,
                "forwarded_from": item.forwarded_from,
                "facts_status": "pending" if wants_facts else "skipped",
                "joined_at": now,
            }
        )
        if member_id is None:  # cannot happen under the scene lock; kept as a safe answer
            existing = await repos.events.member_for(**item.ref.ids())
            return existing.id if existing is not None else 0
        event.member_count += 1
        event.origin_count = len(
            origins(reports_of(await repos.events.members(event.id)), cfg.syndication_max_distance)
        )
        if (
            not wants_facts
            and facts
            and cfg.facts
            and (role is MemberRole.LEAD or cfg.facts_for_duplicates)
        ):  # D-63: no AI to read it — the registry's safe spellings still feed the trends
            await registry_mentions(repos, self._cfg, event, item.text[: cfg.facts_text_chars], now)
        if wants_facts:
            kind = JobKind.INTEL if item.ref.is_post else JobKind.ARTICLE_INTEL
            post_id, article_id = item.ref.ai_ids()
            await repos.jobs.enqueue(
                key=f"intel:{member_id}",
                kind=kind.value,
                post_id=post_id,
                article_id=article_id,
                now=now,
                max_attempts=cfg.facts_max_attempts,
                details={"member": member_id, "event": event.id},
            )
        return member_id

    async def _mark_duplicate(
        self,
        repos: Repos,
        item: Described,
        event: Event,
        lead: ItemRef,
        similarity: dict[str, Any] | None,
        now: datetime,
    ) -> None:
        """The item is the same news as the lead: not published (an admin may /approve it)."""
        info = {
            "level": "semantic",
            "event": event.id,
            "of_kind": lead.kind.value,
            "of": lead.id.hex,
            "match": similarity,
        }
        if item.ref.is_post:
            post = await repos.posts.get_for_update(item.ref.id)
            if post is None or post.processing_status != PostStatus.PROCESSING.value:
                return
            post.processing_status = PostStatus.IGNORED_DUPLICATE.value
            post.duplicate_of = lead.id if lead.is_post else None
            post.duplicate_info = info
            post.status_reason = "semantic duplicate"
            post.processed_at = now
            post.updated_at = now
            await repos.logs.add("duplicate", now, post_id=post.id, match=info)
            return
        article = await repos.articles.get_for_update(item.ref.id)
        if article is None or article.status != ArticleStatus.PROCESSING.value:
            return
        article.status = ArticleStatus.IGNORED_DUPLICATE.value
        article.duplicate_of = None if lead.is_post else lead.id
        article.duplicate_info = info
        article.status_reason = "semantic duplicate"
        article.processed_at = now
        article.updated_at = now
        await repos.logs.add("duplicate", now, article_id=article.id, match=info)

    # ---------------------------------------------------------------- admin: merge (D-55)
    async def settle_merge(
        self,
        repos: Repos,
        keep: Event,
        other: Event,
        moved: Sequence[EventMember],
        admin_id: int,
        now: datetime,
    ) -> MergeSettled:
        """Inside the admin's merge transaction, after ``moved`` (the other event's members)
        joined ``keep``: the merged event keeps ONE lead, and what still waits becomes its
        semantic duplicate, as if it had joined the event by itself — a post waiting for an
        admin would otherwise be approved and the same news posted twice (golden rule 6).

        The lead is the item already out when only one side is out (what was published is the
        event's post); else the kept event's live lead; else the other's. Waiting = in the
        pipeline or waiting for an admin; an item already approved, published or uncertain is
        never touched (a human or the semi-automatic rule decided it, it may be on its way
        out): it is only named to the admin. Nothing is sent or deleted here."""
        first, second = lead_of(keep), lead_of(other)
        first_status = await self._status_of(repos, first)
        second_status = await self._status_of(repos, second)
        first_alive = first is not None and first_status is not None and alive(first, first_status)
        second_alive = (
            second is not None and second_status is not None and alive(second, second_status)
        )
        lead, why = first, None
        if second is not None and second_status in OUT and first_status not in OUT:
            lead, why = second, "out"
        elif not first_alive and second_alive:
            lead, why = second, "dead"
        changed = why is not None
        if changed and lead is not None:
            keep.lead_post_id = lead.id if lead.is_post else None
            keep.lead_article_id = None if lead.is_post else lead.id
            keep.title = other.title
            for member in moved:
                if ref_of(member) == lead:
                    member.role = MemberRole.LEAD.value
            if first is not None:
                former = await repos.events.member_for(**first.ids())
                if former is not None:
                    former.role = MemberRole.DUPLICATE.value
            await repos.logs.add(
                "event_lead_changed", now, event_id=keep.id, **lead.ids(), by=admin_id
            )
        candidates = [ref_of(member) for member in moved]
        if changed and first is not None:
            candidates.append(first)
        lead_alive = second_alive if why is not None else first_alive
        duplicates: list[ItemRef] = []
        decided: list[ItemRef] = []
        for ref in candidates:
            if lead is None or ref == lead:
                continue
            status = await self._status_of(repos, ref)
            if status in OUT:
                decided.append(ref)
            elif (
                status in WAITING
                and lead_alive
                and await self._merged_duplicate(repos, ref, keep, other.id, lead, admin_id, now)
            ):
                duplicates.append(ref)
        return MergeSettled(lead, why, tuple(duplicates), tuple(decided))

    @staticmethod
    async def _status_of(repos: Repos, ref: ItemRef | None) -> str | None:
        if ref is None:
            return None
        if ref.is_post:
            post = await repos.posts.get(ref.id)
            return post.processing_status if post is not None else None
        article = await repos.articles.get(ref.id)
        return article.status if article is not None else None

    @staticmethod
    async def _merged_duplicate(
        repos: Repos,
        ref: ItemRef,
        event: Event,
        merged: int,
        lead: ItemRef,
        admin_id: int,
        now: datetime,
    ) -> bool:
        """An undecided item the admin's merge made the same news as the lead (D-55): what a
        semantic duplicate is when it joins an event by itself, with who merged."""
        info = {
            "level": "semantic",
            "event": event.id,
            "of_kind": lead.kind.value,
            "of": lead.id.hex,
            "match": None,
            "merged": merged,
            "by": admin_id,
        }
        if ref.is_post:
            post = await repos.posts.get_for_update(ref.id)
            if post is None or post.processing_status not in WAITING:
                return False
            post.processing_status = PostStatus.IGNORED_DUPLICATE.value
            post.duplicate_of = lead.id if lead.is_post else None
            post.duplicate_info = info
            post.status_reason = "semantic duplicate"
            post.auto_approve_at = None  # a semi-automatic post is not published at its moment
            post.processed_at = post.processed_at or now
            post.updated_at = now
            await repos.logs.add("duplicate", now, post_id=post.id, match=info)
            return True
        article = await repos.articles.get_for_update(ref.id)
        if article is None or article.status not in WAITING:
            return False
        article.status = ArticleStatus.IGNORED_DUPLICATE.value
        article.duplicate_of = None if lead.is_post else lead.id
        article.duplicate_info = info
        article.status_reason = "semantic duplicate"
        article.auto_approve_at = None
        article.processed_at = article.processed_at or now
        article.updated_at = now
        await repos.logs.add("duplicate", now, article_id=article.id, match=info)
        return True

    # ---------------------------------------------------------------- admin: split (D-52)
    async def split(self, event_id: int, ref: ItemRef, admin_id: int) -> Split:
        """An item that joined this event by mistake gets an event of its own, as its lead,
        with its evidence; the event is counted again without it. Bookkeeping only: the item's
        status stays (a semantic duplicate is still not published — /approve publishes it),
        nothing published is touched, and the caller computes both events' status again. The
        lead never leaves its event, and an exact or near copy is the same text: never split."""
        now = self._clock.now()
        async with self._db.tx() as repos:
            found = await repos.events.get(event_id)
            if found is None:
                return Split(refused="missing")
            await repos.events.lock_scene(found.scene)  # no clustering in this scene meanwhile
            event = await repos.events.get_for_update(event_id)
            if event is None:
                return Split(refused="missing")
            if event.state == EventState.MERGED.value:
                return Split(refused="merged")
            member = await repos.events.member_for(**ref.ids())
            if member is None or member.event_id != event.id:
                return Split(refused="not_member")
            if lead_of(event) == ref:
                return Split(refused="lead")
            if member.linked_by in (LinkedBy.EXACT.value, LinkedBy.NEAR.value):
                return Split(refused="copy")
            item = await describe(repos, self._cfg, ref)
            row = await (repos.posts.get(ref.id) if ref.is_post else repos.articles.get(ref.id))
            if item is None or row is None:
                return Split(refused="missing")
            model = self._cfg.pipeline.ai.embedding_model
            stored = await repos.embeddings.get(model, **ref.ids())
            vector = normalize(stored.vector) if stored is not None else None
            names = await self.names_in(repos, item)
            new = await repos.events.add(
                Event(
                    scene=event.scene,
                    state=EventState.OPEN.value,
                    title=item.title,
                    categories=list(item.categories),
                    names=names[:MAX_EVENT_NAMES],
                    lead_post_id=ref.id if ref.is_post else None,
                    lead_article_id=None if ref.is_post else ref.id,
                    centroid=vector,
                    embedded_members=1 if vector is not None else 0,
                    member_count=1,
                    origin_count=1,
                    published_at=row.published_at,
                    first_seen_at=item.when,
                    last_seen_at=item.when,
                    created_at=now,
                    updated_at=now,
                )
            )
            score = member.similarity  # kept in the log: a wrong match calibrates thresholds
            member.event_id = new.id
            member.role = MemberRole.LEAD.value
            member.linked_by = LinkedBy.ADMIN.value
            member.similarity = None
            moved = await repos.events.move_member_evidence(member.id, new.id, now)
            # the artists its own text names (registry spellings) are linked to its event too;
            # the old event keeps its links (they are not told apart by source)
            for entity in await repos.events.entities(event.id):
                if entity.kind != EntityKind.ARTIST.value:
                    continue
                artist = await repos.artists.get(entity.entity_id)
                if artist is not None and artist.name_key in names:
                    await repos.events.add_entity(
                        new.id, entity.kind, entity.entity_id, EntityRole.MENTIONED.value, now
                    )
            await self._recount(repos, event, now)
            await repos.logs.add(
                "event_split", now, event_id=event.id, new_event=new.id, **self._log_ids(ref),
                claims=moved, match=score, by=admin_id,
            )  # fmt: skip
            return Split(new_event=new.id, status=item.status)

    async def _recount(self, repos: Repos, event: Event, now: datetime) -> None:
        """An event's members, origins, centroid and time span from the members it has now
        (after a split). Its names and categories stay: they also hold what the AI found."""
        cfg = self._cfg.pipeline.intelligence
        model = self._cfg.pipeline.ai.embedding_model
        members = [m for m in await repos.events.members(event.id) if m.event_id == event.id]
        centroid: list[float] | None = None
        embedded = 0
        times: list[datetime] = []
        for member in members:
            ref = ref_of(member)
            item = await describe(repos, self._cfg, ref)
            if item is not None:
                times.append(item.when)
            if member.linked_by in (LinkedBy.EXACT.value, LinkedBy.NEAR.value):
                continue  # a copy never added its vector (attach_copy)
            stored = await repos.embeddings.get(model, **ref.ids())
            if stored is not None:
                centroid = add_to_centroid(centroid, embedded, stored.vector)
                embedded += 1
        event.member_count = len(members)
        event.origin_count = len(origins(reports_of(members), cfg.syndication_max_distance))
        event.centroid = centroid
        event.embedded_members = embedded
        if times:
            event.first_seen_at = min(times)
            event.last_seen_at = max(times)
        event.updated_at = now

    # ---------------------------------------------------------------- helpers
    async def _alive(self, repos: Repos, ref: ItemRef) -> bool:
        if ref.is_post:
            post = await repos.posts.get(ref.id)
            return post is not None and alive(ref, post.processing_status)
        article = await repos.articles.get(ref.id)
        return article is not None and alive(ref, article.status)

    async def _again(self, repos: Repos, ref: ItemRef, member: EventMember) -> Clustered:
        """An item that is already a member: a duplicate stays one (marked again — the
        pipeline set it back to ``processing``) unless its lead failed meanwhile, then it
        takes the lead's place."""
        if member.role != MemberRole.DUPLICATE.value:
            return await self._clustered(repos, member)
        event = await repos.events.get_for_update(member.event_id)
        item = await describe(repos, self._cfg, ref)
        if event is None or item is None:
            return await self._clustered(repos, member)
        now = self._clock.now()
        lead = lead_of(event)
        if lead is None or lead == ref or not await self._alive(repos, lead):
            member.role = MemberRole.LEAD.value
            event.lead_post_id = ref.id if ref.is_post else None
            event.lead_article_id = None if ref.is_post else ref.id
            event.title = item.title
            event.updated_at = now
            await repos.logs.add("event_lead_changed", now, event_id=event.id, **ref.ids())
            return Clustered(event.id, member.id, MemberRole.LEAD, LinkedBy(member.linked_by))
        await self._mark_duplicate(repos, item, event, lead, member.similarity, now)
        return Clustered(
            event.id,
            member.id,
            MemberRole.DUPLICATE,
            LinkedBy(member.linked_by),
            lead,
            member.similarity,
        )

    async def _clustered(self, repos: Repos, member: EventMember) -> Clustered:
        event = await repos.events.get(member.event_id)
        lead = lead_of(event) if event is not None else None
        role = MemberRole(member.role)
        return Clustered(
            member.event_id,
            member.id,
            role,
            LinkedBy(member.linked_by),
            lead if role is MemberRole.DUPLICATE else None,
            member.similarity,
        )

    async def names_in(self, repos: Repos, item: Described) -> list[str]:
        """Name keys of the item before the AI read it: registry spellings found in its text
        and capitalised Latin / Cyrillic phrases."""
        text = item.embed_text(self._cfg.pipeline.intelligence.embed_text_chars)
        found = await repos.artists.by_keys(item.scene, ngram_keys(text))
        keys = [artist.name_key for artist in found.values()]
        keys += [name_key(name) for name in latin_names(text)]
        return merge_names([], keys)

    @staticmethod
    def _log_ids(ref: ItemRef) -> dict[str, Any]:
        return {"post_id": ref.id} if ref.is_post else {"article_id": ref.id}

    async def _vector(self, item: Described) -> list[float] | None:
        """The item's embedding: stored once per item and model (an unchanged text is never
        embedded twice); None without AI, over the embedding budget, or on a failure."""
        cfg = self._cfg.pipeline.intelligence
        if not cfg.embed or self._ai is None or not self._ai.available:
            return None
        text = item.embed_text(cfg.embed_text_chars)
        if not text.strip():
            return None
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        model = self._cfg.pipeline.ai.embedding_model
        async with self._db.tx() as repos:
            stored = await repos.embeddings.get(model, **item.ref.ids())
        if stored is not None and stored.text_hash == digest:
            return normalize(stored.vector)
        why = await self._ai.usable(EMBED)
        if why is not None:
            log.info("no_embedding", extra={"why": why, "item": item.ref.short})
            return None
        provider = self._ai.provider
        post_id, article_id = item.ref.ai_ids()
        try:
            out = await self._ai.run(
                EMBED,
                post_id,
                lambda: provider.embed(
                    text, task=cfg.embedding_task, dimensions=cfg.embedding_dimensions
                ),
                article_id=article_id,
            )
        except (AIUnavailable, AIFailed) as exc:
            log.info("no_embedding", extra={"why": type(exc).__name__, "item": item.ref.short})
            return None
        vector = normalize(out.vector)
        async with self._db.tx() as repos:
            await repos.embeddings.put(
                {
                    **item.ref.columns(),
                    "model": model,
                    "dimensions": len(vector),
                    "text_hash": digest,
                    "vector": vector,
                    "created_at": self._clock.now(),
                }
            )
        return vector
