"""Phase 3 schema (docs/DECISIONS.md D-29 … D-35): the entity registry (artists and their
aliases, labels, albums, tracks), events (= story clusters) with their members and entities,
claims and their evidence, and embeddings.

Additive only: new tables, no change to a Phase 1 or Phase 2 column, so a Phase 2 database
upgrades in place. PostgreSQL needs the pgvector extension now (embeddings and the events'
centroids are ``vector`` columns): it is created here when the server offers it (Neon,
Supabase and the pgvector/pgvector image do), and the upgrade stops with a clear error when it
does not. SQLite (tests) stores vectors as JSON. Downgrade keeps the extension (another object
may use it). Types are spelled out (no imports from the application), so this migration never
changes when the code does.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


class _Vector(sa.types.UserDefinedType):  # type: ignore[type-arg]
    """Frozen copy of pgvector's dimension-free ``vector`` column type."""

    cache_ok = True

    def get_col_spec(self, **kw: object) -> str:
        return "vector"


#: frozen copies of the application's column types (wanger_rapnews/core/db_base.py)
TS = sa.DateTime(timezone=True)
JSON = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
BIGID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
VECTOR = sa.JSON().with_variant(_Vector(), "postgresql")


def _require_pgvector() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    offered = bind.execute(
        sa.text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")
    ).scalar()
    if not offered:
        raise RuntimeError(
            "Phase 3 needs the pgvector extension and this PostgreSQL server does not offer "
            "it: use Neon, Supabase or the pgvector/pgvector image (ARCHITECTURE.md §8)"
        )
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")


