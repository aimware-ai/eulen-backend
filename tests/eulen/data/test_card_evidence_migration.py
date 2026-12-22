"""Migration 0094 (§16.3): what each card rests on, the pages a set was made from, key-term sets.

**A page is held only beside the words found on it**, and a page range is both ends in order. The
rollback keeps every set and card: a set of key terms becomes the flashcards it is made of.

Against a database of its own, staged at 0093, for the reason `test_migrations.py` gives.
"""

from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from tests.eulen.data.test_migrations import _columns, _old_schema_user, _run, unmigrated_url

__all__ = ["unmigrated_url"]  # the fixture this module requests

ADDED = {
    "cards": {
        "explanation",
        "source_quote",
        "source_page",
        "source_title",
        "source_document_id",
    },
    "card_sets": {"source_first_page", "source_last_page"},
}


async def _refused(connection: AsyncConnection, statement: str) -> bool:
    nested = await connection.begin_nested()
    try:
        await connection.execute(text(statement))
    except IntegrityError:
        await nested.rollback()
        return True
    await nested.rollback()
    return False


async def test_evidence_is_held_whole_and_a_rollback_keeps_the_cards(unmigrated_url: str) -> None:
    engine = create_async_engine(unmigrated_url)
    set_id, card_id = uuid.uuid4(), uuid.uuid4()
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0093")
            user = await connection.run_sync(_old_schema_user)
            await connection.execute(
                text(
                    "INSERT INTO card_sets (id, user_id, title, kind, created_by)"
                    " VALUES (:id, :user, 'Cells', 'flashcards', 'generated')"
                ),
                {"id": set_id, "user": user.id},
            )
            await connection.execute(
                text(
                    "INSERT INTO cards (id, card_set_id, order_index, kind, prompt, answer)"
                    " VALUES (:id, :set_id, 0, 'flashcard', 'Q', 'A')"
                ),
                {"id": card_id, "set_id": set_id},
            )

        # The new label is usable only once the migration that added it has committed.
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0094")
        async with engine.begin() as connection:
            before = (
                await connection.execute(text("SELECT explanation, source_quote FROM cards"))
            ).one()
            page_alone = await _refused(connection, "UPDATE cards SET source_page = 4")
            beside_words = await _refused(
                connection, "UPDATE cards SET source_page = 4, source_quote = 'The cell'"
            )
            half_a_range = await _refused(connection, "UPDATE card_sets SET source_first_page = 4")
            backwards = await _refused(
                connection, "UPDATE card_sets SET source_first_page = 4, source_last_page = 3"
            )
            a_range = await _refused(
                connection, "UPDATE card_sets SET source_first_page = 3, source_last_page = 4"
            )
            await connection.execute(text("UPDATE card_sets SET kind = 'terms'"))

        async with engine.begin() as connection:
            await connection.run_sync(_run, "0093", downgrade=True)
            kind = (await connection.execute(text("SELECT kind::text FROM card_sets"))).scalar_one()
            kept = (await connection.execute(text("SELECT count(*) FROM cards"))).scalar_one()
            left = {
                table: added & set(await connection.run_sync(_columns, table))
                for table, added in ADDED.items()
            }
    finally:
        await engine.dispose()

    assert tuple(before) == (None, None)
    assert (page_alone, beside_words) == (True, False)
    assert (half_a_range, backwards, a_range) == (True, True, False)
    assert (kind, kept) == ("flashcards", 1)
    assert left == {"cards": set(), "card_sets": set()}
