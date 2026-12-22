"""Migration 0095 turns a Library item's one course into a list, and counts a day's card reviews
(§32.135).

**No filing is lost going up**: an item filed under a course keeps it, one filed nowhere holds an
empty list. **Going down keeps the first course** and drops a day that held only reviews, which the
older rule never counted.

Against a database of its own, staged at 0094, for the reason `test_migrations.py` gives.
"""

from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.eulen.data.test_migrations import _columns, _old_schema_user, _run, unmigrated_url

__all__ = ["unmigrated_url"]  # the fixture this module requests


async def test_a_filing_survives_both_ways_and_past_days_are_unchanged(unmigrated_url: str) -> None:
    engine = create_async_engine(unmigrated_url)
    first, second, filed, loose = (uuid.uuid4() for _ in range(4))
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0094")
            user = await connection.run_sync(_old_schema_user)
            university = uuid.uuid4()
            await connection.execute(
                text(
                    "INSERT INTO universities (id, match_key, canonical_name_en, curated) "
                    "VALUES (:id, 'northfield university', 'Northfield University', true)"
                ),
                {"id": university},
            )
            for number, course in enumerate((first, second)):
                await connection.execute(
                    text(
                        "INSERT INTO courses "
                        "(id, university_id, code, name_en, name_ar, match_key, search_key) "
                        "VALUES (:id, :university, :code, :code, :code, :code, :code)"
                    ),
                    {"id": course, "university": university, "code": f"C {number}"},
                )
            filings: tuple[tuple[uuid.UUID, uuid.UUID | None], ...] = (
                (filed, first),
                (loose, None),
            )
            for item, holds in filings:
                await connection.execute(
                    text(
                        "INSERT INTO library_items (id, user_id, kind, title, course_id) "
                        "VALUES (:id, :user, 'upload', 'Notes', :course)"
                    ),
                    {"id": item, "user": user.id, "course": holds},
                )
            await connection.execute(
                text(
                    "INSERT INTO daily_activity (user_id, local_day, turns) "
                    "VALUES (:user, '2026-12-20', 4)"
                ),
                {"user": user.id},
            )

            await connection.run_sync(_run, "0095")
            courses = dict(
                (await connection.execute(text("SELECT id, course_ids FROM library_items")))
                .tuples()
                .all()
            )
            past = (
                await connection.execute(text("SELECT turns, cards_reviewed FROM daily_activity"))
            ).one()
            columns = await connection.run_sync(_columns, "library_items")
            await connection.execute(
                text("UPDATE library_items SET course_ids = ARRAY[CAST(:a AS uuid), :b]"),
                {"a": second, "b": first},
            )
            await connection.execute(
                text(
                    "INSERT INTO daily_activity (user_id, local_day, cards_reviewed) "
                    "VALUES (:user, '2026-12-21', 9)"
                ),
                {"user": user.id},
            )

            await connection.run_sync(_run, "0094", downgrade=True)
            kept = set(
                (await connection.execute(text("SELECT course_id FROM library_items"))).scalars()
            )
            days = (await connection.execute(text("SELECT turns FROM daily_activity"))).scalars()
            turns = list(days)
    finally:
        await engine.dispose()

    assert courses == {filed: [first], loose: []}
    assert tuple(past) == (4, 0)
    assert "course_id" not in columns
    assert kept == {second}
    assert turns == [4]
