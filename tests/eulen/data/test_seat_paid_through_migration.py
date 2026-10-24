"""Migration 0050 gives every existing seat the term it was sold under (§19.6, §32.101).

**The one data-carrying step in the revision.** `institution_seats.paid_through` is `NOT
NULL`, so every seat provisioned before it has to receive a date in the same upgrade — and
the only reading the record supports is §19.6's annual subscription from the day the
institution was created. A backfill that read any other clock (`now()`, the seat's own
`created_at`) would hand a seat a term its contract never had, and that date is the one the
seat sweep now ends seats at. The rollback must drop the columns without touching the seats.

Against a database of its own, staged at 0047 with raw SQL, for the reason
`test_migrations.py` gives: a downgrade drops what every other test depends on.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.eulen.data.test_migrations import _columns, _run, unmigrated_url

__all__ = ["unmigrated_url"]  # the fixture this module requests


async def test_existing_seats_are_paid_through_a_year_from_their_institution(
    unmigrated_url: str,
) -> None:
    """Both seats of an institution created on a known instant come out paid through exactly
    one year later, with no notice raised; the rollback removes both columns and keeps both
    seats."""
    created = datetime(2026, 2, 28, 9, 30, tzinfo=UTC)
    institution, first, second = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    engine = create_async_engine(unmigrated_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0049")
            await connection.execute(
                text(
                    "INSERT INTO institutions (id, name, tier, billing_interval, seat_count, "
                    "discount, status, created_at) VALUES (:id, 'University of Jordan', 'mach', "
                    "'year', 2, 0, 'active', :created)"
                ),
                {"id": institution, "created": created},
            )
            for seat, key in ((first, "a" * 64), (second, "b" * 64)):
                await connection.execute(
                    text(
                        "INSERT INTO institution_seats (id, institution_id, activation_key_hash, "
                        "status) VALUES (:id, :institution, :key, 'available')"
                    ),
                    {"id": seat, "institution": institution, "key": key},
                )

            await connection.run_sync(_run, "0050")
            upgraded = (
                await connection.execute(
                    text(
                        "SELECT id, paid_through, notice_raised_for FROM institution_seats "
                        "ORDER BY id"
                    )
                )
            ).all()
            seat_columns_at_head = await connection.run_sync(_columns, "institution_seats")

            await connection.run_sync(_run, "0049", downgrade=True)
            seat_columns_after = await connection.run_sync(_columns, "institution_seats")
            kept = (
                await connection.execute(text("SELECT count(*) FROM institution_seats"))
            ).scalar_one()
    finally:
        await engine.dispose()

    expected = datetime(2027, 2, 28, 9, 30, tzinfo=UTC)
    assert {row.id for row in upgraded} == {first, second}
    assert all(row.paid_through == expected for row in upgraded)
    assert all(row.notice_raised_for is None for row in upgraded)
    assert {"paid_through", "notice_raised_for"} <= seat_columns_at_head
    assert {"paid_through", "notice_raised_for"}.isdisjoint(seat_columns_after)
    assert kept == 2
