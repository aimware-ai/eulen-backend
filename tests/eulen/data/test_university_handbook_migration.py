"""Migration 0093 adds `universities.handbook` (§8.3.2). A university from before it holds none,
which reads as not published, and the rollback drops the column and keeps the universities.

Against a database of its own, staged at 0091, as `test_university_unlisted_migration.py`.
"""

from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.eulen.data.test_migrations import _columns, _run, unmigrated_url

__all__ = ["unmigrated_url"]  # the fixture this module requests


async def test_a_university_from_before_holds_none_and_survives_the_rollback(
    unmigrated_url: str,
) -> None:
    engine = create_async_engine(unmigrated_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0092")
            await connection.execute(
                text(
                    "INSERT INTO universities (id, match_key, canonical_name_en, curated) "
                    "VALUES (:id, 'northfield university', 'Northfield University', true)"
                ),
                {"id": uuid.uuid4()},
            )
            await connection.run_sync(_run, "0093")
            held = (
                await connection.execute(text("SELECT handbook FROM universities"))
            ).scalar_one()
            await connection.run_sync(_run, "0092", downgrade=True)
            columns = await connection.run_sync(_columns, "universities")
            kept = (
                await connection.execute(text("SELECT count(*) FROM universities"))
            ).scalar_one()
    finally:
        await engine.dispose()

    assert held is None
    assert "handbook" not in columns
    assert kept == 1
