"""Phase 3 SQL (docs/DECISIONS.md D-29 … D-35): the entity registry, events, claims, evidence
and embeddings. Same rules as ``repositories.py`` (ORM / parameterized statements only, ON
CONFLICT for inserts that may race, ``RETURNING``, never ``rowcount``); a separate module only
because that one is long. ``Repos`` (repositories.py) exposes them."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from wanger_rapnews.enums import EntityKind, EventState
from wanger_rapnews.storage.insert import dialect_insert
from wanger_rapnews.storage.models import (
    Album,
    Artist,
    ArtistAlias,
    Claim,
    Embedding,
    Event,
    EventEntity,
    EventMember,
    Evidence,
    Label,
    Track,
)


def _lock_key(name: str) -> int:
    """A stable signed 64-bit key for ``pg_advisory_xact_lock``."""
    return int.from_bytes(hashlib.sha256(name.encode("utf-8")).digest()[:8], "big", signed=True)


class ArtistRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(self, artist_id: int) -> Artist | None:
        return await self.s.get(Artist, artist_id)

    async def by_keys(self, scene: str, keys: Sequence[str]) -> dict[str, Artist]:
        """alias key → its (active) artist, for the keys that name one."""
        if not keys:
            return {}
        rows = (
            await self.s.execute(
                sa.select(ArtistAlias.alias_key, Artist)
                .join(Artist, Artist.id == ArtistAlias.artist_id)
                .where(
                    ArtistAlias.scene == scene,
                    ArtistAlias.alias_key.in_(list(keys)),
                    Artist.active.is_(True),
                )
            )
        ).all()
        return {str(key): artist for key, artist in rows}

    async def alias_owner(self, scene: str, key: str) -> int | None:
        found = await self.s.scalar(
            sa.select(ArtistAlias.artist_id).where(
                ArtistAlias.scene == scene, ArtistAlias.alias_key == key
            )
        )
        return int(found) if found is not None else None

    async def add(self, artist: Artist) -> Artist:
        self.s.add(artist)
        await self.s.flush()
        return artist

    async def by_name_key(self, scene: str, key: str) -> Artist | None:
        stmt = sa.select(Artist).where(Artist.scene == scene, Artist.name_key == key)
        return (await self.s.scalars(stmt)).first()

    async def add_candidate(
        self, scene: str, name: str, key: str, category: str, now: datetime
    ) -> Artist | None:
        """A name the AI found (not verified, golden rule 9): a new candidate with its stage name
        as its first spelling, or the artist that already has the key (two jobs, one name)."""
        stmt = (
            dialect_insert(self.s, Artist)
            .values(
                scene=scene, stage_name=name[:100], name_key=key, aliases=[], category=category,
                active=True, official_links=[], social_links=[], news_priority_score=50,
                verified=False, mentions=0, first_seen_at=now, last_seen_at=now,
                created_at=now, updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=["scene", "name_key"])
            .returning(Artist.id)
        )  # fmt: skip
        owner = await self.alias_owner(scene, key)
        if owner is not None:  # a known spelling: that artist, unless an admin removed it
            known = await self.get(owner)
            return known if known is not None and known.active else None
        new_id = (await self.s.execute(stmt)).scalar()
        artist = await self.by_name_key(scene, key)
        if artist is not None and not artist.active:
            return None
        if artist is not None and new_id is not None:
            await self.add_alias(artist, name, key, now)
        return artist

    async def move_links(self, from_id: int, to_id: int, now: datetime) -> None:
        """A merge of two artists: the events and works of one become the other's."""
        rows = (
            await self.s.scalars(
                sa.select(EventEntity).where(
                    EventEntity.kind == EntityKind.ARTIST.value, EventEntity.entity_id == from_id
                )
            )
        ).all()
        for row in rows:
            await self.s.execute(
                dialect_insert(self.s, EventEntity)
                .values(
                    event_id=row.event_id, kind=row.kind, entity_id=to_id, role=row.role,
                    created_at=now,
                )
                .on_conflict_do_nothing(index_elements=["event_id", "kind", "entity_id", "role"])
            )  # fmt: skip
        await self.s.execute(
            sa.delete(EventEntity).where(
                EventEntity.kind == EntityKind.ARTIST.value, EventEntity.entity_id == from_id
            )
        )
        for table in (Track, Album):
            await self.s.execute(
                sa.update(table).where(table.artist_id == from_id).values(artist_id=to_id)
            )

    async def add_alias(self, artist: Artist, alias: str, key: str, now: datetime) -> bool:
        """False when the spelling already names an artist of the scene (one name, one artist)."""
        stmt = (
            dialect_insert(self.s, ArtistAlias)
            .values(
                artist_id=artist.id, scene=artist.scene, alias=alias[:100], alias_key=key,
                created_at=now,
            )
            .on_conflict_do_nothing(index_elements=["scene", "alias_key"])
            .returning(ArtistAlias.id)
        )  # fmt: skip
        return (await self.s.execute(stmt)).scalar() is not None

    async def remove_alias(self, artist_id: int, key: str) -> bool:
        rows = (
            await self.s.execute(
                sa.delete(ArtistAlias)
                .where(ArtistAlias.artist_id == artist_id, ArtistAlias.alias_key == key)
                .returning(ArtistAlias.id)
            )
        ).all()
        return bool(rows)

    async def aliases(self, artist_id: int) -> list[ArtistAlias]:
        stmt = sa.select(ArtistAlias).where(ArtistAlias.artist_id == artist_id)
        return list((await self.s.scalars(stmt.order_by(ArtistAlias.id))).all())

    async def move_aliases(self, from_id: int, to_id: int) -> int:
        rows = (
            await self.s.execute(
                sa.update(ArtistAlias)
                .where(ArtistAlias.artist_id == from_id)
                .values(artist_id=to_id)
                .returning(ArtistAlias.id)
            )
        ).all()
        return len(rows)

    async def listing(
        self, scene: str | None, *, verified: bool | None, limit: int, active: bool = True
    ) -> list[Artist]:
        stmt = sa.select(Artist).where(Artist.active.is_(active))
        if scene is not None:
            stmt = stmt.where(Artist.scene == scene)
        if verified is not None:
            stmt = stmt.where(Artist.verified.is_(verified))
        stmt = stmt.order_by(Artist.mentions.desc(), Artist.stage_name, Artist.id).limit(limit)
        return list((await self.s.scalars(stmt)).all())

    async def search(self, key: str, limit: int) -> list[Artist]:
        """Artists one of whose spellings contains ``key`` (all scenes)."""
        like = f"%{key.replace('%', '').replace('_', '')}%"
        stmt = (
            sa.select(Artist)
            .join(ArtistAlias, ArtistAlias.artist_id == Artist.id)
            .where(ArtistAlias.alias_key.like(like))
            .distinct()
            .order_by(Artist.mentions.desc(), Artist.id)
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def mentioned(self, artist_ids: Sequence[int], now: datetime) -> None:
        if not artist_ids:
            return
        await self.s.execute(
            sa.update(Artist)
            .where(Artist.id.in_(list(artist_ids)))
            .values(mentions=Artist.mentions + 1, last_seen_at=now)
        )

    async def counts(self) -> dict[tuple[str, bool], int]:
        rows = (
            await self.s.execute(
                sa.select(Artist.scene, Artist.verified, sa.func.count())
                .where(Artist.active.is_(True))
                .group_by(Artist.scene, Artist.verified)
            )
        ).all()
        return {(str(scene), bool(verified)): int(n) for scene, verified, n in rows}

    async def events(self, artist_id: int, limit: int) -> list[tuple[Event, str]]:
        """The artist's events, newest first, with the artist's part in each (Phase 4)."""
        rows = (
            await self.s.execute(
                sa.select(Event, EventEntity.role)
                .join(EventEntity, EventEntity.event_id == Event.id)
                .where(
                    EventEntity.kind == EntityKind.ARTIST.value,
                    EventEntity.entity_id == artist_id,
                    Event.state == EventState.OPEN.value,
                )
                .order_by(Event.first_seen_at.desc(), Event.id.desc())
                .limit(limit)
            )
        ).all()
        return [(event, str(role)) for event, role in rows]


class LabelRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def by_keys(self, scene: str, keys: Sequence[str]) -> dict[str, Label]:
        if not keys:
            return {}
        stmt = sa.select(Label).where(Label.scene == scene, Label.name_key.in_(list(keys)))
        return {label.name_key: label for label in (await self.s.scalars(stmt)).all()}

    async def add(self, scene: str, name: str, key: str, now: datetime) -> int:
        """The label's id (a new candidate, or the one that has the key)."""
        stmt = (
            dialect_insert(self.s, Label)
            .values(
                scene=scene, name=name[:100], name_key=key, aliases=[], official_links=[],
                verified=False, mentions=0, first_seen_at=now, last_seen_at=now,
                created_at=now, updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=["scene", "name_key"], set_={"last_seen_at": now}
            )
            .returning(Label.id)
        )  # fmt: skip
        return int((await self.s.execute(stmt)).scalar_one())

    async def mentioned(self, label_ids: Sequence[int], now: datetime) -> None:
        if label_ids:
            await self.s.execute(
                sa.update(Label)
                .where(Label.id.in_(list(label_ids)))
                .values(mentions=Label.mentions + 1, last_seen_at=now)
            )

    async def listing(self, scene: str | None, limit: int) -> list[Label]:
        stmt = sa.select(Label)
        if scene is not None:
            stmt = stmt.where(Label.scene == scene)
        stmt = stmt.order_by(Label.mentions.desc(), Label.id).limit(limit)
        return list((await self.s.scalars(stmt)).all())


class WorkRepo:
    """``tracks`` and ``albums``: one row per (scene, work key)."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def upsert(self, table: type[Album] | type[Track], values: dict[str, Any]) -> int:
        """The work's id: a new row, or the existing one (``last_seen_at`` moves)."""
        stmt = (
            dialect_insert(self.s, table)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["scene", "work_key"],
                set_={"last_seen_at": values["last_seen_at"]},
            )
            .returning(table.id)
        )
        return int((await self.s.execute(stmt)).scalar_one())

    async def get(self, table: type[Album] | type[Track], work_id: int) -> Album | Track | None:
        return await self.s.get(table, work_id)

    async def of_artist(
        self, table: type[Album] | type[Track], artist_id: int, limit: int
    ) -> list[Any]:
        stmt = (
            sa.select(table)
            .where(table.artist_id == artist_id)
            .order_by(table.first_seen_at.desc(), table.id.desc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def of_event(self, table: type[Album] | type[Track], event_id: int) -> list[Any]:
        stmt = sa.select(table).where(table.event_id == event_id).order_by(table.id)
        return list((await self.s.scalars(stmt)).all())


class EventRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def lock_scene(self, scene: str) -> None:
        """One clustering at a time per scene (PostgreSQL: a transaction advisory lock), so two
        workers never both open an event for the same news. SQLite serializes writers anyway."""
        if self.s.get_bind().dialect.name == "postgresql":
            await self.s.execute(
                sa.text("SELECT pg_advisory_xact_lock(:key)"), {"key": _lock_key(f"events:{scene}")}
            )

    async def get(self, event_id: int) -> Event | None:
        return await self.s.get(Event, event_id)

    async def get_for_update(self, event_id: int) -> Event | None:
        stmt = sa.select(Event).where(Event.id == event_id).with_for_update()
        return (await self.s.scalars(stmt)).first()

    async def add(self, event: Event) -> Event:
        self.s.add(event)
        await self.s.flush()
        return event

    async def candidates(self, scene: str, since: datetime, limit: int) -> list[Event]:
        """Open events of the scene seen since ``since`` that have a centroid, newest first."""
        stmt = (
            sa.select(Event)
            .where(
                Event.scene == scene,
                Event.state == EventState.OPEN.value,
                Event.last_seen_at >= since,
                Event.centroid.is_not(None),
            )
            .order_by(Event.last_seen_at.desc(), Event.id.desc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def recent(self, scene: str | None, limit: int) -> list[Event]:
        stmt = sa.select(Event).where(Event.state == EventState.OPEN.value)
        if scene is not None:
            stmt = stmt.where(Event.scene == scene)
        stmt = stmt.order_by(Event.last_seen_at.desc(), Event.id.desc()).limit(limit)
        return list((await self.s.scalars(stmt)).all())

    async def count_since(self, since: datetime) -> dict[str, int]:
        rows = (
            await self.s.execute(
                sa.select(Event.scene, sa.func.count())
                .where(Event.first_seen_at >= since, Event.state == EventState.OPEN.value)
                .group_by(Event.scene)
            )
        ).all()
        return {str(scene): int(n) for scene, n in rows}

    # ---------------------------------------------------------------- members
    async def member_for(
        self, *, post_id: uuid.UUID | None = None, article_id: uuid.UUID | None = None
    ) -> EventMember | None:
        if post_id is not None:
            cond = EventMember.telegram_post_id == post_id
        elif article_id is not None:
            cond = EventMember.article_id == article_id
        else:
            return None
        return (await self.s.scalars(sa.select(EventMember).where(cond))).first()

    async def add_member(self, values: dict[str, Any]) -> int | None:
        """The new member's id; None when the item already belongs to an event."""
        column = "telegram_post_id" if values.get("telegram_post_id") else "article_id"
        stmt = (
            dialect_insert(self.s, EventMember)
            .values(**values)
            .on_conflict_do_nothing(index_elements=[column])
            .returning(EventMember.id)
        )
        found = (await self.s.execute(stmt)).scalar()
        return int(found) if found is not None else None

    async def member(self, member_id: int) -> EventMember | None:
        return await self.s.get(EventMember, member_id)

    async def members(self, event_id: int) -> list[EventMember]:
        stmt = sa.select(EventMember).where(EventMember.event_id == event_id)
        return list((await self.s.scalars(stmt.order_by(EventMember.id))).all())

    async def move_members(self, from_id: int, to_id: int) -> int:
        rows = (
            await self.s.execute(
                sa.update(EventMember)
                .where(EventMember.event_id == from_id)
                .values(event_id=to_id)
                .returning(EventMember.id)
            )
        ).all()
        return len(rows)

    # ---------------------------------------------------------------- entities
    async def add_entity(
        self, event_id: int, kind: str, entity_id: int, role: str, now: datetime
    ) -> None:
        await self.s.execute(
            dialect_insert(self.s, EventEntity)
            .values(event_id=event_id, kind=kind, entity_id=entity_id, role=role, created_at=now)
            .on_conflict_do_nothing(index_elements=["event_id", "kind", "entity_id", "role"])
        )

    async def entities(self, event_id: int) -> list[EventEntity]:
        stmt = sa.select(EventEntity).where(EventEntity.event_id == event_id)
        return list((await self.s.scalars(stmt.order_by(EventEntity.id))).all())

    async def move_entities(self, from_id: int, to_id: int, now: datetime) -> None:
        for entity in await self.entities(from_id):
            await self.add_entity(to_id, entity.kind, entity.entity_id, entity.role, now)
        await self.s.execute(sa.delete(EventEntity).where(EventEntity.event_id == from_id))

    # ---------------------------------------------------------------- claims, evidence
    async def claims(self, event_id: int) -> list[Claim]:
        stmt = sa.select(Claim).where(Claim.event_id == event_id).order_by(Claim.id)
        return list((await self.s.scalars(stmt)).all())

    async def claim_id(self, event_id: int, key: str, values: dict[str, Any]) -> int:
        """The claim's id (inserted when the event has no claim with this key yet)."""
        stmt = (
            dialect_insert(self.s, Claim)
            .values(event_id=event_id, claim_key=key, **values)
            .on_conflict_do_update(
                index_elements=["event_id", "claim_key"], set_={"updated_at": values["updated_at"]}
            )
            .returning(Claim.id)
        )
        return int((await self.s.execute(stmt)).scalar_one())

    async def put_evidence(self, values: dict[str, Any]) -> None:
        """One piece of evidence per claim and member: a re-run replaces it."""
        changed = {k: v for k, v in values.items() if k not in ("claim_id", "member_id")}
        await self.s.execute(
            dialect_insert(self.s, Evidence)
            .values(**values)
            .on_conflict_do_update(index_elements=["claim_id", "member_id"], set_=changed)
        )

    async def evidence(self, event_id: int) -> list[tuple[Evidence, Claim]]:
        rows = (
            await self.s.execute(
                sa.select(Evidence, Claim)
                .join(Claim, Claim.id == Evidence.claim_id)
                .where(Claim.event_id == event_id)
                .order_by(Claim.id, Evidence.id)
            )
        ).all()
        return [(evidence, claim) for evidence, claim in rows]

    async def move_claims(self, from_id: int, to_id: int, now: datetime) -> None:
        """A merge: evidence of the merged event's claims moves to the same keys of the kept one."""
        for claim in await self.claims(from_id):
            target = await self.claim_id(
                to_id,
                claim.claim_key,
                {
                    "kind": claim.kind, "slot": claim.slot, "main": False,
                    "status": claim.status, "confidence": claim.confidence, "origins": 0,
                    "versions": [], "created_at": now, "updated_at": now,
                },
            )  # fmt: skip
            rows = (
                await self.s.scalars(sa.select(Evidence).where(Evidence.claim_id == claim.id))
            ).all()
            for row in rows:
                await self.put_evidence(
                    {
                        "claim_id": target, "member_id": row.member_id, "stance": row.stance,
                        "value": row.value, "value_key": row.value_key, "quote": row.quote,
                        "hedged": row.hedged, "attributed_to": row.attributed_to,
                        "created_at": row.created_at,
                    }
                )  # fmt: skip
        await self.s.execute(sa.delete(Claim).where(Claim.event_id == from_id))


class EmbeddingRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(
        self,
        model: str,
        *,
        post_id: uuid.UUID | None = None,
        article_id: uuid.UUID | None = None,
    ) -> Embedding | None:
        cond = (
            Embedding.telegram_post_id == post_id
            if post_id is not None
            else Embedding.article_id == article_id
        )
        stmt = sa.select(Embedding).where(cond, Embedding.model == model)
        return (await self.s.scalars(stmt)).first()

    async def put(self, values: dict[str, Any]) -> None:
        column = "telegram_post_id" if values.get("telegram_post_id") else "article_id"
        changed = {k: values[k] for k in ("dimensions", "text_hash", "vector", "created_at")}
        await self.s.execute(
            dialect_insert(self.s, Embedding)
            .values(**values)
            .on_conflict_do_update(index_elements=[column, "model"], set_=changed)
        )
