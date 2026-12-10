"""Migration 0079 adds `admin_designated` to `institution_event_kind`.

**An operator kind, under the history's existing checks.** Once the value is committed, a row
of that kind is accepted with its operator and evidence and refused without them
(`operator_attributed`), exactly as a lapse or a renewal is — the migration changes no
constraint, so this is what proves the value landed on the right side of them. The rollback
leaves the value in place, as 0047's does, and keeps the rows.

Against a database of its own, staged at 0077, for the reason `test_migrations.py` gives: a
downgrade drops what every other test depends on. In separate transactions, because Postgres
refuses a new enum value inside the transaction that added it.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import Connection, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.eulen.data.test_migrations import _run, unmigrated_url

__all__ = ["unmigrated_url"]  # the fixture this module requests

_LABELS = "SELECT enumlabel FROM pg_enum WHERE enumtypid = 'institution_event_kind'::regtype"


def _institution(connection: Connection) -> uuid.UUID:
    """An institution row as revision 0079 holds one, written by hand for the reason
    `_old_schema_user` gives."""
    identifier = uuid.uuid4()
    connection.execute(
        text(
            "INSERT INTO institutions "
            "(id, name, tier, billing_interval, seat_count, discount, status) "
            "VALUES (:id, 'University of Jordan', 'plus', 'year', 10, 0.10, 'active')"
        ),
        {"id": identifier},
    )
    return identifier


def _designation(connection: Connection, institution_id: uuid.UUID, *, actor: str | None) -> None:
    connection.execute(
        text(
            "INSERT INTO institution_events "
            "(id, institution_id, kind, from_status, to_status, actor, evidence, at) "
            "VALUES (:id, :institution_id, 'admin_designated', 'active', 'active', "
            ":actor, 'Order form ORD-0001', now())"
        ),
        {"id": uuid.uuid4(), "institution_id": institution_id, "actor": actor},
    )


async def test_the_value_is_an_operator_kind_and_the_rollback_keeps_it(
    unmigrated_url: str,
) -> None:
    engine = create_async_engine(unmigrated_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0077")
            before = set((await connection.execute(text(_LABELS))).scalars())
            await connection.run_sync(_run, "0079")

        async with engine.begin() as connection:
            after = set((await connection.execute(text(_LABELS))).scalars())
            institution_id = await connection.run_sync(_institution)
            await connection.run_sync(_designation, institution_id, actor="ops@aimware.test")

        with pytest.raises(IntegrityError, match="operator_attributed"):
            async with engine.begin() as connection:
                await connection.run_sync(_designation, institution_id, actor=None)

        async with engine.begin() as connection:
            await connection.run_sync(_run, "0077", downgrade=True)
            kept = set((await connection.execute(text(_LABELS))).scalars())
            rows = (
                await connection.execute(
                    text("SELECT count(*) FROM institution_events WHERE kind = 'admin_designated'")
                )
            ).scalar_one()
    finally:
        await engine.dispose()

    assert "admin_designated" not in before
    assert after == before | {"admin_designated"}
    assert "admin_designated" in kept
    assert rows == 1
