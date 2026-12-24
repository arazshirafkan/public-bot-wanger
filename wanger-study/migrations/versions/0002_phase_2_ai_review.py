"""Phase 2: ai_runs, summaries, review_requests, telegram_updates; articles.summary_id and approval.

Items queued by Phase 1 (in the source's own words) go back to "new" so they get a Persian text.
Types are spelled out (no imports from the application), as in 0001.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-24 10:26:28.338206
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ai_runs",
        sa.Column(
            "id",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            autoincrement=True,
            nullable=False,
        ),
        sa.Column("run_id", sa.String(length=64), nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("operation", sa.String(length=32), nullable=False),
        sa.Column("prompt_version", sa.String(length=64), nullable=False),
        sa.Column(
            "article_ids",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("input_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("output_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("thinking_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("response_excerpt", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_runs")),
    )
    op.create_index(op.f("ix_ai_runs_run_id"), "ai_runs", ["run_id"], unique=False)
    op.create_index(op.f("ix_ai_runs_started_at"), "ai_runs", ["started_at"], unique=False)
    op.create_table(
        "telegram_updates",
        sa.Column("update_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column(
            "payload",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=True,
        ),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("outcome", sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint("update_id", name=op.f("pk_telegram_updates")),
    )
    op.create_index(
        op.f("ix_telegram_updates_processed_at"), "telegram_updates", ["processed_at"], unique=False
    )
    op.create_table(
        "review_requests",
        sa.Column(
            "id",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            autoincrement=True,
            nullable=False,
        ),
        sa.Column("article_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.Column("version", sa.String(length=24), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("outcome", sa.String(length=32), nullable=True),
        sa.Column("closed_by", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["article_id"],
            ["articles.id"],
            name=op.f("fk_review_requests_article_id_articles"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_review_requests")),
    )
    op.create_index(
        op.f("ix_review_requests_article_id"), "review_requests", ["article_id"], unique=False
    )
    op.create_index(
        "ix_review_requests_status_kind", "review_requests", ["status", "kind"], unique=False
    )
    op.create_table(
        "summaries",
        sa.Column(
            "id",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            autoincrement=True,
            nullable=False,
        ),
        sa.Column("article_id", sa.BigInteger(), nullable=False),
        sa.Column("language", sa.String(length=8), nullable=False),
        sa.Column("origin", sa.String(length=16), nullable=False),
        sa.Column("prompt_version", sa.String(length=64), nullable=False),
        sa.Column("model", sa.String(length=64), nullable=True),
        sa.Column(
            "draft",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column(
            "guard",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column("valid", sa.Boolean(), nullable=False),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["article_id"],
            ["articles.id"],
            name=op.f("fk_summaries_article_id_articles"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_summaries")),
    )
    op.create_index(op.f("ix_summaries_article_id"), "summaries", ["article_id"], unique=False)
    op.add_column("articles", sa.Column("summary_id", sa.BigInteger(), nullable=True))
    op.add_column("articles", sa.Column("approved_by", sa.BigInteger(), nullable=True))
    op.add_column("articles", sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True))
    op.execute(
        "DELETE FROM processing_jobs WHERE stage = 'publish' AND status = 'pending' "
        "AND article_id IN (SELECT id FROM articles WHERE status = 'queued')"
    )
    op.execute("UPDATE articles SET status = 'new' WHERE status = 'queued'")


def downgrade() -> None:
    # Phase 1 cannot write a text or know an approval: what waits goes to the owner's queue
    op.execute("DELETE FROM processing_jobs WHERE stage IN ('ai', 'review')")
    op.execute(
        "DELETE FROM processing_jobs WHERE stage = 'publish' AND status = 'pending' "
        "AND article_id IN (SELECT id FROM articles WHERE status = 'queued')"
    )
    op.execute("UPDATE articles SET status = 'held' WHERE status IN ('ai_pending', 'queued')")
    op.drop_column("articles", "approved_at")
    op.drop_column("articles", "approved_by")
    op.drop_column("articles", "summary_id")
    op.drop_index(op.f("ix_summaries_article_id"), table_name="summaries")
    op.drop_table("summaries")
    op.drop_index("ix_review_requests_status_kind", table_name="review_requests")
    op.drop_index(op.f("ix_review_requests_article_id"), table_name="review_requests")
    op.drop_table("review_requests")
    op.drop_index(op.f("ix_telegram_updates_processed_at"), table_name="telegram_updates")
    op.drop_table("telegram_updates")
    op.drop_index(op.f("ix_ai_runs_started_at"), table_name="ai_runs")
    op.drop_index(op.f("ix_ai_runs_run_id"), table_name="ai_runs")
    op.drop_table("ai_runs")
