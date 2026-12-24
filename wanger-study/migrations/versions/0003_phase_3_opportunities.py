"""Phase 3: opportunities; which post an item answers, corrections (revision) of a post.

Types are spelled out (no imports from the application), as in 0001. The unique constraint changes
through batch_alter_table, because SQLite cannot alter it in place.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-24 11:20:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_KEY = "uq_published_posts_article_id_channel_id"
NEW_KEY = "uq_published_posts_article_id_channel_id_revision"


def upgrade() -> None:
    op.create_table(
        "opportunities",
        sa.Column(
            "id",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            autoincrement=True,
            nullable=False,
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_opportunities")),
    )
    op.add_column("articles", sa.Column("opportunity_id", sa.BigInteger(), nullable=True))
    op.add_column("articles", sa.Column("reply_to_id", sa.BigInteger(), nullable=True))
    op.add_column("articles", sa.Column("reply_kind", sa.String(length=16), nullable=True))
    op.add_column("articles", sa.Column("changed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "articles", sa.Column("revision", sa.Integer(), server_default="0", nullable=False)
    )
    op.create_index(op.f("ix_articles_opportunity_id"), "articles", ["opportunity_id"])
    with op.batch_alter_table("published_posts") as batch:
        batch.add_column(sa.Column("revision", sa.Integer(), server_default="0", nullable=False))
        batch.drop_constraint(op.f(OLD_KEY), type_="unique")
        batch.create_unique_constraint(op.f(NEW_KEY), ["article_id", "channel_id", "revision"])


def downgrade() -> None:
    # Phase 2 knows one post per item: corrections go, their items are published as before
    op.execute(
        "DELETE FROM processing_jobs WHERE stage = 'publish' AND article_id IN "
        "(SELECT id FROM articles WHERE reply_to_id = id AND status IN ('queued', 'held'))"
    )
    op.execute(
        "UPDATE articles SET status = 'published' "
        "WHERE reply_to_id = id AND status IN ('queued', 'held')"
    )
    op.execute("DELETE FROM published_posts WHERE revision > 0")
    with op.batch_alter_table("published_posts") as batch:
        batch.drop_constraint(op.f(NEW_KEY), type_="unique")
        batch.create_unique_constraint(op.f(OLD_KEY), ["article_id", "channel_id"])
        batch.drop_column("revision")
    op.drop_index(op.f("ix_articles_opportunity_id"), table_name="articles")
    for column in ("revision", "changed_at", "reply_kind", "reply_to_id", "opportunity_id"):
        op.drop_column("articles", column)
    op.drop_table("opportunities")
