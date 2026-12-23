"""Migration 0091 adds `users.university_unlisted` (§32.24, founder decision of 2026-12-22).

**Every account it finds has not said it.** An account from before the column reads `false`, so
setup asks for its university exactly as before. **It is held alone**: the check refuses it beside
a university or for anyone but a student or a lecturer. The rollback drops the column and keeps the
accounts.

Against a database of its own, staged at 0090, for the reason `test_migrations.py` gives: a
downgrade drops what every other test depends on.
"""

from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from tests.eulen.data.test_migrations import _columns, _old_schema_user, _run, unmigrated_url

__all__ = ["unmigrated_url"]  # the fixture this module requests


async def _refused(connection: AsyncConnection, statement: str, user: uuid.UUID) -> bool:
    """Whether the database refuses `statement` for `user`, leaving the transaction usable."""
    nested = await connection.begin_nested()
    try:
        await connection.execute(text(statement), {"id": user})
    except IntegrityError:
        await nested.rollback()
        return True
    await nested.rollback()
    return False


async def test_existing_accounts_have_not_said_it_and_it_is_held_alone(
    unmigrated_url: str,
) -> None:
    """An account written at 0090 reads `false` at 0091; a student or lecturer may hold it, a
    researcher, an account with no role and one holding a university may not; downgrading to 0090
    removes the column and nothing else."""
    engine = create_async_engine(unmigrated_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0090")
            existing = await connection.run_sync(_old_schema_user)
            university = uuid.uuid4()
            await connection.execute(
                text(
                    "INSERT INTO universities (id, match_key, canonical_name_en, curated) "
                    "VALUES (:id, 'northfield university', 'Northfield University', true)"
                ),
                {"id": university},
            )

            await connection.run_sync(_run, "0091")
            upgraded = (
                await connection.execute(
                    text("SELECT university_unlisted FROM users WHERE id = :id"),
                    {"id": existing.id},
                )
            ).scalar_one()
            held_by = {
                role: not await _refused(
                    connection,
                    f"UPDATE users SET role = {role}, university_unlisted = true WHERE id = :id",
                    existing.id,
                )
                for role in ("'student'", "'lecturer'", "'researcher'", "NULL")
            }
            beside_a_university = await _refused(
                connection,
                "UPDATE users SET role = 'student', university_unlisted = true, "
                f"university_id = '{university}' WHERE id = :id",
                existing.id,
            )

            await connection.run_sync(_run, "0090", downgrade=True)
            columns_after = await connection.run_sync(_columns, "users")
            kept = (await connection.execute(text("SELECT count(*) FROM users"))).scalar_one()
    finally:
        await engine.dispose()

    assert upgraded is False
    assert held_by == {"'student'": True, "'lecturer'": True, "'researcher'": False, "NULL": False}
    assert beside_a_university is True
    assert "university_unlisted" not in columns_after
    assert kept == 1
