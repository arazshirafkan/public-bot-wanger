"""Phase 2 (docs/DECISIONS.md D-26): one destination channel per language. Every source channel,
public source, post and article gets a ``scene`` — the language of the destination channel it
belongs to (``fa``: Persian rap, in Persian; ``ru``: Russian rap, in Russian).

Additive only: four columns whose default is ``fa``, because everything before this migration
was Persian. Types are spelled out (no imports from the application) so this migration never
changes when the code does. Works on PostgreSQL (production) and SQLite (tests).

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-22
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("source_channel_settings", "sources", "telegram_posts", "articles")


def upgrade() -> None:
    for table in TABLES:
        with op.batch_alter_table(table, schema=None) as batch_op:
            batch_op.add_column(
                sa.Column("scene", sa.String(length=8), server_default="fa", nullable=False)
            )


def downgrade() -> None:
    for table in reversed(TABLES):
        with op.batch_alter_table(table, schema=None) as batch_op:
            batch_op.drop_column("scene")
