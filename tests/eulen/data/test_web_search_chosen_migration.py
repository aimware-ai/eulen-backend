"""Migration 0116 adds `users.web_search_chosen`: whether `web_search_enabled` is the person's own.

A stored `true` was always chosen, because the column defaults to `false`. A stored `false` was
chosen where the ledger has a web search of that person's: one is admitted only while the switch is
on, so they turned it on and later off. Any other `false` cannot be told from the default, and reads
as not chosen.

Against a database of its own, staged at 0115, for the reason `test_migrations.py` gives: a
downgrade drops what every other test depends on.
"""

from __future__ import annotations

import uuid

from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.eulen.data.test_migrations import _columns, _old_schema_user, _run, unmigrated_url

__all__ = ["unmigrated_url"]  # the fixture this module requests


def _set(connection: Connection, user: uuid.UUID, enabled: bool) -> None:
    """The switch as the release before writes it: it knows no other column."""
    connection.execute(
        text("UPDATE users SET web_search_enabled = :enabled WHERE id = :id"),
        {"enabled": enabled, "id": user},
    )


def _admit(connection: Connection, user: uuid.UUID, action: str, pool: str, status: str) -> None:
    connection.execute(
        text(
            "INSERT INTO credit_ledger (id, user_id, reservation_id, action, pool, status) "
            "VALUES (:id, :user, :reservation, CAST(:action AS credit_action), "
            "CAST(:pool AS credit_pool), CAST(:status AS credit_ledger_status))"
        ),
        {
            "id": uuid.uuid4(),
            "user": user,
            "reservation": uuid.uuid4(),
            "action": action,
            "pool": pool,
            "status": status,
        },
    )


def _stored(connection: Connection, user: uuid.UUID) -> tuple[bool, bool]:
    row = connection.execute(
        text("SELECT web_search_enabled, web_search_chosen FROM users WHERE id = :id"),
        {"id": user},
    ).one()
    return row[0], row[1]


async def test_who_searched_and_has_it_off_turned_it_off(unmigrated_url: str) -> None:
    engine = create_async_engine(unmigrated_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0115")
            charged, returned, never, still_on = [
                (await connection.run_sync(_old_schema_user)).id for _ in range(4)
            ]
            for _ in range(2):
                await connection.run_sync(
                    _admit, charged, "web_search_call", "web_search", "settled"
                )
            await connection.run_sync(_admit, returned, "web_search_call", "web_search", "released")
            await connection.run_sync(_admit, never, "attachment_processing", "general", "settled")
            await connection.run_sync(_admit, still_on, "web_search_call", "web_search", "settled")
            await connection.run_sync(_set, still_on, True)

            await connection.run_sync(_run, "0116")
            stored = [
                await connection.run_sync(_stored, user)
                for user in (charged, returned, never, still_on)
            ]
    finally:
        await engine.dispose()

    assert stored == [(False, True), (False, True), (False, False), (True, True)]


async def test_a_switch_that_is_on_was_chosen_and_one_that_is_off_may_not_have_been(
    unmigrated_url: str,
) -> None:
    engine = create_async_engine(unmigrated_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0115")
            on = (await connection.run_sync(_old_schema_user)).id
            off = (await connection.run_sync(_old_schema_user)).id
            await connection.run_sync(_set, on, True)

            await connection.run_sync(_run, "0116")
            upgraded = [await connection.run_sync(_stored, user) for user in (on, off)]

            # What the release before goes on doing beside the new column.
            joined = (await connection.run_sync(_old_schema_user)).id
            await connection.run_sync(_set, on, False)
            written_since = [await connection.run_sync(_stored, user) for user in (on, joined)]

            await connection.run_sync(_run, "0115", downgrade=True)
            columns_after = await connection.run_sync(_columns, "users")
            kept = (
                await connection.execute(text("SELECT web_search_enabled FROM users"))
            ).scalars()
            switches_after = list(kept)
    finally:
        await engine.dispose()

    assert upgraded == [(True, True), (False, False)]
    # Turned off by a person who had turned it on: a choice, whichever release wrote it.
    assert written_since == [(False, True), (False, False)]
    assert "web_search_chosen" not in columns_after
    assert switches_after == [False, False, False]
