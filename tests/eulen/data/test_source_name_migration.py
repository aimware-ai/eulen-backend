"""Migration 0117 adds `corpus_documents.source_name` and turns off the pending list of the index
on `source_records.external_ids`, filing what is in it. 0118 names the sources stored by then.

Against a database of its own, staged at 0116, for the reason `test_migrations.py` gives: a
downgrade drops what every other test depends on.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import Connection, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from eulen.knowledge.external.models import document_identity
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


def _store(connection: Connection, name: str, kind: str = "paper") -> uuid.UUID:
    """A source as it was stored under this identifier before the column."""
    document_id = document_identity(name)
    connection.execute(
        text(
            "INSERT INTO corpus_documents (id, kind, title, language) "
            "VALUES (:id, CAST(:kind AS document_kind), 'A source', 'en')"
        ),
        {"id": document_id, "kind": kind},
    )
    return document_id


def _names(connection: Connection) -> dict[uuid.UUID, str | None]:
    rows = connection.execute(text("SELECT id, source_name FROM corpus_documents"))
    return {row.id: row.source_name for row in rows}


async def test_a_stored_source_is_named_by_whichever_identifier_it_was_stored_under(
    unmigrated_url: str,
) -> None:
    engine = create_async_engine(unmigrated_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0117")
            by_doi = await connection.run_sync(_store, "doi:10.1/a")
            by_value = await connection.run_sync(_store, "openalex:W1")
            by_old_name = await connection.run_sync(_store, "pmid:31")
            page = await connection.run_sync(_store, "url:https://example.org/a", "web")
            unknown = await connection.run_sync(_store, "doi:10.1/unknown")
            book = await connection.run_sync(_store, "doi:10.1/a-book", "book")
            await connection.execute(
                text(
                    "INSERT INTO source_records (id, doi, external_ids, fetched_at) VALUES "
                    "(gen_random_uuid(), '10.1/a', "
                    '\'{"openalex": "W1", "pmid": "32", "pmid\\:31": true}\', now()), '
                    "(gen_random_uuid(), '10.1/a-book', '{}', now())"
                )
            )
            await connection.execute(
                text(
                    "INSERT INTO web_cache (url_hash, url, content_hash, extracted_text, "
                    "fetched_at, expires_at) "
                    "VALUES ('h', 'https://example.org/a', 'c', '', now(), now())"
                )
            )

        async with engine.connect() as writer:
            # A row a turn holds is passed over, not waited for.
            await writer.execute(
                text("SELECT 1 FROM corpus_documents WHERE id = :id FOR UPDATE"), {"id": by_value}
            )
            async with engine.begin() as connection:
                await connection.execute(text("SET LOCAL lock_timeout = '5s'"))
                await connection.run_sync(_run, "0118")
            await writer.rollback()

        async with engine.begin() as connection:
            expected = {
                by_doi: "doi:10.1/a",
                by_value: None,
                by_old_name: "pmid:31",
                page: "url:https://example.org/a",
                unknown: None,
                book: None,
            }
            assert await connection.run_sync(_names) == expected
            await connection.run_sync(_run, "0117", downgrade=True)
            await connection.run_sync(_run, "0118")
            assert await connection.run_sync(_names) == expected | {by_value: "openalex:W1"}
    finally:
        await engine.dispose()
