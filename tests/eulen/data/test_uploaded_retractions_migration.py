"""Migration 0120 adds `source_records.title` and `corpus_documents.stated_dois`.

Against a database of its own, staged at 0119, for the reason `test_migrations.py` gives: a
downgrade drops what every other test depends on.
"""

from __future__ import annotations

import pytest
from sqlalchemy import Connection, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.eulen.data.test_migrations import _columns, _run, unmigrated_url

__all__ = ["unmigrated_url"]  # the fixture this module requests

ADDED = (("source_records", "title"), ("corpus_documents", "stated_dois"))


def _present(connection: Connection) -> list[bool]:
    return [column in _columns(connection, table) for table, column in ADDED]


def _store(connection: Connection) -> None:
    """A work and a file, as the version before writes them."""
    connection.execute(
        text("INSERT INTO source_records (id, fetched_at) VALUES (gen_random_uuid(), now())")
    )
    connection.execute(
        text(
            "INSERT INTO corpus_documents (id, kind, title, language) "
            "VALUES (gen_random_uuid(), 'user_upload', 'A file', 'en')"
        )
    )


async def test_the_columns_are_added_empty_and_the_version_before_still_writes(
    unmigrated_url: str,
) -> None:
    engine = create_async_engine(unmigrated_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0119")
            await connection.run_sync(_store)
            assert await connection.run_sync(_present) == [False, False]

            await connection.run_sync(_run, "0120")
            await connection.run_sync(_store)
            for table, column in ADDED:
                held = await connection.execute(text(f"SELECT {column} FROM {table}"))
                assert held.scalars().all() == [None, None]

            await connection.run_sync(_run, "0119", downgrade=True)
            assert await connection.run_sync(_present) == [False, False]
    finally:
        await engine.dispose()


@pytest.mark.parametrize("table", ["source_records", "corpus_documents"])
async def test_it_gives_up_behind_a_long_transaction_and_changes_nothing(
    unmigrated_url: str, table: str
) -> None:
    """Requests wait behind the lock it asks for, so it must not go on asking."""
    engine = create_async_engine(unmigrated_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0119")
        async with engine.begin() as reading:
            await reading.execute(text(f"SELECT count(*) FROM {table}"))
            with pytest.raises(DBAPIError, match="lock timeout"):
                async with engine.begin() as connection:
                    await connection.run_sync(_run, "0120")
        async with engine.begin() as connection:
            assert await connection.run_sync(_present) == [False, False]
    finally:
        await engine.dispose()