def upgrade() -> None:
    _require_pgvector()
    op.create_table(
        "artists",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("scene", sa.String(length=8), nullable=False),
        sa.Column("stage_name", sa.String(length=100), nullable=False),
        sa.Column("name_key", sa.String(length=100), nullable=False),
        sa.Column("original_name", sa.String(length=200), nullable=True),
        sa.Column("aliases", JSON, nullable=False),
        sa.Column("category", sa.String(length=16), nullable=False),
        sa.Column("country", sa.String(length=64), nullable=True),
        sa.Column("city", sa.String(length=64), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("official_links", JSON, nullable=False),
        sa.Column("social_links", JSON, nullable=False),
        sa.Column("news_priority_score", sa.Integer(), server_default="50", nullable=False),
        sa.Column("verified", sa.Boolean(), nullable=False),
        sa.Column("mentions", sa.Integer(), server_default="0", nullable=False),
        sa.Column("first_seen_at", TS, nullable=True),
        sa.Column("last_seen_at", TS, nullable=True),
        sa.Column("added_by", sa.BigInteger(), nullable=True),
        sa.Column("updated_by", sa.BigInteger(), nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.CheckConstraint(
            "category IN ('rapper', 'producer', 'beatmaker', 'dj', 'group', 'singer', 'other')",
            name=op.f("ck_artists_category"),
        ),
        sa.CheckConstraint(
            "news_priority_score BETWEEN 0 AND 100", name=op.f("ck_artists_news_priority")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_artists")),
        sa.UniqueConstraint("scene", "name_key", name=op.f("uq_artists_scene_name_key")),
    )
    op.create_table(
        "labels",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("scene", sa.String(length=8), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("name_key", sa.String(length=100), nullable=False),
        sa.Column("aliases", JSON, nullable=False),
        sa.Column("official_links", JSON, nullable=False),
        sa.Column("verified", sa.Boolean(), nullable=False),
        sa.Column("mentions", sa.Integer(), server_default="0", nullable=False),
        sa.Column("first_seen_at", TS, nullable=True),
        sa.Column("last_seen_at", TS, nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_labels")),
        sa.UniqueConstraint("scene", "name_key", name=op.f("uq_labels_scene_name_key")),
    )
    op.create_table(
        "artist_aliases",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("artist_id", BIGID, nullable=False),
        sa.Column("scene", sa.String(length=8), nullable=False),
        sa.Column("alias", sa.String(length=100), nullable=False),
        sa.Column("alias_key", sa.String(length=100), nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.ForeignKeyConstraint(
            ["artist_id"],
            ["artists.id"],
            name=op.f("fk_artist_aliases_artist_id_artists"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_artist_aliases")),
        sa.UniqueConstraint("scene", "alias_key", name=op.f("uq_artist_aliases_scene_alias_key")),
    )
    with op.batch_alter_table("artist_aliases", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_artist_aliases_artist_id"), ["artist_id"], unique=False
        )

    op.create_table(
        "embeddings",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("telegram_post_id", sa.Uuid(), nullable=True),
        sa.Column("article_id", sa.Uuid(), nullable=True),
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("dimensions", sa.Integer(), nullable=False),
        sa.Column("text_hash", sa.String(length=64), nullable=False),
        sa.Column("vector", VECTOR, nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.CheckConstraint(
            "(telegram_post_id IS NULL) <> (article_id IS NULL)",
            name=op.f("ck_embeddings_one_item"),
        ),
        sa.ForeignKeyConstraint(
            ["article_id"], ["articles.id"], name=op.f("fk_embeddings_article_id_articles")
        ),
        sa.ForeignKeyConstraint(
            ["telegram_post_id"],
            ["telegram_posts.id"],
            name=op.f("fk_embeddings_telegram_post_id_telegram_posts"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_embeddings")),
        sa.UniqueConstraint("article_id", "model", name=op.f("uq_embeddings_article_id_model")),
        sa.UniqueConstraint(
            "telegram_post_id", "model", name=op.f("uq_embeddings_telegram_post_id_model")
        ),
    )
    op.create_table(
        "events",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("scene", sa.String(length=8), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("categories", JSON, nullable=False),
        sa.Column("names", JSON, nullable=False),
        sa.Column("lead_post_id", sa.Uuid(), nullable=True),
        sa.Column("lead_article_id", sa.Uuid(), nullable=True),
        sa.Column("centroid", VECTOR, nullable=True),
        sa.Column("embedded_members", sa.Integer(), server_default="0", nullable=False),
        sa.Column("member_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("origin_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("verification", sa.String(length=16), nullable=True),
        sa.Column("verification_details", JSON, nullable=True),
        sa.Column("conflict_notified", JSON, nullable=True),
        sa.Column("published_at", TS, nullable=True),
        sa.Column("merged_into", BIGID, nullable=True),
        sa.Column("importance", sa.Integer(), nullable=True),
        sa.Column("breaking_at", TS, nullable=True),
        sa.Column("first_seen_at", TS, nullable=False),
        sa.Column("last_seen_at", TS, nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.CheckConstraint("state IN ('open', 'merged')", name=op.f("ck_events_state")),
        sa.CheckConstraint(
            "verification IN ('official', 'confirmed', 'reported', 'rumor', 'unverified', 'conflicting')",
            name=op.f("ck_events_verification"),
        ),
        sa.ForeignKeyConstraint(
            ["lead_article_id"], ["articles.id"], name=op.f("fk_events_lead_article_id_articles")
        ),
        sa.ForeignKeyConstraint(
            ["lead_post_id"],
            ["telegram_posts.id"],
            name=op.f("fk_events_lead_post_id_telegram_posts"),
        ),
        sa.ForeignKeyConstraint(
            ["merged_into"], ["events.id"], name=op.f("fk_events_merged_into_events")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_events")),
    )
    with op.batch_alter_table("events", schema=None) as batch_op:
        batch_op.create_index(
            "ix_events_scene_last_seen_at", ["scene", "last_seen_at"], unique=False
        )

    op.create_table(
        "albums",
        sa.Column("artist_id", BIGID, nullable=True),
        sa.Column("label_id", BIGID, nullable=True),
        sa.Column("event_id", BIGID, nullable=True),
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("scene", sa.String(length=8), nullable=False),
        sa.Column("title", sa.String(length=300), nullable=False),
        sa.Column("title_key", sa.String(length=300), nullable=False),
        sa.Column("work_key", sa.String(length=420), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("featured", JSON, nullable=False),
        sa.Column("producers", JSON, nullable=False),
        sa.Column("release_date", sa.Date(), nullable=True),
        sa.Column("platforms", JSON, nullable=False),
        sa.Column("official_url", sa.String(length=2048), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("facts", JSON, nullable=False),
        sa.Column("first_seen_at", TS, nullable=False),
        sa.Column("last_seen_at", TS, nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.CheckConstraint("kind IN ('album', 'ep', 'mixtape')", name=op.f("ck_albums_kind")),
        sa.CheckConstraint(
            "status IN ('announced', 'released', 'unconfirmed')", name=op.f("ck_albums_status")
        ),
        sa.ForeignKeyConstraint(
            ["artist_id"], ["artists.id"], name=op.f("fk_albums_artist_id_artists")
        ),
        sa.ForeignKeyConstraint(
            ["event_id"], ["events.id"], name=op.f("fk_albums_event_id_events")
        ),
        sa.ForeignKeyConstraint(
            ["label_id"], ["labels.id"], name=op.f("fk_albums_label_id_labels")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_albums")),
        sa.UniqueConstraint("scene", "work_key", name=op.f("uq_albums_scene_work_key")),
    )
    with op.batch_alter_table("albums", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_albums_artist_id"), ["artist_id"], unique=False)

    op.create_table(
        "claims",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("event_id", BIGID, nullable=False),
        sa.Column("claim_key", sa.String(length=48), nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("slot", sa.String(length=16), nullable=False),
        sa.Column("main", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("confidence", sa.Integer(), nullable=False),
        sa.Column("origins", sa.Integer(), server_default="0", nullable=False),
        sa.Column("versions", JSON, nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.CheckConstraint(
            "kind IN ('release', 'announcement', 'collaboration', 'concert', 'diss', 'beef', 'label', 'legal', 'arrest', 'release_from_custody', 'death', 'injury', 'award', 'chart', 'streaming', 'interview', 'social_media', 'other')",
            name=op.f("ck_claims_kind"),
        ),
        sa.CheckConstraint(
            "slot IN ('happened', 'date', 'title', 'artist', 'target', 'place', 'number', 'platform')",
            name=op.f("ck_claims_slot"),
        ),
        sa.CheckConstraint(
            "status IN ('official', 'confirmed', 'reported', 'rumor', 'unverified', 'conflicting')",
            name=op.f("ck_claims_status"),
        ),
        sa.ForeignKeyConstraint(
            ["event_id"], ["events.id"], name=op.f("fk_claims_event_id_events"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_claims")),
        sa.UniqueConstraint("event_id", "claim_key", name=op.f("uq_claims_event_id_claim_key")),
    )
    with op.batch_alter_table("claims", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_claims_event_id"), ["event_id"], unique=False)

    op.create_table(
        "event_entities",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("event_id", BIGID, nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("entity_id", sa.BigInteger(), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.CheckConstraint(
            "kind IN ('artist', 'label', 'track', 'album')", name=op.f("ck_event_entities_kind")
        ),
        sa.CheckConstraint(
            "role IN ('main', 'featured', 'producer', 'target', 'mentioned')",
            name=op.f("ck_event_entities_role"),
        ),
        sa.ForeignKeyConstraint(
            ["event_id"],
            ["events.id"],
            name=op.f("fk_event_entities_event_id_events"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_event_entities")),
        sa.UniqueConstraint(
            "event_id",
            "kind",
            "entity_id",
            "role",
            name=op.f("uq_event_entities_event_id_kind_entity_id_role"),
        ),
    )
    with op.batch_alter_table("event_entities", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_event_entities_event_id"), ["event_id"], unique=False)
        batch_op.create_index(
            "ix_event_entities_kind_entity_id", ["kind", "entity_id"], unique=False
        )

    op.create_table(
        "event_members",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("event_id", BIGID, nullable=False),
        sa.Column("telegram_post_id", sa.Uuid(), nullable=True),
        sa.Column("article_id", sa.Uuid(), nullable=True),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("linked_by", sa.String(length=16), nullable=False),
        sa.Column("similarity", JSON, nullable=True),
        sa.Column("source_key", sa.String(length=300), nullable=False),
        sa.Column("source_name", sa.String(length=200), nullable=False),
        sa.Column("reliability", sa.String(length=16), nullable=False),
        sa.Column("simhash", sa.BigInteger(), nullable=True),
        sa.Column("forwarded_from", sa.BigInteger(), nullable=True),
        sa.Column("facts_status", sa.String(length=16), nullable=False),
        sa.Column("joined_at", TS, nullable=False),
        sa.CheckConstraint(
            "facts_status IN ('pending', 'done', 'skipped', 'failed')",
            name=op.f("ck_event_members_facts_status"),
        ),
        sa.CheckConstraint(
            "linked_by IN ('new', 'exact', 'near', 'semantic', 'admin')",
            name=op.f("ck_event_members_linked_by"),
        ),
        sa.CheckConstraint(
            "reliability IN ('official', 'high', 'medium', 'low')",
            name=op.f("ck_event_members_reliability"),
        ),
        sa.CheckConstraint(
            "role IN ('lead', 'duplicate', 'admin')", name=op.f("ck_event_members_role")
        ),
        sa.CheckConstraint(
            "(telegram_post_id IS NULL) <> (article_id IS NULL)",
            name=op.f("ck_event_members_one_item"),
        ),
        sa.ForeignKeyConstraint(
            ["article_id"], ["articles.id"], name=op.f("fk_event_members_article_id_articles")
        ),
        sa.ForeignKeyConstraint(
            ["event_id"], ["events.id"], name=op.f("fk_event_members_event_id_events")
        ),
        sa.ForeignKeyConstraint(
            ["telegram_post_id"],
            ["telegram_posts.id"],
            name=op.f("fk_event_members_telegram_post_id_telegram_posts"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_event_members")),
        sa.UniqueConstraint("article_id", name=op.f("uq_event_members_article_id")),
        sa.UniqueConstraint("telegram_post_id", name=op.f("uq_event_members_telegram_post_id")),
    )
    with op.batch_alter_table("event_members", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_event_members_event_id"), ["event_id"], unique=False)

    op.create_table(
        "evidence",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("claim_id", BIGID, nullable=False),
        sa.Column("member_id", BIGID, nullable=False),
        sa.Column("stance", sa.String(length=16), nullable=False),
        sa.Column("value", sa.Text(), nullable=True),
        sa.Column("value_key", sa.String(length=300), nullable=True),
        sa.Column("quote", sa.Text(), nullable=False),
        sa.Column("hedged", sa.Boolean(), nullable=False),
        sa.Column("attributed_to", sa.String(length=200), nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.CheckConstraint("stance IN ('supports', 'denies')", name=op.f("ck_evidence_stance")),
        sa.ForeignKeyConstraint(
            ["claim_id"],
            ["claims.id"],
            name=op.f("fk_evidence_claim_id_claims"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["member_id"],
            ["event_members.id"],
            name=op.f("fk_evidence_member_id_event_members"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_evidence")),
        sa.UniqueConstraint("claim_id", "member_id", name=op.f("uq_evidence_claim_id_member_id")),
    )
    with op.batch_alter_table("evidence", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_evidence_claim_id"), ["claim_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_evidence_member_id"), ["member_id"], unique=False)

    op.create_table(
        "tracks",
        sa.Column("artist_id", BIGID, nullable=True),
        sa.Column("label_id", BIGID, nullable=True),
        sa.Column("event_id", BIGID, nullable=True),
        sa.Column("album_id", BIGID, nullable=True),
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("scene", sa.String(length=8), nullable=False),
        sa.Column("title", sa.String(length=300), nullable=False),
        sa.Column("title_key", sa.String(length=300), nullable=False),
        sa.Column("work_key", sa.String(length=420), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("featured", JSON, nullable=False),
        sa.Column("producers", JSON, nullable=False),
        sa.Column("release_date", sa.Date(), nullable=True),
        sa.Column("platforms", JSON, nullable=False),
        sa.Column("official_url", sa.String(length=2048), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("facts", JSON, nullable=False),
        sa.Column("first_seen_at", TS, nullable=False),
        sa.Column("last_seen_at", TS, nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.CheckConstraint(
            "kind IN ('single', 'track', 'music_video')", name=op.f("ck_tracks_kind")
        ),
        sa.CheckConstraint(
            "status IN ('announced', 'released', 'unconfirmed')", name=op.f("ck_tracks_status")
        ),
        sa.ForeignKeyConstraint(
            ["album_id"], ["albums.id"], name=op.f("fk_tracks_album_id_albums")
        ),
        sa.ForeignKeyConstraint(
            ["artist_id"], ["artists.id"], name=op.f("fk_tracks_artist_id_artists")
        ),
        sa.ForeignKeyConstraint(
            ["event_id"], ["events.id"], name=op.f("fk_tracks_event_id_events")
        ),
        sa.ForeignKeyConstraint(
            ["label_id"], ["labels.id"], name=op.f("fk_tracks_label_id_labels")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tracks")),
        sa.UniqueConstraint("scene", "work_key", name=op.f("uq_tracks_scene_work_key")),
    )
    with op.batch_alter_table("tracks", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_tracks_artist_id"), ["artist_id"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("tracks", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_tracks_artist_id"))

    op.drop_table("tracks")
    with op.batch_alter_table("evidence", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_evidence_member_id"))
        batch_op.drop_index(batch_op.f("ix_evidence_claim_id"))

    op.drop_table("evidence")
    with op.batch_alter_table("event_members", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_event_members_event_id"))

    op.drop_table("event_members")
    with op.batch_alter_table("event_entities", schema=None) as batch_op:
        batch_op.drop_index("ix_event_entities_kind_entity_id")
        batch_op.drop_index(batch_op.f("ix_event_entities_event_id"))

    op.drop_table("event_entities")
    with op.batch_alter_table("claims", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_claims_event_id"))

    op.drop_table("claims")
    with op.batch_alter_table("albums", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_albums_artist_id"))

    op.drop_table("albums")
    with op.batch_alter_table("events", schema=None) as batch_op:
        batch_op.drop_index("ix_events_scene_last_seen_at")

    op.drop_table("events")
    op.drop_table("embeddings")
    with op.batch_alter_table("artist_aliases", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_artist_aliases_artist_id"))

    op.drop_table("artist_aliases")
    op.drop_table("labels")
    op.drop_table("artists")
