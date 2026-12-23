"""Migration 0102 counts pages read, and keeps a reminder time per account (§32.142).

**Nothing changes for anybody it finds**: past days hold no pages and no account has a reminder.
**Going down drops a day only reading counted**, which the older rule never did, and the reminders
already sent, whose category the older application cannot read.

Against a database of its own, staged at its parent, for the reason `test_migrations.py` gives.
"""

from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.eulen.data.test_migrations import _columns, _old_schema_user, _run, unmigrated_url

__all__ = ["unmigrated_url"]  # the fixture this module requests


async def test_past_days_are_unchanged_and_the_rollback_keeps_what_the_older_rule_counted(
    unmigrated_url: str,
) -> None:
    engine = create_async_engine(unmigrated_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0101")
            user = await connection.run_sync(_old_schema_user)
            await connection.execute(
                text(
                    "INSERT INTO daily_activity (user_id, local_day, turns, cards_reviewed) "
                    "VALUES (:user, '2026-12-20', 4, 0), (:user, '2026-12-21', 0, 7)"
                ),
                {"user": user.id},
            )
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0102")
            past = set(
                (await connection.execute(text("SELECT pages_read FROM daily_activity"))).scalars()
            )
            reminder = await connection.scalar(text("SELECT study_reminder_time FROM users"))
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO daily_activity (user_id, local_day, pages_read) "
                    "VALUES (:user, '2026-12-22', 9)"
                ),
                {"user": user.id},
            )
            await connection.execute(
                text(
                    "INSERT INTO notifications (id, user_id, category, payload) VALUES "
                    "(:one, :user, 'study_reminder', '{}'), (:two, :user, 'billing', '{}')"
                ),
                {"one": uuid.uuid4(), "two": uuid.uuid4(), "user": user.id},
            )
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0101", downgrade=True)
            days = (
                await connection.execute(
                    text("SELECT turns, cards_reviewed FROM daily_activity ORDER BY local_day")
                )
            ).tuples()
            kept = [tuple(day) for day in days]
            categories = (
                await connection.execute(text("SELECT category::text FROM notifications"))
            ).scalars()
            left = list(categories)
            columns = await connection.run_sync(_columns, "users")
    finally:
        await engine.dispose()

    assert past == {0}
    assert reminder is None
    assert kept == [(4, 0), (0, 7)]
    assert left == ["billing"]
    assert "study_reminder_time" not in columns
