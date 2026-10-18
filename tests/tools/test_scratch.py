"""The harnesses' throwaway database, against a real Postgres.

Created empty and migrated to head, dropped afterwards — and dropped too when the migration
fails, which the copies this replaced did not do.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from eulen.data.engine import normalise_database_url
from tools import scratch
from tools.scratch import ScratchDatabase


async def _exists(database_url: str, name: str) -> bool:
    url, connect_args = normalise_database_url(database_url)
    engine = create_async_engine(url, connect_args=connect_args)
    try:
        async with engine.connect() as connection:
            found = await connection.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": name}
            )
            return found.scalar() is not None
    finally:
        await engine.dispose()


async def test_a_scratch_database_is_migrated_then_dropped(postgres_url: str) -> None:
    database = ScratchDatabase(postgres_url, prefix="eulen_scratch_test")

    await database.create()
    try:
        assert await _exists(postgres_url, database.name)
        engine = create_async_engine(
            database.url, connect_args=normalise_database_url(postgres_url)[1]
        )
        try:
            async with engine.connect() as connection:
                head = await connection.execute(text("SELECT version_num FROM alembic_version"))
                assert head.scalar()
        finally:
            await engine.dispose()
    finally:
        await database.drop()

    assert not await _exists(postgres_url, database.name)


async def test_a_failed_migration_leaves_no_database_behind(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(connection: object) -> None:
        raise RuntimeError("a migration that cannot apply")

    monkeypatch.setattr(scratch, "_upgrade", broken)
    database = ScratchDatabase(postgres_url, prefix="eulen_scratch_test")

    with pytest.raises(RuntimeError, match="cannot apply"):
        await database.create()

    assert not await _exists(postgres_url, database.name)
