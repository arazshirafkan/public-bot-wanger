"""Phase 2 schema: public sources and their health, articles, translations, summaries, the
terminology dictionary; an ``article_id`` next to ``telegram_post_id`` in processing_jobs,
published_posts, ai_runs and system_logs; ``reliability`` for source channels (D-20).

Additive only: no Phase 1 column changes, so a Phase 1 database upgrades in place. Types are
spelled out (no imports from the application) so this migration never changes when the code
does. Works on PostgreSQL (production) and SQLite (tests).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-21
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

#: frozen copies of the application's column types (wanger_rapnews/core/db_base.py)
TS = sa.DateTime(timezone=True)
JSON = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
BIGID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.create_table(
        "sources",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("kind", sa.String(length=8), nullable=False),
        sa.Column("url", sa.String(length=2048), nullable=False),
        sa.Column("url_key", sa.String(length=64), nullable=False),
        sa.Column("site_url", sa.String(length=2048), nullable=True),
        sa.Column("language", sa.String(length=8), nullable=True),
        sa.Column("reliability", sa.String(length=16), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("scope", sa.String(length=16), nullable=False),
        sa.Column("mode", sa.String(length=16), nullable=True),
        sa.Column("require_review", sa.Boolean(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("terms_ok", sa.Boolean(), nullable=False),
        sa.Column("link_pattern", sa.String(length=300), nullable=True),
        sa.Column("fetch_interval_minutes", sa.Integer(), nullable=False),
        sa.Column("etag", sa.String(length=255), nullable=True),
        sa.Column("last_modified", sa.String(length=64), nullable=True),
        sa.Column("next_fetch_at", TS, nullable=True),
        sa.Column("last_fetched_at", TS, nullable=True),
        sa.Column("last_success_at", TS, nullable=True),
        sa.Column("consecutive_failures", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("robots_allowed", sa.Boolean(), nullable=True),
        sa.Column("robots_checked_at", TS, nullable=True),
        sa.Column("robots_reason", sa.String(length=200), nullable=True),
        sa.Column("meta", JSON, nullable=True),
        sa.Column("added_by", sa.BigInteger(), nullable=True),
        sa.Column("updated_by", sa.BigInteger(), nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.CheckConstraint("kind IN ('rss', 'web')", name=op.f("ck_sources_kind")),
        sa.CheckConstraint(
            "reliability IN ('official', 'high', 'medium', 'low')",
            name=op.f("ck_sources_reliability"),
        ),
        sa.CheckConstraint("scope IN ('dedicated', 'mixed')", name=op.f("ck_sources_scope")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sources")),
        sa.UniqueConstraint("url_key", name=op.f("uq_sources_url_key")),
    )
    with op.batch_alter_table("sources", schema=None) as batch_op:
        batch_op.create_index(
            "ix_sources_active_next_fetch", ["active", "next_fetch_at"], unique=False
        )

    op.create_table(
        "terminology",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("term", sa.String(length=100), nullable=False),
        sa.Column("term_key", sa.String(length=100), nullable=False),
        sa.Column("fa", sa.String(length=100), nullable=False),
        sa.Column("note", sa.String(length=300), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("updated_by", sa.BigInteger(), nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_terminology")),
        sa.UniqueConstraint("term_key", name=op.f("uq_terminology_term_key")),
    )
    op.create_table(
        "articles",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("source_id", BIGID, nullable=True),
        sa.Column("origin", sa.String(length=16), nullable=False),
        sa.Column("guid", sa.String(length=512), nullable=True),
        sa.Column("guid_key", sa.String(length=64), nullable=True),
        sa.Column("url", sa.String(length=2048), nullable=False),
        sa.Column("url_key", sa.String(length=64), nullable=False),
        sa.Column("site_name", sa.String(length=200), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), server_default="", nullable=False),
        sa.Column("content", sa.Text(), server_default="", nullable=False),
        sa.Column("author", sa.String(length=200), nullable=True),
        sa.Column("source_date", TS, nullable=True),
        sa.Column("language", sa.String(length=8), nullable=True),
        sa.Column("tags", JSON, nullable=False),
        sa.Column("paywalled", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("content_hash", sa.String(length=80), nullable=True),
        sa.Column("simhash", sa.BigInteger(), nullable=True),
        sa.Column("token_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("normalized_text", sa.Text(), server_default="", nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("status_reason", sa.Text(), nullable=True),
        sa.Column("relevance", JSON, nullable=True),
        sa.Column("classification", JSON, nullable=True),
        sa.Column("mode_used", sa.String(length=16), nullable=True),
        sa.Column("verification", sa.String(length=16), nullable=True),
        sa.Column("scores", JSON, nullable=True),
        sa.Column("ai_output", JSON, nullable=True),
        sa.Column("excerpt", sa.Text(), nullable=True),
        sa.Column("review", JSON, nullable=True),
        sa.Column("duplicate_of", sa.Uuid(), nullable=True),
        sa.Column("duplicate_info", JSON, nullable=True),
        sa.Column("meta", JSON, nullable=True),
        sa.Column("added_by", sa.BigInteger(), nullable=True),
        sa.Column("fetched_at", TS, nullable=False),
        sa.Column("processed_at", TS, nullable=True),
        sa.Column("published_at", TS, nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.CheckConstraint("origin IN ('feed', 'web', 'manual')", name=op.f("ck_articles_origin")),
        sa.CheckConstraint(
            "status IN ('received', 'processing', 'pending_review', 'approved', 'published', 'rejected', 'failed', 'uncertain', 'ignored_duplicate', 'ignored_irrelevant', 'ignored_old')",
            name=op.f("ck_articles_status"),
        ),
        sa.ForeignKeyConstraint(
            ["source_id"], ["sources.id"], name=op.f("fk_articles_source_id_sources")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_articles")),
        sa.UniqueConstraint("source_id", "guid_key", name=op.f("uq_articles_source_id_guid_key")),
        sa.UniqueConstraint("url_key", name=op.f("uq_articles_url_key")),
    )
    with op.batch_alter_table("articles", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_articles_content_hash"), ["content_hash"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_articles_created_at"), ["created_at"], unique=False)
        batch_op.create_index(batch_op.f("ix_articles_source_id"), ["source_id"], unique=False)
        batch_op.create_index("ix_articles_status_created", ["status", "created_at"], unique=False)

    op.create_table(
        "source_health",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("source_id", BIGID, nullable=False),
        sa.Column("fetched_at", TS, nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("items", sa.Integer(), server_default="0", nullable=False),
        sa.Column("new_items", sa.Integer(), server_default="0", nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["sources.id"],
            name=op.f("fk_source_health_source_id_sources"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_source_health")),
    )
    with op.batch_alter_table("source_health", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_source_health_fetched_at"), ["fetched_at"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_source_health_source_id"), ["source_id"], unique=False)

    op.create_table(
        "summaries",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("article_id", sa.Uuid(), nullable=True),
        sa.Column("telegram_post_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("language", sa.String(length=8), nullable=False),
        sa.Column("headline", sa.String(length=300), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("postcheck", JSON, nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("prompt_version", sa.String(length=64), nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.ForeignKeyConstraint(
            ["article_id"], ["articles.id"], name=op.f("fk_summaries_article_id_articles")
        ),
        sa.ForeignKeyConstraint(
            ["telegram_post_id"],
            ["telegram_posts.id"],
            name=op.f("fk_summaries_telegram_post_id_telegram_posts"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_summaries")),
    )
    with op.batch_alter_table("summaries", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_summaries_article_id"), ["article_id"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_summaries_telegram_post_id"), ["telegram_post_id"], unique=False
        )

    op.create_table(
        "translations",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("article_id", sa.Uuid(), nullable=True),
        sa.Column("telegram_post_id", sa.Uuid(), nullable=True),
        sa.Column("source_language", sa.String(length=8), nullable=True),
        sa.Column("target_language", sa.String(length=8), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("prompt_version", sa.String(length=64), nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.ForeignKeyConstraint(
            ["article_id"], ["articles.id"], name=op.f("fk_translations_article_id_articles")
        ),
        sa.ForeignKeyConstraint(
            ["telegram_post_id"],
            ["telegram_posts.id"],
            name=op.f("fk_translations_telegram_post_id_telegram_posts"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_translations")),
    )
    with op.batch_alter_table("translations", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_translations_article_id"), ["article_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_translations_telegram_post_id"), ["telegram_post_id"], unique=False
        )

    with op.batch_alter_table("ai_runs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("article_id", sa.Uuid(), nullable=True))
        batch_op.create_index(batch_op.f("ix_ai_runs_article_id"), ["article_id"], unique=False)
        batch_op.create_foreign_key(
            batch_op.f("fk_ai_runs_article_id_articles"), "articles", ["article_id"], ["id"]
        )

    with op.batch_alter_table("processing_jobs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("article_id", sa.Uuid(), nullable=True))
        batch_op.create_index(
            batch_op.f("ix_processing_jobs_article_id"), ["article_id"], unique=False
        )
        batch_op.create_foreign_key(
            batch_op.f("fk_processing_jobs_article_id_articles"), "articles", ["article_id"], ["id"]
        )

    with op.batch_alter_table("published_posts", schema=None) as batch_op:
        batch_op.add_column(sa.Column("article_id", sa.Uuid(), nullable=True))
        batch_op.create_index(
            batch_op.f("ix_published_posts_article_id"), ["article_id"], unique=False
        )
        batch_op.create_foreign_key(
            batch_op.f("fk_published_posts_article_id_articles"), "articles", ["article_id"], ["id"]
        )

    with op.batch_alter_table("source_channel_settings", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("reliability", sa.String(length=16), server_default="medium", nullable=False)
        )

    with op.batch_alter_table("system_logs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("article_id", sa.Uuid(), nullable=True))
        batch_op.create_index(batch_op.f("ix_system_logs_article_id"), ["article_id"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("system_logs", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_system_logs_article_id"))
        batch_op.drop_column("article_id")

    with op.batch_alter_table("source_channel_settings", schema=None) as batch_op:
        batch_op.drop_column("reliability")

    with op.batch_alter_table("published_posts", schema=None) as batch_op:
        batch_op.drop_constraint(
            batch_op.f("fk_published_posts_article_id_articles"), type_="foreignkey"
        )
        batch_op.drop_index(batch_op.f("ix_published_posts_article_id"))
        batch_op.drop_column("article_id")

    with op.batch_alter_table("processing_jobs", schema=None) as batch_op:
        batch_op.drop_constraint(
            batch_op.f("fk_processing_jobs_article_id_articles"), type_="foreignkey"
        )
        batch_op.drop_index(batch_op.f("ix_processing_jobs_article_id"))
        batch_op.drop_column("article_id")

    with op.batch_alter_table("ai_runs", schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f("fk_ai_runs_article_id_articles"), type_="foreignkey")
        batch_op.drop_index(batch_op.f("ix_ai_runs_article_id"))
        batch_op.drop_column("article_id")

    with op.batch_alter_table("translations", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_translations_telegram_post_id"))
        batch_op.drop_index(batch_op.f("ix_translations_article_id"))

    op.drop_table("translations")
    with op.batch_alter_table("summaries", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_summaries_telegram_post_id"))
        batch_op.drop_index(batch_op.f("ix_summaries_article_id"))

    op.drop_table("summaries")
    with op.batch_alter_table("source_health", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_source_health_source_id"))
        batch_op.drop_index(batch_op.f("ix_source_health_fetched_at"))

    op.drop_table("source_health")
    with op.batch_alter_table("articles", schema=None) as batch_op:
        batch_op.drop_index("ix_articles_status_created")
        batch_op.drop_index(batch_op.f("ix_articles_source_id"))
        batch_op.drop_index(batch_op.f("ix_articles_created_at"))
        batch_op.drop_index(batch_op.f("ix_articles_content_hash"))

    op.drop_table("articles")
    op.drop_table("terminology")
    with op.batch_alter_table("sources", schema=None) as batch_op:
        batch_op.drop_index("ix_sources_active_next_fetch")

    op.drop_table("sources")
