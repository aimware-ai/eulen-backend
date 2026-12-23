"""Migration 0103 lets a card set be shared with a study group (§16.5.2).

**Going down ends the sharing and nothing else**: the set stays its owner's, and the group's history
keeps that something was shared, under a kind the older application reads as unknown.

Against a database of its own, staged at its parent, for the reason `test_migrations.py` gives.
"""

from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.eulen.data.test_migrations import _columns, _old_schema_user, _run, unmigrated_url

__all__ = ["unmigrated_url"]  # the fixture this module requests


async def test_a_deleted_set_ends_its_share_and_the_rollback_keeps_the_set_and_the_history(
    unmigrated_url: str,
) -> None:
    engine = create_async_engine(unmigrated_url)
    group, gone, kept = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0102")
            user = await connection.run_sync(_old_schema_user)
            await connection.execute(
                text("INSERT INTO study_groups (id, name, owner_user_id) VALUES (:id, 'G', :user)"),
                {"id": group, "user": user.id},
            )
            for card_set in (gone, kept):
                await connection.execute(
                    text(
                        "INSERT INTO card_sets (id, user_id, title, kind, created_by) "
                        "VALUES (:id, :user, 'Waves', 'flashcards', 'user')"
                    ),
                    {"id": card_set, "user": user.id},
                )
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0103")
        async with engine.begin() as connection:
            for card_set in (gone, kept):
                await connection.execute(
                    text(
                        "INSERT INTO study_group_card_sets (group_id, card_set_id, shared_by) "
                        "VALUES (:group, :card_set, :user)"
                    ),
                    {"group": group, "card_set": card_set, "user": user.id},
                )
            await connection.execute(
                text(
                    "INSERT INTO study_group_events (id, group_id, kind, actor_user_id, "
                    "card_set_id) VALUES (:id, :group, 'card_set_shared', :user, :card_set)"
                ),
                {"id": uuid.uuid4(), "group": group, "user": user.id, "card_set": gone},
            )
            await connection.execute(text("DELETE FROM card_sets WHERE id = :id"), {"id": gone})
            shared = (
                await connection.execute(text("SELECT card_set_id FROM study_group_card_sets"))
            ).scalars()
            left = list(shared)
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0102", downgrade=True)
            sets = list((await connection.execute(text("SELECT id FROM card_sets"))).scalars())
            kinds = list(
                (
                    await connection.execute(text("SELECT kind::text FROM study_group_events"))
                ).scalars()
            )
            columns = await connection.run_sync(_columns, "study_group_events")
    finally:
        await engine.dispose()

    assert left == [kept]
    assert sets == [kept]
    assert kinds == ["card_set_shared"]
    assert "card_set_id" not in columns
