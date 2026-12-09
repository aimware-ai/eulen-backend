"""Migration 0075 schedules cards, scopes attempts and records a generated set's source (§16.3).

**The backfill is the decision.** An attempt stored before `scope` existed was either a pass
through the whole set or a retake, and `retake_of_attempt_id` already says which: at 0075 the
first reads `set` and the second `retake`. Nothing else is backfilled — no schedule is invented
for a card reviewed before scheduling began. The rollback drops what 0075 added and keeps every
set, card and attempt.

Against a database of its own, staged at 0074, for the reason `test_migrations.py` gives: a
downgrade drops what every other test depends on.
"""

from __future__ import annotations

import uuid

from sqlalchemy import Connection, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.eulen.data.test_migrations import (
    _columns,
    _old_schema_user,
    _run,
    _tables,
    _types,
    unmigrated_url,
)

__all__ = ["unmigrated_url"]  # the fixture this module requests


def _stage(connection: Connection) -> dict[str, uuid.UUID]:
    """A set with one card, a pass through it, and a retake of that pass, at 0074."""
    user = _old_schema_user(connection)
    ids = {name: uuid.uuid4() for name in ("set", "card", "pass", "retake")}
    connection.execute(
        text(
            "INSERT INTO card_sets (id, user_id, title, kind, created_by)"
            " VALUES (:id, :user_id, 'Cells', 'flashcards', 'user')"
        ),
        {"id": ids["set"], "user_id": user.id},
    )
    connection.execute(
        text(
            "INSERT INTO cards (id, card_set_id, order_index, kind, prompt, answer)"
            " VALUES (:id, :set_id, 0, 'flashcard', 'Mitosis?', 'Two nuclei.')"
        ),
        {"id": ids["card"], "set_id": ids["set"]},
    )
    for attempt, retake_of in (("pass", None), ("retake", ids["pass"])):
        connection.execute(
            text(
                "INSERT INTO card_set_attempts"
                " (id, user_id, card_set_id, score, total, retake_of_attempt_id)"
                " VALUES (:id, :user_id, :set_id, 0, 1, :retake_of)"
            ),
            {"id": ids[attempt], "user_id": user.id, "set_id": ids["set"], "retake_of": retake_of},
        )
        connection.execute(
            text(
                "INSERT INTO card_attempts (id, attempt_id, card_id, correct)"
                " VALUES (:id, :attempt_id, :card_id, false)"
            ),
            {"id": uuid.uuid4(), "attempt_id": ids[attempt], "card_id": ids["card"]},
        )
    return ids


async def test_existing_attempts_are_scoped_and_the_rollback_keeps_them(
    unmigrated_url: str,
) -> None:
    engine = create_async_engine(unmigrated_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0074")
            ids = await connection.run_sync(_stage)

            await connection.run_sync(_run, "0075")
            scopes = dict(
                (await connection.execute(text("SELECT id, scope::text FROM card_set_attempts")))
                .tuples()
                .all()
            )
            attempt_flags = (
                (
                    await connection.execute(
                        text("SELECT DISTINCT confident, self_graded FROM card_attempts")
                    )
                )
                .tuples()
                .all()
            )
            source = (
                await connection.execute(
                    text("SELECT source_kind, source_id, source_thread_id FROM card_sets")
                )
            ).one()
            schedules = (
                await connection.execute(text("SELECT count(*) FROM card_schedules"))
            ).scalar_one()
            # A thread on any source but an answer is refused.
            refused = True
            try:
                async with connection.begin_nested():
                    await connection.execute(
                        text(
                            "UPDATE card_sets SET source_kind = 'document', source_id = :id,"
                            " source_thread_id = :id"
                        ),
                        {"id": uuid.uuid4()},
                    )
                refused = False
            except IntegrityError:
                pass

            await connection.run_sync(_run, "0074", downgrade=True)
            tables = await connection.run_sync(_tables)
            types = await connection.run_sync(_types)
            attempt_columns = await connection.run_sync(_columns, "card_set_attempts")
            set_columns = await connection.run_sync(_columns, "card_sets")
            kept = (
                await connection.execute(
                    text(
                        "SELECT (SELECT count(*) FROM card_sets), (SELECT count(*) FROM cards),"
                        " (SELECT count(*) FROM card_set_attempts),"
                        " (SELECT count(*) FROM card_attempts)"
                    )
                )
            ).one()

            await connection.run_sync(_run, "0075")
            again = await connection.run_sync(_tables)
    finally:
        await engine.dispose()

    assert scopes == {ids["pass"]: "set", ids["retake"]: "retake"}
    assert attempt_flags == [(None, False)]
    assert tuple(source) == (None, None, None)
    assert schedules == 0
    assert refused
    assert "card_schedules" not in tables
    assert not {"card_schedule_state", "card_attempt_scope", "card_set_source_kind"} & types
    assert not {"scope", "idempotency_key"} & attempt_columns
    assert not {"source_kind", "source_id", "source_thread_id"} & set_columns
    assert tuple(kept) == (1, 1, 2, 2)
    assert "card_schedules" in again
