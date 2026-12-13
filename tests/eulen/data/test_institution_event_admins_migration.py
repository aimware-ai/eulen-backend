"""Migration 0084 lets an admin designation name the account it made the admin and the one it
replaced, and a provisioning the admin it set.

**Expand-only, and nothing invented.** The rows already there — a designation and a lapse, as
0083's schema holds them — come through with both columns null: the accounts a past designation
named were never recorded, so they are not filled in. From then on only a designation may name
either account and a provisioning only the admin it set (`admins_only_on_designation`), and a
reference clears itself when the account is removed. The rollback drops the columns and keeps every
row; the upgrade after it applies again.

Against a database of its own, staged at 0083, for the reason `test_migrations.py` gives: a
downgrade drops what every other test depends on.
"""

from __future__ import annotations

import uuid
from collections import Counter

import pytest
from sqlalchemy import Connection, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.eulen.data.test_migrations import _columns, _run, unmigrated_url

__all__ = ["unmigrated_url"]  # the fixture this module requests

_ADMIN_COLUMNS = {"admin_user_id", "previous_admin_user_id"}

_CHECKS = {
    "ck_institution_events_operator_attributed",
    "ck_institution_events_stripe_attributed",
    "ck_institution_events_admins_only_on_designation",
}
"""The table's checks at 0084, named as the model's naming convention names them."""

_CHECKS_AT_0083 = {
    "ck_institution_events_ck_institution_events_operator_attributed",
    "ck_institution_events_ck_institution_events_stripe_attributed",
}
"""What 0050 actually created: its full names, prefixed a second time by the convention."""


def _checks(connection: Connection) -> set[str]:
    rows = connection.execute(
        text(
            "SELECT conname FROM pg_constraint "
            "WHERE conrelid = 'institution_events'::regclass AND contype = 'c'"
        )
    )
    return {str(row[0]) for row in rows}


def _staged(connection: Connection) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """An institution with a designation and a lapse, and two accounts, as 0083 holds them —
    written by hand for the reason `_old_schema_user` gives."""
    institution_id, registrar, dean = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    for account, email in ((registrar, "registrar@ju.edu.jo"), (dean, "dean@ju.edu.jo")):
        connection.execute(
            text("INSERT INTO users (id, email) VALUES (:id, :email)"),
            {"id": account, "email": email},
        )
    connection.execute(
        text(
            "INSERT INTO institutions "
            "(id, name, tier, billing_interval, seat_count, discount, status, admin_user_id) "
            "VALUES (:id, 'University of Jordan', 'plus', 'year', 10, 0.10, 'lapsed', :admin)"
        ),
        {"id": institution_id, "admin": dean},
    )
    for kind, to_status in (("admin_designated", "active"), ("lapsed", "lapsed")):
        connection.execute(
            text(
                "INSERT INTO institution_events "
                "(id, institution_id, kind, from_status, to_status, actor, evidence, at) "
                "VALUES (:id, :institution_id, :kind, 'active', :to_status, "
                "'ops@aimware.test', 'Order form ORD-0001', now())"
            ),
            {
                "id": uuid.uuid4(),
                "institution_id": institution_id,
                "kind": kind,
                "to_status": to_status,
            },
        )
    return institution_id, registrar, dean


def _named(connection: Connection) -> list[tuple[str, uuid.UUID | None, uuid.UUID | None]]:
    rows = connection.execute(
        text("SELECT kind::text, admin_user_id, previous_admin_user_id FROM institution_events")
    )
    return [(str(row[0]), row[1], row[2]) for row in rows]


def _event(
    connection: Connection,
    institution_id: uuid.UUID,
    kind: str,
    *,
    admin: uuid.UUID | None,
    previous: uuid.UUID | None,
) -> None:
    connection.execute(
        text(
            "INSERT INTO institution_events "
            "(id, institution_id, kind, from_status, to_status, actor, evidence, "
            "admin_user_id, previous_admin_user_id, at) "
            "VALUES (:id, :institution_id, :kind, 'lapsed', 'lapsed', 'ops@aimware.test', "
            "'Order form ORD-0002', :admin, :previous, now())"
        ),
        {
            "id": uuid.uuid4(),
            "institution_id": institution_id,
            "kind": kind,
            "admin": admin,
            "previous": previous,
        },
    )


async def test_existing_rows_name_nobody_and_the_rollback_keeps_them(unmigrated_url: str) -> None:
    engine = create_async_engine(unmigrated_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0083")
            checks_before = await connection.run_sync(_checks)
            institution_id, registrar, dean = await connection.run_sync(_staged)
            await connection.run_sync(_run, "0084")
            columns = await connection.run_sync(_columns, "institution_events")
            checks = await connection.run_sync(_checks)
            backfilled = await connection.run_sync(_named)

        # A designation names both accounts; the reference to a removed account clears itself.
        async with engine.begin() as connection:
            await connection.run_sync(
                _event, institution_id, "admin_designated", admin=dean, previous=registrar
            )
            await connection.execute(text("DELETE FROM users WHERE id = :id"), {"id": registrar})
            after_removal = await connection.run_sync(_named)

        # A provisioning may name the admin it set, and nothing else.
        async with engine.begin() as connection:
            await connection.run_sync(
                _event, institution_id, "provisioned", admin=dean, previous=None
            )

        # Any other kind naming an account, or a provisioning naming a previous admin, is refused
        # by the database itself.
        for kind, admin, previous in (
            ("renewed", dean, None),
            ("renewed", None, dean),
            ("provisioned", None, dean),
            ("provisioned", dean, dean),
        ):
            with pytest.raises(IntegrityError, match="admins_only_on_designation"):
                async with engine.begin() as connection:
                    await connection.run_sync(
                        _event, institution_id, kind, admin=admin, previous=previous
                    )

        async with engine.begin() as connection:
            await connection.run_sync(_run, "0083", downgrade=True)
            rolled_back = await connection.run_sync(_columns, "institution_events")
            checks_rolled_back = await connection.run_sync(_checks)
            kept = (
                await connection.execute(text("SELECT count(*) FROM institution_events"))
            ).scalar_one()
            await connection.run_sync(_run, "0084")
            reapplied = await connection.run_sync(_columns, "institution_events")
            checks_reapplied = await connection.run_sync(_checks)
    finally:
        await engine.dispose()

    assert columns >= _ADMIN_COLUMNS
    assert Counter(backfilled) == Counter(
        [("admin_designated", None, None), ("lapsed", None, None)]
    )
    assert Counter(after_removal) == Counter(
        [("admin_designated", None, None), ("admin_designated", dean, None), ("lapsed", None, None)]
    )
    assert not _ADMIN_COLUMNS & rolled_back
    assert kept == 4
    assert reapplied >= _ADMIN_COLUMNS
    # 0084 also renames 0050's two double-prefixed checks, and its downgrade names them back.
    assert checks_before == _CHECKS_AT_0083
    assert checks == _CHECKS
    assert checks_rolled_back == _CHECKS_AT_0083
    assert checks_reapplied == _CHECKS
