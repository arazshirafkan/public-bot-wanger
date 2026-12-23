"""Phase 4 schema (docs/DECISIONS.md D-37 … D-41): trending snapshots (spec §6
``trending_topics``), disses / beefs, the signals behind an event's importance, and the moment
a post or an article was marked «🚨 خبر فوری».

Additive only: two new tables and three nullable columns; no existing column changes, so a
Phase 3 database upgrades in place. Types are spelled out (no imports from the application),
so this migration never changes when the code does.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: frozen copies of the application's column types (wanger_rapnews/core/db_base.py)
TS = sa.DateTime(timezone=True)
JSON = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
BIGID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.create_table(
        "trending_topics",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("scene", sa.String(length=8), nullable=False),
        sa.Column("entity_kind", sa.String(length=16), nullable=False),
        sa.Column("entity_id", BIGID, nullable=False),
        sa.Column("name", sa.String(length=300), nullable=False),
        sa.Column("window_hours", sa.Float(), nullable=False),
        sa.Column("mentions", sa.Integer(), nullable=False),
        sa.Column("baseline", sa.Float(), nullable=False),
        sa.Column("score", sa.Float(), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("events", JSON, nullable=False),
        sa.Column("computed_at", TS, nullable=False),
        sa.CheckConstraint(
            "entity_kind IN ('artist', 'label', 'track', 'album')",
            name=op.f("ck_trending_topics_entity_kind"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trending_topics")),
    )
    with op.batch_alter_table("trending_topics", schema=None) as batch_op:
        batch_op.create_index(
            "ix_trending_topics_scene_computed_at", ["scene", "computed_at"], unique=False
        )

    op.create_table(
        "disses",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("scene", sa.String(length=8), nullable=False),
        sa.Column("event_id", BIGID, nullable=False),
        sa.Column("from_artist_id", BIGID, nullable=True),
        sa.Column("to_artist_id", BIGID, nullable=True),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("claim_id", BIGID, nullable=True),
        sa.Column("line", sa.String(length=16), nullable=True),
        sa.Column("origins", sa.Integer(), server_default="0", nullable=False),
        sa.Column("track_id", BIGID, nullable=True),
        sa.Column("first_seen_at", TS, nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.CheckConstraint(
            "kind IN ('diss', 'diss_response', 'beef')", name=op.f("ck_disses_kind")
        ),
        sa.CheckConstraint("status IN ('confirmed', 'unconfirmed')", name=op.f("ck_disses_status")),
        sa.ForeignKeyConstraint(
            ["claim_id"], ["claims.id"], name=op.f("fk_disses_claim_id_claims")
        ),
        sa.ForeignKeyConstraint(
            ["event_id"], ["events.id"], name=op.f("fk_disses_event_id_events")
        ),
        sa.ForeignKeyConstraint(
            ["from_artist_id"], ["artists.id"], name=op.f("fk_disses_from_artist_id_artists")
        ),
        sa.ForeignKeyConstraint(
            ["to_artist_id"], ["artists.id"], name=op.f("fk_disses_to_artist_id_artists")
        ),
        sa.ForeignKeyConstraint(
            ["track_id"], ["tracks.id"], name=op.f("fk_disses_track_id_tracks")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_disses")),
        sa.UniqueConstraint("event_id", name=op.f("uq_disses_event_id")),
    )
    with op.batch_alter_table("disses", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_disses_from_artist_id"), ["from_artist_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_disses_to_artist_id"), ["to_artist_id"], unique=False)
        batch_op.create_index(
            "ix_disses_scene_first_seen_at", ["scene", "first_seen_at"], unique=False
        )

    with op.batch_alter_table("events", schema=None) as batch_op:
        batch_op.add_column(sa.Column("importance_details", JSON, nullable=True))
    for table in ("telegram_posts", "articles"):
        with op.batch_alter_table(table, schema=None) as batch_op:
            batch_op.add_column(sa.Column("breaking_at", TS, nullable=True))


def downgrade() -> None:
    for table in ("articles", "telegram_posts"):
        with op.batch_alter_table(table, schema=None) as batch_op:
            batch_op.drop_column("breaking_at")
    with op.batch_alter_table("events", schema=None) as batch_op:
        batch_op.drop_column("importance_details")
    with op.batch_alter_table("disses", schema=None) as batch_op:
        batch_op.drop_index("ix_disses_scene_first_seen_at")
        batch_op.drop_index(batch_op.f("ix_disses_to_artist_id"))
        batch_op.drop_index(batch_op.f("ix_disses_from_artist_id"))

    op.drop_table("disses")
    with op.batch_alter_table("trending_topics", schema=None) as batch_op:
        batch_op.drop_index("ix_trending_topics_scene_computed_at")

    op.drop_table("trending_topics")
