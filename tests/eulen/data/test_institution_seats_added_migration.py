"""Migration 0104 lets an institution's history record seats added and keys replaced (§19.6).

**Which rows may carry a count is the database's rule, not only the code's**, so it is asserted
against the constraint itself. Going down keeps every event and loses only the counts.

Against a database of its own, staged at its parent, for the reason `test_migrations.py` gives.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from tests.eulen.data.test_migrations import _columns, _run, unmigrated_url

__all__ = ["unmigrated_url"]  # the fixture this module requests


async def _event(
    connection: AsyncConnection,
    institution: uuid.UUID,
    kind: str,
    *,
    seats: int | None = None,
    discount: Decimal | None = None,
) -> None:
    await connection.execute(
        text(
            "INSERT INTO institution_events "
            "(id, institution_id, kind, from_status, to_status, actor, evidence, seats, "
            "discount, at) VALUES (:id, :institution, CAST(:kind AS institution_event_kind), "
            "'active', 'active', 'ops@aimware.test', 'Order form', :seats, :discount, now())"
        ),
        {
            "id": uuid.uuid4(),
            "institution": institution,
            "kind": kind,
            "seats": seats,
            "discount": discount,
        },
    )


async def test_only_an_event_that_issued_keys_carries_a_count_and_the_rollback_keeps_the_events(
    unmigrated_url: str,
) -> None:
    engine = create_async_engine(unmigrated_url)
    institution = uuid.uuid4()
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0103")
            await connection.execute(
                text(
                    "INSERT INTO institutions "
                    "(id, name, tier, billing_interval, seat_count, discount, status) "
                    "VALUES (:id, 'University of Jordan', 'plus', 'year', 10, 0.10, 'active')"
                ),
                {"id": institution},
            )
            await connection.run_sync(_run, "0104")

        async with engine.begin() as connection:
            await _event(
                connection, institution, "provisioned", seats=10, discount=Decimal("0.1000")
            )
            await _event(connection, institution, "seats_added", seats=5, discount=Decimal(0))
            await _event(connection, institution, "keys_replaced", seats=3)
            await _event(connection, institution, "renewed")

        for kind, seats, discount, constraint in (
            ("renewed", 5, None, "seats_only_where_keys_were_issued"),
            ("lapsed", 5, None, "seats_only_where_keys_were_issued"),
            ("seats_added", 0, None, "seats_only_where_keys_were_issued"),
            ("provisioned", None, Decimal("0.1"), "discount_is_of_seats"),
        ):
            with pytest.raises(IntegrityError, match=constraint):
                async with engine.begin() as connection:
                    await _event(connection, institution, kind, seats=seats, discount=discount)

        async with engine.begin() as connection:
            await connection.run_sync(_run, "0103", downgrade=True)
            columns = await connection.run_sync(_columns, "institution_events")
            kept = (
                await connection.execute(text("SELECT count(*) FROM institution_events"))
            ).scalar_one()
    finally:
        await engine.dispose()

    assert not {"seats", "discount"} & set(columns)
    assert kept == 4
