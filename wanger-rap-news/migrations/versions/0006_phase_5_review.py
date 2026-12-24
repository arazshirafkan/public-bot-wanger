"""Phase 5 schema (docs/DECISIONS.md D-42 … D-43): spec §6 ``corrections`` (every correction of
a published item: an admin's /correct edit, delete or note, and the correction messages of
source edits), and two moments on posts and articles — when a semi-automatic item is published
unless an admin decides first (``auto_approve_at``), and when /correct … delete withdrew it
(``withdrawn_at``).

Additive only: one new table and four nullable columns; no existing column changes, so a
Phase 4 database upgrades in place. Types are spelled out (no imports from the application),
so this migration never changes when the code does.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: frozen copies of the application's column types (wanger_rapnews/core/db_base.py)
TS = sa.DateTime(timezone=True)
JSON = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
BIGID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.create_table(
        "corrections",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("telegram_post_id", sa.Uuid(), nullable=True),
        sa.Column("article_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("admin_id", sa.BigInteger(), nullable=True),
        sa.Column("destination_chat_id", sa.BigInteger(), nullable=True),
        sa.Column("result", JSON, nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.CheckConstraint(
            "kind IN ('edit', 'delete', 'note', 'source_edit', 'edit_fallback')",
            name=op.f("ck_corrections_kind"),
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'done', 'fallback', 'failed')",
            name=op.f("ck_corrections_status"),
        ),
        sa.CheckConstraint(
            "(telegram_post_id IS NULL) <> (article_id IS NULL)",
            name=op.f("ck_corrections_one_item"),
        ),
        sa.ForeignKeyConstraint(
            ["article_id"], ["articles.id"], name=op.f("fk_corrections_article_id_articles")
        ),
        sa.ForeignKeyConstraint(
            ["telegram_post_id"],
            ["telegram_posts.id"],
            name=op.f("fk_corrections_telegram_post_id_telegram_posts"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_corrections")),
    )
    with op.batch_alter_table("corrections", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_corrections_telegram_post_id"), ["telegram_post_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_corrections_article_id"), ["article_id"], unique=False)
        batch_op.create_index("ix_corrections_created_at", ["created_at"], unique=False)

    for table in ("telegram_posts", "articles"):
        with op.batch_alter_table(table, schema=None) as batch_op:
            batch_op.add_column(sa.Column("auto_approve_at", TS, nullable=True))
            batch_op.add_column(sa.Column("withdrawn_at", TS, nullable=True))


def downgrade() -> None:
    for table in ("articles", "telegram_posts"):
        with op.batch_alter_table(table, schema=None) as batch_op:
            batch_op.drop_column("withdrawn_at")
            batch_op.drop_column("auto_approve_at")
    with op.batch_alter_table("corrections", schema=None) as batch_op:
        batch_op.drop_index("ix_corrections_created_at")
        batch_op.drop_index(batch_op.f("ix_corrections_article_id"))
        batch_op.drop_index(batch_op.f("ix_corrections_telegram_post_id"))

    op.drop_table("corrections")
