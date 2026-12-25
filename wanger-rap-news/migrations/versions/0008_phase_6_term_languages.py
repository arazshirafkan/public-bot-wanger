"""A terminology dictionary per language (docs/DECISIONS.md D-62): ``terminology.language`` is
the output language a term's form is for, and a term is unique per language (``UNIQUE
(language, term_key)`` in place of ``UNIQUE (term_key)``).

A Phase 6 database upgrades in place: every term it has becomes a Persian term (``fa``, the
only dictionary until now). The downgrade keeps the Persian terms and drops the other
languages' ones (the old schema has one term per key). Types are spelled out (no imports from
the application), so this migration never changes when the code does.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("terminology", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("language", sa.String(length=8), server_default="fa", nullable=False)
        )
        batch_op.drop_constraint(batch_op.f("uq_terminology_term_key"), type_="unique")
        batch_op.create_unique_constraint(
            batch_op.f("uq_terminology_language_term_key"), ["language", "term_key"]
        )


def downgrade() -> None:
    op.execute(sa.text("DELETE FROM terminology WHERE language <> 'fa'"))
    with op.batch_alter_table("terminology", schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f("uq_terminology_language_term_key"), type_="unique")
        batch_op.create_unique_constraint(batch_op.f("uq_terminology_term_key"), ["term_key"])
        batch_op.drop_column("language")
