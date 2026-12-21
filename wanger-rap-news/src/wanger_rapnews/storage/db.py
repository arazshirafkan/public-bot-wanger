"""The database handle: one ``tx()`` = one transaction with every repository on it."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncEngine

from wanger_rapnews.core.db_engine import create_engine, session_factory
from wanger_rapnews.storage.repositories import Repos


class Database:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self._sessions = session_factory(engine)

    @classmethod
    def from_url(cls, url: str) -> Database:
        return cls(create_engine(url))

    @property
    def dialect(self) -> str:
        return self.engine.dialect.name

    @asynccontextmanager
    async def tx(self) -> AsyncIterator[Repos]:
        """Commit on success, roll back on any error."""
        async with self._sessions() as session, session.begin():
            yield Repos(session)

    async def dispose(self) -> None:
        await self.engine.dispose()
