"""Phase 2: base_texts, translations, deliveries (one queue per language), name_glossary, ai_runs,
review_requests, telegram_updates; scores and review columns on articles.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-23 21:05:25.788737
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

ID_TYPE = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "ai_runs",
        sa.Column("id", ID_TYPE, autoincrement=True, nullable=False),
        sa.Column("run_id", sa.String(length=64), nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("operation", sa.String(length=32), nullable=False),
        sa.Column("prompt_version", sa.String(length=64), nullable=False),
        sa.Column("article_ids", JSON_TYPE, nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("input_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("output_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("thinking_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("cost_usd", sa.Float(), server_default="0", nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_runs")),
    )
    op.create_index(op.f("ix_ai_runs_run_id"), "ai_runs", ["run_id"], unique=False)
    op.create_index(op.f("ix_ai_runs_started_at"), "ai_runs", ["started_at"], unique=False)

    op.create_table(
        "name_glossary",
        sa.Column("id", ID_TYPE, autoincrement=True, nullable=False),
        sa.Column("key", sa.String(length=200), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("aliases", JSON_TYPE, nullable=False),
        sa.Column("language", sa.String(length=8), nullable=False),
        sa.Column("local_name", sa.String(length=200), nullable=False),
        sa.Column("verified", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("verified_by", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_name_glossary")),
        sa.UniqueConstraint("key", "language", name=op.f("uq_name_glossary_key_language")),
    )
    op.create_table(
        "telegram_updates",
        sa.Column("update_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("payload", JSON_TYPE, nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("outcome", sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint("update_id", name=op.f("pk_telegram_updates")),
    )
    op.create_index(
        op.f("ix_telegram_updates_processed_at"), "telegram_updates", ["processed_at"], unique=False
    )

    op.create_table(
        "base_texts",
        sa.Column("id", ID_TYPE, autoincrement=True, nullable=False),
        sa.Column("article_id", sa.BigInteger(), nullable=False),
        sa.Column("origin", sa.String(length=16), nullable=False),
        sa.Column("prompt_version", sa.String(length=64), nullable=False),
        sa.Column("model", sa.String(length=64), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("platforms", JSON_TYPE, nullable=False),
        sa.Column("release", JSON_TYPE, nullable=True),
        sa.Column("game", sa.String(length=200), nullable=True),
        sa.Column("names", JSON_TYPE, nullable=False),
        sa.Column("draft", JSON_TYPE, nullable=True),
        sa.Column("guard", JSON_TYPE, nullable=True),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["article_id"],
            ["articles.id"],
            name=op.f("fk_base_texts_article_id_articles"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_base_texts")),
    )
    op.create_index(op.f("ix_base_texts_article_id"), "base_texts", ["article_id"], unique=False)
    op.create_index(op.f("ix_base_texts_game"), "base_texts", ["game"], unique=False)

    op.create_table(
        "review_requests",
        sa.Column("id", ID_TYPE, autoincrement=True, nullable=False),
        sa.Column("article_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=True),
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
        "deliveries",
        sa.Column("id", ID_TYPE, autoincrement=True, nullable=False),
        sa.Column("article_id", sa.BigInteger(), nullable=False),
        sa.Column("language", sa.String(length=8), nullable=False),
        sa.Column("base_text_id", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("priority", sa.Integer(), server_default="50", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason", sa.String(length=300), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["article_id"],
            ["articles.id"],
            name=op.f("fk_deliveries_article_id_articles"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["base_text_id"],
            ["base_texts.id"],
            name=op.f("fk_deliveries_base_text_id_base_texts"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_deliveries")),
        sa.UniqueConstraint(
            "article_id", "language", name=op.f("uq_deliveries_article_id_language")
        ),
    )
    op.create_index(
        "ix_deliveries_status_language_priority",
        "deliveries",
        ["status", "language", "priority"],
        unique=False,
    )

    op.create_table(
        "translations",
        sa.Column("id", ID_TYPE, autoincrement=True, nullable=False),
        sa.Column("base_text_id", sa.BigInteger(), nullable=False),
        sa.Column("language", sa.String(length=8), nullable=False),
        sa.Column("prompt_version", sa.String(length=64), nullable=False),
        sa.Column("model", sa.String(length=64), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.String(length=300), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["base_text_id"],
            ["base_texts.id"],
            name=op.f("fk_translations_base_text_id_base_texts"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_translations")),
        sa.UniqueConstraint(
            "base_text_id",
            "language",
            "prompt_version",
            name=op.f("uq_translations_base_text_id_language_prompt_version"),
        ),
    )
    with op.batch_alter_table("articles", schema=None) as batch_op:
        batch_op.add_column(sa.Column("base_text_id", sa.BigInteger(), nullable=True))
        batch_op.add_column(sa.Column("certainty", sa.String(length=16), nullable=True))
        batch_op.add_column(sa.Column("importance_score", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("confidence_score", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("scores", JSON_TYPE, nullable=True))
        batch_op.add_column(sa.Column("review_reason", sa.String(length=300), nullable=True))
        batch_op.add_column(sa.Column("approved_by", sa.BigInteger(), nullable=True))
        batch_op.add_column(sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("articles", schema=None) as batch_op:
        batch_op.drop_column("approved_at")
        batch_op.drop_column("approved_by")
        batch_op.drop_column("review_reason")
        batch_op.drop_column("scores")
        batch_op.drop_column("confidence_score")
        batch_op.drop_column("importance_score")
        batch_op.drop_column("certainty")
        batch_op.drop_column("base_text_id")

    op.drop_table("translations")
    op.drop_index("ix_deliveries_status_language_priority", table_name="deliveries")

    op.drop_table("deliveries")
    op.drop_index("ix_review_requests_status_kind", table_name="review_requests")
    op.drop_index(op.f("ix_review_requests_article_id"), table_name="review_requests")

    op.drop_table("review_requests")
    op.drop_index(op.f("ix_base_texts_game"), table_name="base_texts")
    op.drop_index(op.f("ix_base_texts_article_id"), table_name="base_texts")

    op.drop_table("base_texts")
    op.drop_index(op.f("ix_telegram_updates_processed_at"), table_name="telegram_updates")

    op.drop_table("telegram_updates")
    op.drop_table("name_glossary")
    op.drop_index(op.f("ix_ai_runs_started_at"), table_name="ai_runs")
    op.drop_index(op.f("ix_ai_runs_run_id"), table_name="ai_runs")

    op.drop_table("ai_runs")
