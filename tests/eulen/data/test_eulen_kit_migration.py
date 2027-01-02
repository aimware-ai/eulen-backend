"""Migration 0121 adds the Eulen Kit's tables and marks (§16.7).

Against a database of its own, staged at 0120, for the reason `test_migrations.py` gives: a
downgrade drops what every other test depends on.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import Connection, Uuid, bindparam, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from eulen.analytics.account_erasure import STEPS
from tests.eulen.data.test_migrations import _columns, _run, _tables, unmigrated_url

__all__ = ["unmigrated_url"]  # the fixture this module requests

ADDED = (
    ("threads", "kit_key_id"),
    ("threads", "kit_knows_me"),
    ("turn_requests", "instructions"),
    ("turn_requests", "reasoning_level"),
    ("attachments", "kit_key_id"),
)
TABLES = {"kit_keys", "kit_requests"}


INDEX = "uq_attachments_owner_user_id_sha256"


def _present(connection: Connection) -> set[str]:
    columns = {
        f"{table}.{column}" for table, column in ADDED if column in _columns(connection, table)
    }
    return columns | (TABLES & _tables(connection))


def _store(connection: Connection) -> uuid.UUID:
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
    return user


def _definition(connection: Connection) -> str:
    found = connection.execute(
        text("SELECT indexdef FROM pg_indexes WHERE indexname = :name"), {"name": INDEX}
    )
    return str(found.scalar_one())


def _use_the_kit(connection: Connection, user: uuid.UUID) -> None:
    """A key with one request of each kind, naming everything a request can name."""
    connection.execute(
        text(
            """
            WITH key AS (
                INSERT INTO kit_keys (id, user_id, name, secret_hash, last_four)
                VALUES (gen_random_uuid(), :user, 'Mine', 'hash', 'abcd') RETURNING id
            ), thread AS (
                INSERT INTO threads (id, user_id, kit_key_id, kit_knows_me)
                SELECT gen_random_uuid(), :user, id, false FROM key RETURNING id, kit_key_id
            ), message AS (
                INSERT INTO messages (id, branch_root_id, thread_id, role, content, sequence)
                SELECT named.id, named.id, thread.id, 'assistant', 'Two.', 1
                FROM thread, (SELECT gen_random_uuid() AS id) AS named RETURNING id
            ), run AS (
                INSERT INTO deep_research_runs (id, user_id, thread_id, query, status)
                SELECT gen_random_uuid(), :user, id, 'How?', 'completed' FROM thread RETURNING id
            ), council AS (
                INSERT INTO council_sessions (id, user_id, thread_id, question, status,
                    reasoning_effort)
                SELECT gen_random_uuid(), :user, id, 'How?', 'completed', 'high' FROM thread
                RETURNING id
            ), file AS (
                INSERT INTO attachments (id, owner_user_id, kit_key_id, filename, storage_key, mime,
                    bytes, sha256, ingest_status)
                SELECT gen_random_uuid(), :user, id, 'a.txt', 'att/kit', 'text/plain', 1, 'b',
                    'ready' FROM key
            )
            INSERT INTO kit_requests (id, user_id, kit_key_id, experience, thread_id, message_id,
                deep_research_run_id, council_session_id)
            SELECT gen_random_uuid(), :user, thread.kit_key_id, 'eulen', thread.id, message.id,
                pair.run, pair.council
            FROM thread, message, run, council,
                LATERAL (VALUES (run.id, NULL), (NULL, council.id)) AS pair (run, council)
            """
        ),
        {"user": user},
    )
    connection.execute(
        text(
            "UPDATE kit_requests SET previous_request_id = "
            "(SELECT id FROM kit_requests WHERE council_session_id IS NOT NULL) "
            "WHERE deep_research_run_id IS NOT NULL"
        )
    )


async def test_it_is_added_empty_and_the_version_before_still_writes(unmigrated_url: str) -> None:
    engine = create_async_engine(unmigrated_url)
    everything = {f"{table}.{column}" for table, column in ADDED} | TABLES
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0120")
            await connection.run_sync(_store)
            assert await connection.run_sync(_present) == set()
            before = await connection.run_sync(_definition)

            await connection.run_sync(_run, "0121")
            assert await connection.run_sync(_present) == everything
            await connection.run_sync(_store)
            threads = await connection.execute(text("SELECT kit_key_id, kit_knows_me FROM threads"))
            assert [tuple(row) for row in threads] == [(None, None)] * 2
            files = await connection.execute(text("SELECT kit_key_id FROM attachments"))
            assert files.scalars().all() == [None, None]

            await connection.run_sync(_run, "0120", downgrade=True)
            assert await connection.run_sync(_present) == set()
            assert await connection.run_sync(_definition) == before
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


async def test_the_version_before_can_still_erase_an_account_that_used_the_kit(
    unmigrated_url: str,
) -> None:
    """Going back leaves the schema. That version's steps do not know the two tables, and name
    every other in the order they always did; what they leave is in `OPERATIONS.md`."""
    engine = create_async_engine(unmigrated_url)
    steps = [step for step in STEPS if not step.table.startswith("kit_")]
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0121")
            user = await connection.run_sync(_store)
            await connection.run_sync(_use_the_kit, user)
            for step in steps:
                await connection.execute(
                    text(f"DELETE FROM {step.table} WHERE {step.where}").bindparams(
                        bindparam("account", user, type_=Uuid())
                    )
                )
            for table, left in (("threads", 0), ("attachments", 0), ("kit_requests", 0)):
                rows = await connection.execute(text(f"SELECT count(*) FROM {table}"))
                assert rows.scalar_one() == left, table
            assert (await connection.execute(text("SELECT count(*) FROM kit_keys"))).scalar() == 1
            await connection.execute(text("DELETE FROM kit_keys"))
    finally:
        await engine.dispose()


async def test_the_same_bytes_are_kept_once_in_the_app_and_once_for_a_key(
    unmigrated_url: str,
) -> None:
    engine = create_async_engine(unmigrated_url)
    add = text(
        "INSERT INTO attachments (id, owner_user_id, kit_key_id, filename, storage_key, mime, "
        "bytes, sha256, ingest_status) VALUES (gen_random_uuid(), :user, :key, 'a.txt', "
        "'att/same', 'text/plain', 1, 'same', 'ready')"
    )
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0121")
            user = await connection.run_sync(_store)
            await connection.run_sync(_use_the_kit, user)
            key = (await connection.execute(text("SELECT id FROM kit_keys"))).scalar_one()
        for owner in (None, key):
            async with engine.begin() as connection:
                await connection.execute(add, {"user": user, "key": owner})
            with pytest.raises(DBAPIError, match="uq_attachments"):
                async with engine.begin() as connection:
                    await connection.execute(add, {"user": user, "key": owner})
    finally:
        await engine.dispose()
