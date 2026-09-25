"""A throwaway database for one harness run, migrated to head and dropped afterwards.

A harness run must never touch a developer's working data, so every tool that drives the
product against Postgres builds a database of its own rather than using the one
`DATABASE_URL` names — and building the schema from nothing on every run keeps
`alembic upgrade` against an empty database a tested path rather than a remembered one.

Written once here. Three tools used to carry their own copy of these steps and four more
reached into two of those copies' private helpers; one of the copies left the database
behind whenever the migration failed, because the drop only guarded what came after it.
"""

from __future__ import annotations

import uuid
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import create_async_engine

from eulen.data.engine import normalise_database_url
from tools.paths import REPOSITORY_ROOT


class ScratchDatabase:
    """One run's database: `create` it, use `url`, and `drop` it in a `finally`."""

    def __init__(self, database_url: str, *, prefix: str) -> None:
        self._admin_url, self._connect_args = normalise_database_url(database_url)
        self.name = f"{prefix}_{uuid.uuid4().hex}"
        self.url = _with_database(self._admin_url, self.name)

    @property
    def connect_args(self) -> dict[str, Any]:
        """The driver arguments the configured URL carried, for an engine over `url`."""
        return dict(self._connect_args)

    async def create(self) -> None:
        """Create the database and migrate it to head, dropping it again if that fails."""
        admin = create_async_engine(
            self._admin_url, connect_args=self._connect_args, isolation_level="AUTOCOMMIT"
        )
        try:
            async with admin.connect() as connection:
                await connection.execute(text(f'CREATE DATABASE "{self.name}"'))
        finally:
            await admin.dispose()

        try:
            engine = create_async_engine(self.url, connect_args=self._connect_args)
            try:
                async with engine.begin() as connection:
                    await connection.run_sync(_upgrade)
            finally:
                await engine.dispose()
        except BaseException:
            await self.drop()
            raise

    async def drop(self) -> None:
        """Drop the database, closing any connection still open on it."""
        admin = create_async_engine(
            self._admin_url, connect_args=self._connect_args, isolation_level="AUTOCOMMIT"
        )
        try:
            async with admin.connect() as connection:
                await connection.execute(
                    text(f'DROP DATABASE IF EXISTS "{self.name}" WITH (FORCE)')
                )
        finally:
            await admin.dispose()


def _with_database(url: str, name: str) -> str:
    return urlunsplit(urlsplit(url)._replace(path=f"/{name}"))


def _upgrade(connection: Connection) -> None:
    from alembic import command
    from alembic.config import Config as AlembicConfig

    config = AlembicConfig(str(REPOSITORY_ROOT / "alembic.ini"))
    config.attributes["connection"] = connection
    command.upgrade(config, "head")
