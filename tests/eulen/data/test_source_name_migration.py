"""Migration 0117 adds `corpus_documents.source_name` and turns off the pending list of the index
on `source_records.external_ids`, filing what is in it.

Against a database of its own, staged at 0116, for the reason `test_migrations.py` gives: a
downgrade drops what every other test depends on.
"""

from __future__ import annotations

import pytest
from sqlalchemy import Connection, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.eulen.data.test_migrations import _columns, _run, unmigrated_url

__all__ = ["unmigrated_url"]  # the fixture this module requests

INDEX = "ix_source_records_external_ids"


def _name_works(connection: Connection, first: int, count: int) -> None:
    connection.execute(
        text(
            "INSERT INTO source_records (id, external_ids, fetched_at) "
            "SELECT gen_random_uuid(), jsonb_build_object('pmid', n::text), now() "
            "FROM generate_series(CAST(:first AS int), CAST(:last AS int)) AS n"
        ),
        {"first": first, "last": first + count - 1},
    )


def _pending(connection: Connection) -> int:
    """How many pages the list held. Asking is filing them: the function is the only reader of the
    list that needs no extension."""
    filed: int = connection.execute(
        text("SELECT gin_clean_pending_list(CAST(:index AS regclass))"), {"index": INDEX}
    ).scalar_one()
    return filed


def _options(connection: Connection) -> list[str] | None:
    options: list[str] | None = connection.execute(
        text("SELECT reloptions FROM pg_class WHERE relname = :index"), {"index": INDEX}
    ).scalar_one()
    return options


async def test_what_was_pending_is_filed_and_nothing_is_kept_pending_again(
    unmigrated_url: str,
) -> None:
    engine = create_async_engine(unmigrated_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0116")
            await connection.run_sync(_name_works, 1, 500)
            # As the index was: what is written is kept pending.
            assert await connection.run_sync(_pending) > 0
            await connection.run_sync(_name_works, 501, 500)

            await connection.run_sync(_run, "0117")
            assert await connection.run_sync(_options) == ["fastupdate=off"]
            assert await connection.run_sync(_pending) == 0
            await connection.run_sync(_name_works, 1001, 500)
            assert await connection.run_sync(_pending) == 0
            assert "source_name" in await connection.run_sync(_columns, "corpus_documents")

            await connection.run_sync(_run, "0116", downgrade=True)
            assert await connection.run_sync(_options) is None
            assert "source_name" not in await connection.run_sync(_columns, "corpus_documents")
    finally:
        await engine.dispose()


async def test_it_gives_up_behind_a_long_transaction_and_changes_nothing(
    unmigrated_url: str,
) -> None:
    """Requests wait behind the lock it asks for, so it must not go on asking."""
    engine = create_async_engine(unmigrated_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0116")
        async with engine.begin() as reading:
            await reading.execute(text("SELECT count(*) FROM source_records"))
            with pytest.raises(DBAPIError, match="lock timeout"):
                async with engine.begin() as connection:
                    await connection.run_sync(_run, "0117")
        async with engine.begin() as connection:
            assert await connection.run_sync(_options) is None
            assert "source_name" not in await connection.run_sync(_columns, "corpus_documents")
    finally:
        await engine.dispose()
