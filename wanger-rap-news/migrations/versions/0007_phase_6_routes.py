"""Phase 6 schema (docs/DECISIONS.md D-47 … D-48): routed channels — ``routes`` (the rule of one
channel: which scenes, categories, breaking news or importance it takes) and ``route_copies``
(one copy of one published item in one routed channel, with its translation when the channel's
language differs).

Additive only: two new tables; no existing column or constraint changes (a routed channel is a
``channels`` row with role ``destination``), so a Phase 5 database upgrades in place. Types are
spelled out (no imports from the application), so this migration never changes when the code
does.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: frozen copies of the application's column types (wanger_rapnews/core/db_base.py)
TS = sa.DateTime(timezone=True)
JSON = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
BIGID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")

COPY_STATUSES = (
    "'pending', 'review', 'sent', 'uncertain', 'skipped', 'rejected', 'failed', 'withdrawn'"
)


def upgrade() -> None:
    op.create_table(
        "routes",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("channel_id", BIGID, nullable=False),
        sa.Column("scenes", JSON, nullable=False),
        sa.Column("categories", JSON, nullable=True),
        sa.Column("breaking", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("min_importance", sa.Integer(), nullable=True),
        sa.Column("active", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("since", TS, nullable=False),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("updated_by", sa.BigInteger(), nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.CheckConstraint(
            "min_importance IS NULL OR min_importance BETWEEN 0 AND 100",
            name=op.f("ck_routes_min_importance"),
        ),
        sa.ForeignKeyConstraint(
            ["channel_id"], ["channels.id"], name=op.f("fk_routes_channel_id_channels")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_routes")),
        sa.UniqueConstraint("channel_id", name=op.f("uq_routes_channel_id")),
    )
    op.create_table(
        "route_copies",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("route_id", BIGID, nullable=False),
        sa.Column("channel_id", BIGID, nullable=False),
        sa.Column("telegram_post_id", sa.Uuid(), nullable=True),
        sa.Column("article_id", sa.Uuid(), nullable=True),
        sa.Column("language", sa.String(length=8), nullable=False),
        sa.Column("translated", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("text", JSON, nullable=True),
        sa.Column("draft", JSON, nullable=True),
        sa.Column("main_key", sa.String(length=64), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_attempt_at", TS, nullable=True),
        sa.Column("decided_by", sa.BigInteger(), nullable=True),
        sa.Column("message_ids", JSON, nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("sent_at", TS, nullable=True),
        sa.Column("withdrawn_at", TS, nullable=True),
        sa.CheckConstraint(f"status IN ({COPY_STATUSES})", name=op.f("ck_route_copies_status")),
        sa.CheckConstraint(
            "(telegram_post_id IS NULL) <> (article_id IS NULL)",
            name=op.f("ck_route_copies_one_item"),
        ),
        sa.ForeignKeyConstraint(
            ["article_id"], ["articles.id"], name=op.f("fk_route_copies_article_id_articles")
        ),
        sa.ForeignKeyConstraint(
            ["channel_id"], ["channels.id"], name=op.f("fk_route_copies_channel_id_channels")
        ),
        sa.ForeignKeyConstraint(
            ["route_id"], ["routes.id"], name=op.f("fk_route_copies_route_id_routes")
        ),
        sa.ForeignKeyConstraint(
            ["telegram_post_id"],
            ["telegram_posts.id"],
            name=op.f("fk_route_copies_telegram_post_id_telegram_posts"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_route_copies")),
        sa.UniqueConstraint(
            "channel_id", "article_id", name=op.f("uq_route_copies_channel_id_article_id")
        ),
        sa.UniqueConstraint(
            "channel_id",
            "telegram_post_id",
            name=op.f("uq_route_copies_channel_id_telegram_post_id"),
        ),
    )
    with op.batch_alter_table("route_copies", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_route_copies_route_id"), ["route_id"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_route_copies_telegram_post_id"), ["telegram_post_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_route_copies_article_id"), ["article_id"], unique=False
        )
        batch_op.create_index("ix_route_copies_due", ["status", "next_attempt_at"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("route_copies", schema=None) as batch_op:
        batch_op.drop_index("ix_route_copies_due")
        batch_op.drop_index(batch_op.f("ix_route_copies_article_id"))
        batch_op.drop_index(batch_op.f("ix_route_copies_telegram_post_id"))
        batch_op.drop_index(batch_op.f("ix_route_copies_route_id"))
    op.drop_table("route_copies")
    op.drop_table("routes")
