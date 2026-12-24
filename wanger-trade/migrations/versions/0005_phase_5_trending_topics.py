"""Phase 5: trending_topics (one row per detected trend and its private message).

Breaking news, digests, rules and the bot's settings need no table: they use ``articles.scores``,
``published_posts`` (own keys ``digest:…``) and ``settings``.

Types are spelled out (no imports from the application). PostgreSQL and SQLite.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-24 12:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "trending_topics",
        sa.Column(
            "id",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            autoincrement=True,
            nullable=False,
        ),
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("window_minutes", sa.Integer(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column("baseline", sa.Float(), nullable=False),
        sa.Column("ratio", sa.Float(), nullable=False),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trending_topics")),
    )
    op.create_index(
        op.f("ix_trending_topics_detected_at"), "trending_topics", ["detected_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_trending_topics_detected_at"), table_name="trending_topics")
    op.drop_table("trending_topics")
