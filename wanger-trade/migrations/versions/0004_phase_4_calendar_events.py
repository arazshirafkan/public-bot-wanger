"""Phase 4: calendar_events (the official release schedules).

The daily calendar post and the posts of the extra channels use ``published_posts`` as it is
(``article_id`` empty, their own idempotency key); translations are rows of ``summaries``.
Downgrade: those rows go, the columns stay.

Types are spelled out (no imports from the application). PostgreSQL and SQLite.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-24 09:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "calendar_events",
        sa.Column(
            "id",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            autoincrement=True,
            nullable=False,
        ),
        sa.Column("source_id", sa.String(length=32), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("name_fa", sa.String(length=200), nullable=False),
        sa.Column("country", sa.String(length=2), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("important", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_calendar_events")),
        sa.UniqueConstraint(
            "source_id", "name_fa", "day", name=op.f("uq_calendar_events_source_id_name_fa_day")
        ),
    )
    op.create_index(op.f("ix_calendar_events_day"), "calendar_events", ["day"], unique=False)


def downgrade() -> None:
    op.execute("DELETE FROM summaries WHERE origin = 'translation'")
    op.drop_index(op.f("ix_calendar_events_day"), table_name="calendar_events")
    op.drop_table("calendar_events")
