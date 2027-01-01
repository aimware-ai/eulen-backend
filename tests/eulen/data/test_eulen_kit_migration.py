"""Migration 0121 adds the Eulen Kit's tables and marks (§16.7).

Against a database of its own, staged at 0120, for the reason `test_migrations.py` gives: a
downgrade drops what every other test depends on.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import Connection, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.eulen.data.test_migrations import _columns, _run, _tables, unmigrated_url

__all__ = ["unmigrated_url"]  # the fixture this module requests

ADDED = (
    ("threads", "kit_key_id"),
    ("threads", "kit_knows_me"),
    ("turn_requests", "instructions"),
    ("turn_requests", "reasoning_level"),
    ("attachments", "from_kit"),
)
TABLES = {"kit_keys", "kit_requests"}


def _present(connection: Connection) -> set[str]:
    columns = {
        f"{table}.{column}" for table, column in ADDED if column in _columns(connection, table)
    }
    return columns | (TABLES & _tables(connection))


def _store(connection: Connection) -> None:
    """An account, a conversation and a file, as the version before writes them."""
    user = uuid.uuid4()
    connection.execute(
        text("INSERT INTO users (id, email) VALUES (:id, 'somebody@example.edu')"), {"id": user}
    )
    connection.execute(
        text("INSERT INTO threads (id, user_id) VALUES (gen_random_uuid(), :user)"), {"user": user}
    )
    connection.execute(
        text(
            "INSERT INTO attachments (id, owner_user_id, filename, storage_key, mime, bytes, "
            "sha256, ingest_status) VALUES (gen_random_uuid(), :user, 'a.txt', :key, "
            "'text/plain', 1, :digest, 'ready')"
        ),
        {"user": user, "key": f"att/{uuid.uuid4().hex}", "digest": uuid.uuid4().hex * 2},
    )


async def test_it_is_added_empty_and_the_version_before_still_writes(unmigrated_url: str) -> None:
    engine = create_async_engine(unmigrated_url)
    everything = {f"{table}.{column}" for table, column in ADDED} | TABLES
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0120")
            await connection.run_sync(_store)
            assert await connection.run_sync(_present) == set()

            await connection.run_sync(_run, "0121")
            assert await connection.run_sync(_present) == everything
            await connection.run_sync(_store)
            threads = await connection.execute(text("SELECT kit_key_id, kit_knows_me FROM threads"))
            assert [tuple(row) for row in threads] == [(None, None)] * 2
            files = await connection.execute(text("SELECT from_kit FROM attachments"))
            assert files.scalars().all() == [False, False]

            await connection.run_sync(_run, "0120", downgrade=True)
            assert await connection.run_sync(_present) == set()
    finally:
        await engine.dispose()


@pytest.mark.parametrize("table", ["threads", "turn_requests", "attachments", "users"])
async def test_it_gives_up_behind_a_long_transaction_and_changes_nothing(
    unmigrated_url: str, table: str
) -> None:
    """Requests wait behind the lock it asks for, so it must not go on asking."""
    engine = create_async_engine(unmigrated_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0120")
        async with engine.begin() as writing:
            await writing.execute(text(f"LOCK TABLE {table} IN ROW EXCLUSIVE MODE"))
            with pytest.raises(DBAPIError, match="lock timeout"):
                async with engine.begin() as connection:
                    await connection.run_sync(_run, "0121")
        async with engine.begin() as connection:
            assert await connection.run_sync(_present) == set()
    finally:
        await engine.dispose()
