"""Migration 0063 adds `users.reduce_motion`, off for every account it finds (founder decision D10).

**The default is the decision.** The founders decided Eulen's own "Reduce motion" is off by
default — off meaning "follow the device" — so an account created before the column existed must
read `false` the moment it does, through the server default, in the same statement, with no
backfill to forget. The rollback must drop the column and keep the accounts.

Against a database of its own, staged at 0062, for the reason `test_migrations.py` gives: a
downgrade drops what every other test depends on.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.eulen.data.test_migrations import _columns, _old_schema_user, _run, unmigrated_url

__all__ = ["unmigrated_url"]  # the fixture this module requests


async def test_existing_accounts_read_reduce_motion_off_and_the_rollback_keeps_them(
    unmigrated_url: str,
) -> None:
    """An account written at 0062 reads `reduce_motion = false` at 0063, a row inserted without
    naming the column is filled with `false` too, and downgrading to 0062 removes the column and
    nothing else."""
    engine = create_async_engine(unmigrated_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0062")
            existing = await connection.run_sync(_old_schema_user)
            assert "reduce_motion" not in await connection.run_sync(_columns, "users")

            await connection.run_sync(_run, "0063")
            upgraded = (
                await connection.execute(
                    text("SELECT reduce_motion FROM users WHERE id = :id"), {"id": existing.id}
                )
            ).scalar_one()
            later = await connection.run_sync(_old_schema_user)
            inserted_after = (
                await connection.execute(
                    text("SELECT reduce_motion FROM users WHERE id = :id"), {"id": later.id}
                )
            ).scalar_one()
            nullable = (
                await connection.execute(
                    text(
                        "SELECT is_nullable FROM information_schema.columns "
                        "WHERE table_name = 'users' AND column_name = 'reduce_motion'"
                    )
                )
            ).scalar_one()

            await connection.run_sync(_run, "0062", downgrade=True)
            columns_after = await connection.run_sync(_columns, "users")
            kept = (await connection.execute(text("SELECT count(*) FROM users"))).scalar_one()
    finally:
        await engine.dispose()

    assert upgraded is False
    assert inserted_after is False
    assert nullable == "NO"
    assert "reduce_motion" not in columns_after
    assert kept == 2
