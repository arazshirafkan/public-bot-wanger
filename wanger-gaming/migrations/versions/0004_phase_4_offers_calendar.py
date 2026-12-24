"""Phase 4: offers (free games) and calendar_entries (upcoming releases).

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-24 05:09:58.583531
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

ID_TYPE = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "calendar_entries",
        sa.Column("id", ID_TYPE, autoincrement=True, nullable=False),
        sa.Column("game", sa.String(length=200), nullable=False),
        sa.Column("game_key", sa.String(length=200), nullable=False),
        sa.Column("platforms", JSON_TYPE, nullable=False),
        sa.Column("release", JSON_TYPE, nullable=False),
        sa.Column("day", sa.String(length=10), nullable=True),
        sa.Column("hypes", sa.Integer(), server_default="0", nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_calendar_entries")),
    )
    with op.batch_alter_table("calendar_entries", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_calendar_entries_day"), ["day"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_calendar_entries_game_key"), ["game_key"], unique=False
        )

    op.create_table(
        "offers",
        sa.Column("id", ID_TYPE, autoincrement=True, nullable=False),
        sa.Column("external_id", sa.String(length=64), nullable=False),
        sa.Column("game", sa.String(length=300), nullable=False),
        sa.Column("store", sa.String(length=64), nullable=False),
        sa.Column("worth", sa.String(length=32), server_default="", nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_offers")),
        sa.UniqueConstraint("external_id", name=op.f("uq_offers_external_id")),
    )
    with op.batch_alter_table("offers", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_offers_ends_at"), ["ends_at"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("offers", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_offers_ends_at"))

    op.drop_table("offers")
    with op.batch_alter_table("calendar_entries", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_calendar_entries_game_key"))
        batch_op.drop_index(batch_op.f("ix_calendar_entries_day"))

    op.drop_table("calendar_entries")
