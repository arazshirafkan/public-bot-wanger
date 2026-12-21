"""Phase 1 initial schema: channels and their settings, posts, sends, jobs, AI runs, settings,
logs, the update inbox and lease locks. PostgreSQL also gets the pgvector extension (spec §3:
"installed from the start"; the embedding columns come with the phases that use them).

Types are spelled out (no imports from the application) so this migration never changes when
the code does. Works on PostgreSQL (production) and SQLite (tests).

Revision ID: 0001
Revises:
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: frozen copies of the application's column types (wanger_rapnews/core/db_base.py)
TS = sa.DateTime(timezone=True)
JSON = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
BIGID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def _create_pgvector() -> None:
    """CREATE EXTENSION vector where the server offers it (Neon, Supabase, pgvector/pgvector),
    inside a SAVEPOINT: a database without it (or without the right) still migrates — the
    doctor reports it, and only later phases need it."""
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    offered = bind.execute(
        sa.text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")
    ).scalar()
    if not offered:
        return
    try:
        with bind.begin_nested():
            bind.execute(sa.text("CREATE EXTENSION IF NOT EXISTS vector"))
    except sa.exc.DBAPIError:
        pass


def upgrade() -> None:
    _create_pgvector()
    op.create_table(
        "admins",
        sa.Column("telegram_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("created_at", TS, server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", TS, server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("telegram_id", name=op.f("pk_admins")),
    )
    op.create_table(
        "channels",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("username", sa.String(length=64), nullable=True),
        sa.Column("title", sa.String(length=255), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("added_by", sa.BigInteger(), nullable=True),
        sa.Column("created_at", TS, server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", TS, server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.CheckConstraint("role IN ('source', 'destination')", name=op.f("ck_channels_role")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_channels")),
        sa.UniqueConstraint("chat_id", name=op.f("uq_channels_chat_id")),
    )
    with op.batch_alter_table("channels", schema=None) as batch_op:
        batch_op.create_index("ix_channels_role_active", ["role", "active"], unique=False)
        batch_op.create_index(batch_op.f("ix_channels_username"), ["username"], unique=False)

    op.create_table(
        "locks",
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("holder", sa.String(length=64), nullable=False),
        sa.Column("acquired_at", TS, nullable=False),
        sa.Column("expires_at", TS, nullable=False),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_locks")),
    )
    op.create_table(
        "settings",
        sa.Column("key", sa.String(length=128), nullable=False),
        sa.Column("value", JSON, nullable=False),
        sa.Column("updated_at", TS, server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_settings")),
    )
    op.create_table(
        "system_logs",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("level", sa.String(length=10), nullable=False),
        sa.Column("event", sa.String(length=100), nullable=False),
        sa.Column("telegram_post_id", sa.Uuid(), nullable=True),
        sa.Column("context", JSON, nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_system_logs")),
    )
    with op.batch_alter_table("system_logs", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_system_logs_created_at"), ["created_at"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_system_logs_telegram_post_id"), ["telegram_post_id"], unique=False
        )

    op.create_table(
        "telegram_updates",
        sa.Column("update_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=True),
        sa.Column("payload", JSON, nullable=False),
        sa.Column("via", sa.String(length=16), nullable=False),
        sa.Column("received_at", TS, nullable=False),
        sa.Column("processed_at", TS, nullable=True),
        sa.Column("outcome", sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint("update_id", name=op.f("pk_telegram_updates")),
    )
    with op.batch_alter_table("telegram_updates", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_telegram_updates_processed_at"), ["processed_at"], unique=False
        )

    op.create_table(
        "destination_settings",
        sa.Column("channel_id", BIGID, nullable=False),
        sa.Column("default_mode", sa.String(length=16), nullable=False),
        sa.Column("default_language", sa.String(length=8), nullable=False),
        sa.Column("auto_publish", sa.Boolean(), nullable=False),
        sa.Column("minimum_confidence", sa.Integer(), nullable=False),
        sa.Column("minimum_importance", sa.Integer(), nullable=False),
        sa.Column("cta_text", sa.String(length=200), nullable=False),
        sa.Column("caption_overflow", sa.String(length=24), nullable=False),
        sa.Column("edit_fallback", sa.String(length=16), nullable=False),
        sa.Column("mirror_deletes", sa.Boolean(), nullable=False),
        sa.Column("updated_by", sa.BigInteger(), nullable=True),
        sa.Column("updated_at", TS, server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.ForeignKeyConstraint(
            ["channel_id"],
            ["channels.id"],
            name=op.f("fk_destination_settings_channel_id_channels"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("channel_id", name=op.f("pk_destination_settings")),
    )
    op.create_table(
        "source_channel_settings",
        sa.Column("channel_id", BIGID, nullable=False),
        sa.Column("mode", sa.String(length=16), nullable=True),
        sa.Column("preserve_media", sa.Boolean(), nullable=False),
        sa.Column("add_source_link", sa.Boolean(), nullable=False),
        sa.Column("add_destination_link", sa.Boolean(), nullable=False),
        sa.Column("require_review", sa.Boolean(), nullable=False),
        sa.Column("edit_behavior", sa.String(length=24), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("updated_by", sa.BigInteger(), nullable=True),
        sa.Column("updated_at", TS, server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.ForeignKeyConstraint(
            ["channel_id"],
            ["channels.id"],
            name=op.f("fk_source_channel_settings_channel_id_channels"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("channel_id", name=op.f("pk_source_channel_settings")),
    )
    op.create_table(
        "telegram_posts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("chat_username", sa.String(length=64), nullable=True),
        sa.Column("source_channel_id", BIGID, nullable=True),
        sa.Column("source_message_id", sa.BigInteger(), nullable=False),
        sa.Column("media_group_id", sa.String(length=64), nullable=True),
        sa.Column("source_message_url", sa.String(length=255), nullable=True),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("caption", sa.Text(), nullable=True),
        sa.Column("entities", JSON, nullable=False),
        sa.Column("media", JSON, nullable=False),
        sa.Column("date", TS, nullable=False),
        sa.Column("edit_date", TS, nullable=True),
        sa.Column("views", sa.Integer(), nullable=True),
        sa.Column("forwards", sa.Integer(), nullable=True),
        sa.Column("reply_to", sa.BigInteger(), nullable=True),
        sa.Column("forward_origin", JSON, nullable=True),
        sa.Column("author_signature", sa.String(length=128), nullable=True),
        sa.Column("content_hash", sa.String(length=80), nullable=True),
        sa.Column("simhash", sa.BigInteger(), nullable=True),
        sa.Column("token_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("normalized_text", sa.Text(), server_default="", nullable=False),
        sa.Column("processing_status", sa.String(length=24), nullable=False),
        sa.Column("status_reason", sa.Text(), nullable=True),
        sa.Column("mode_used", sa.String(length=16), nullable=True),
        sa.Column("classification", JSON, nullable=True),
        sa.Column("verification", sa.String(length=16), nullable=True),
        sa.Column("scores", JSON, nullable=True),
        sa.Column("duplicate_of", sa.Uuid(), nullable=True),
        sa.Column("duplicate_info", JSON, nullable=True),
        sa.Column("ai_output", JSON, nullable=True),
        sa.Column("review", JSON, nullable=True),
        sa.Column("pending_edit", JSON, nullable=True),
        sa.Column("meta", JSON, nullable=True),
        sa.Column("content_version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("buffer_until", TS, nullable=True),
        sa.Column("source_deleted_at", TS, nullable=True),
        sa.Column("processed_at", TS, nullable=True),
        sa.Column("published_at", TS, nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.CheckConstraint(
            "processing_status IN ('received', 'buffered', 'processing', 'pending_review', 'approved', 'published', 'rejected', 'failed', 'uncertain', 'ignored_duplicate', 'ignored_loop', 'ignored_unsupported')",
            name=op.f("ck_telegram_posts_status"),
        ),
        sa.ForeignKeyConstraint(
            ["source_channel_id"],
            ["channels.id"],
            name=op.f("fk_telegram_posts_source_channel_id_channels"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_telegram_posts")),
        sa.UniqueConstraint(
            "chat_id", "media_group_id", name=op.f("uq_telegram_posts_chat_id_media_group_id")
        ),
        sa.UniqueConstraint(
            "chat_id", "source_message_id", name=op.f("uq_telegram_posts_chat_id_source_message_id")
        ),
    )
    with op.batch_alter_table("telegram_posts", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_telegram_posts_content_hash"), ["content_hash"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_telegram_posts_created_at"), ["created_at"], unique=False
        )
        batch_op.create_index(
            "ix_telegram_posts_status_created", ["processing_status", "created_at"], unique=False
        )

    op.create_table(
        "ai_runs",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("telegram_post_id", sa.Uuid(), nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("operation", sa.String(length=32), nullable=False),
        sa.Column("prompt_version", sa.String(length=64), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("cost_usd", sa.Float(), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.ForeignKeyConstraint(
            ["telegram_post_id"],
            ["telegram_posts.id"],
            name=op.f("fk_ai_runs_telegram_post_id_telegram_posts"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_runs")),
    )
    with op.batch_alter_table("ai_runs", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_ai_runs_created_at"), ["created_at"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_ai_runs_telegram_post_id"), ["telegram_post_id"], unique=False
        )

    op.create_table(
        "processing_jobs",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("job_key", sa.String(length=200), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("telegram_post_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("run_after", TS, nullable=False),
        sa.Column("locked_by", sa.String(length=64), nullable=True),
        sa.Column("locked_at", TS, nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("details", JSON, nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("finished_at", TS, nullable=True),
        sa.ForeignKeyConstraint(
            ["telegram_post_id"],
            ["telegram_posts.id"],
            name=op.f("fk_processing_jobs_telegram_post_id_telegram_posts"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_processing_jobs")),
        sa.UniqueConstraint("job_key", name=op.f("uq_processing_jobs_job_key")),
    )
    with op.batch_alter_table("processing_jobs", schema=None) as batch_op:
        batch_op.create_index(
            "ix_processing_jobs_status_run_after", ["status", "run_after"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_processing_jobs_telegram_post_id"), ["telegram_post_id"], unique=False
        )

    op.create_table(
        "published_posts",
        sa.Column("id", BIGID, autoincrement=True, nullable=False),
        sa.Column("idempotency_key", sa.String(length=200), nullable=False),
        sa.Column("telegram_post_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("destination_chat_id", sa.BigInteger(), nullable=False),
        sa.Column("destination_message_ids", JSON, nullable=False),
        sa.Column("mode_used", sa.String(length=16), nullable=True),
        sa.Column("method", sa.String(length=32), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("reply_to_message_id", sa.BigInteger(), nullable=True),
        sa.Column("details", JSON, nullable=True),
        sa.Column("claimed_at", TS, nullable=False),
        sa.Column("published_at", TS, nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.ForeignKeyConstraint(
            ["telegram_post_id"],
            ["telegram_posts.id"],
            name=op.f("fk_published_posts_telegram_post_id_telegram_posts"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_published_posts")),
        sa.UniqueConstraint("idempotency_key", name=op.f("uq_published_posts_idempotency_key")),
    )
    with op.batch_alter_table("published_posts", schema=None) as batch_op:
        batch_op.create_index(
            "ix_published_posts_status_claimed", ["status", "claimed_at"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_published_posts_telegram_post_id"), ["telegram_post_id"], unique=False
        )

    op.create_table(
        "bot_messages",
        sa.Column("chat_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("message_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("published_post_id", BIGID, nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.ForeignKeyConstraint(
            ["published_post_id"],
            ["published_posts.id"],
            name=op.f("fk_bot_messages_published_post_id_published_posts"),
        ),
        sa.PrimaryKeyConstraint("chat_id", "message_id", name=op.f("pk_bot_messages")),
    )


def downgrade() -> None:
    op.drop_table("bot_messages")
    with op.batch_alter_table("published_posts", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_published_posts_telegram_post_id"))
        batch_op.drop_index("ix_published_posts_status_claimed")

    op.drop_table("published_posts")
    with op.batch_alter_table("processing_jobs", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_processing_jobs_telegram_post_id"))
        batch_op.drop_index("ix_processing_jobs_status_run_after")

    op.drop_table("processing_jobs")
    with op.batch_alter_table("ai_runs", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_ai_runs_telegram_post_id"))
        batch_op.drop_index(batch_op.f("ix_ai_runs_created_at"))

    op.drop_table("ai_runs")
    with op.batch_alter_table("telegram_posts", schema=None) as batch_op:
        batch_op.drop_index("ix_telegram_posts_status_created")
        batch_op.drop_index(batch_op.f("ix_telegram_posts_created_at"))
        batch_op.drop_index(batch_op.f("ix_telegram_posts_content_hash"))

    op.drop_table("telegram_posts")
    op.drop_table("source_channel_settings")
    op.drop_table("destination_settings")
    with op.batch_alter_table("telegram_updates", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_telegram_updates_processed_at"))

    op.drop_table("telegram_updates")
    with op.batch_alter_table("system_logs", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_system_logs_telegram_post_id"))
        batch_op.drop_index(batch_op.f("ix_system_logs_created_at"))

    op.drop_table("system_logs")
    op.drop_table("settings")
    op.drop_table("locks")
    with op.batch_alter_table("channels", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_channels_username"))
        batch_op.drop_index("ix_channels_role_active")

    op.drop_table("channels")
    op.drop_table("admins")
