"""INSERT with the dialect's ON CONFLICT support — the same helper as ``repositories._insert``,
shared by the Phase 3 repositories (``repositories_intel.py``) without an import cycle."""

from __future__ import annotations

from typing import Any

from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession


def dialect_insert(session: AsyncSession, table: Any) -> Any:
    """PostgreSQL in production, SQLite in tests."""
    name = session.get_bind().dialect.name
    if name == "postgresql":
        return postgresql.insert(table)
    if name == "sqlite":
        return sqlite.insert(table)
    raise RuntimeError(f"unsupported database dialect: {name}")
