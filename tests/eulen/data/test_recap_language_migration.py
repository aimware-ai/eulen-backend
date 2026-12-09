"""Migration 0077 adds `recaps.language`, null for every recap it finds.

**Nothing is guessed.** The language a stored summary was phrased in was never recorded, and the
account's language today is not evidence of it, so a recap written at 0076 reads `null` at 0077 —
even for an account whose language is Arabic now — while a recap written after it carries the
language it names, in the `user_language` type. The rollback must drop the column and keep the
recaps.

Against a database of its own, staged at 0076, for the reason `test_migrations.py` gives: a
downgrade drops what every other test depends on.
"""

from __future__ import annotations

import uuid
from datetime import date

from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.eulen.data.test_migrations import _columns, _old_schema_user, _run, unmigrated_url

__all__ = ["unmigrated_url"]  # the fixture this module requests


def _recap(connection: Connection, user_id: uuid.UUID, week_start: date) -> uuid.UUID:
    """A recap row as any revision writes one, naming no language."""
    identifier = uuid.uuid4()
    connection.execute(
        text(
            "INSERT INTO recaps (id, user_id, week_start, facts, summary) "
            "VALUES (:id, :user_id, :week_start, '{}'::jsonb, 'A week.')"
        ),
        {"id": identifier, "user_id": user_id, "week_start": week_start},
    )
    return identifier


async def test_existing_recaps_read_null_and_the_rollback_keeps_them(unmigrated_url: str) -> None:
    """A recap written at 0076 reads `language = null` at 0077 whatever its account's language;
    a recap written at 0077 stores `ar`; downgrading to 0076 removes the column and nothing else."""
    engine = create_async_engine(unmigrated_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0076")
            account = await connection.run_sync(_old_schema_user)
            await connection.execute(
                text("UPDATE users SET preferred_language = 'ar' WHERE id = :id"),
                {"id": account.id},
            )
            existing = await connection.run_sync(_recap, account.id, date(2026, 11, 30))
            assert "language" not in await connection.run_sync(_columns, "recaps")

            await connection.run_sync(_run, "0077")
            upgraded = (
                await connection.execute(
                    text("SELECT language FROM recaps WHERE id = :id"), {"id": existing}
                )
            ).scalar_one()
            later = await connection.run_sync(_recap, account.id, date(2026, 12, 7))
            await connection.execute(
                text("UPDATE recaps SET language = 'ar' WHERE id = :id"), {"id": later}
            )
            column = (
                await connection.execute(
                    text(
                        "SELECT is_nullable, udt_name FROM information_schema.columns "
                        "WHERE table_name = 'recaps' AND column_name = 'language'"
                    )
                )
            ).one()
            stored = (
                await connection.execute(
                    text("SELECT language::text FROM recaps WHERE id = :id"), {"id": later}
                )
            ).scalar_one()

            await connection.run_sync(_run, "0076", downgrade=True)
            columns_after = await connection.run_sync(_columns, "recaps")
            kept = (await connection.execute(text("SELECT count(*) FROM recaps"))).scalar_one()
    finally:
        await engine.dispose()

    assert upgraded is None
    assert tuple(column) == ("YES", "user_language")
    assert stored == "ar"
    assert "language" not in columns_after
    assert kept == 2
