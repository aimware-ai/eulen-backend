"""A throwaway database for one harness run, migrated to head and dropped afterwards.

A harness run must never touch a developer's working data, so every tool that drives the
product against Postgres builds a database of its own rather than using the one
`DATABASE_URL` names — and building the schema from nothing on every run keeps
`alembic upgrade` against an empty database a tested path rather than a remembered one.

Written once here. Three tools used to carry their own copy of these steps and four more
reached into two of those copies' private helpers; one of the copies left the database
behind whenever the migration failed, because the drop only guarded what came after it.

**The same rule holds for Redis, by refusal rather than by copy** (`harness_redis`). A harness
drives hundreds of metered turns, and every turn writes streams, admission and credit keys:
about 63,500 commands for 112 gold pairs on 2026-10-21. Pointed at the shared development
instance (an Upstash database with a 500,000-command monthly cap, shared with Track A), one
generation exhausted it for every user of it. A Redis cannot be copied the way a database can,
so a harness runs only against one on this machine: CI's service container, or a local server.
"""

from __future__ import annotations

import uuid
from typing import Final
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import create_async_engine

from config.base import AppSettings
from eulen.data.engine import normalise_database_url
from eulen.data.redis import RedisConnection
from tools.paths import REPOSITORY_ROOT

LOCAL_REDIS_HOSTS: Final = frozenset({"127.0.0.1", "::1", "localhost"})
"""Where a harness's Redis may be: on this machine, like CI's service container."""


class ScratchDatabase:
    """One run's database: `create` it, use `url`, and `drop` it in a `finally`."""

    def __init__(self, database_url: str, *, prefix: str) -> None:
        self._admin_url, self._connect_args = normalise_database_url(database_url)
        self.name = f"{prefix}_{uuid.uuid4().hex}"
        self.url = _with_database(self._admin_url, self.name)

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


class SharedRedisError(RuntimeError):
    """A harness was pointed at a Redis that is not on this machine."""

    def __init__(self, host: str | None) -> None:
        self.host = host
        super().__init__(
            f"REDIS_URL names {host or 'an unnamed host'}, which is not on this machine. A "
            "harness drives hundreds of metered turns, and a shared or hosted Redis absorbs "
            "every command they send: on 2026-10-21 one gold generation exhausted the shared "
            "development instance's monthly cap. Run a Redis locally (OPERATIONS.md, 'A Redis "
            "for harness runs') and point REDIS_URL at it."
        )


def harness_redis(settings: AppSettings) -> RedisConnection:
    """The run's Redis connection, refused unless it is on this machine (`SharedRedisError`).

    An unset `REDIS_URL` is left to `RedisConnection`, whose refusal already says so.
    """
    if settings.redis_url is not None:
        host = urlsplit(settings.redis_url).hostname
        if host not in LOCAL_REDIS_HOSTS:
            raise SharedRedisError(host)
    return RedisConnection(settings)


def _with_database(url: str, name: str) -> str:
    return urlunsplit(urlsplit(url)._replace(path=f"/{name}"))


def _upgrade(connection: Connection) -> None:
    from alembic import command
    from alembic.config import Config as AlembicConfig

    config = AlembicConfig(str(REPOSITORY_ROOT / "alembic.ini"))
    config.attributes["connection"] = connection
    command.upgrade(config, "head")
