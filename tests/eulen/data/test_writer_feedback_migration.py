"""Migration 0100 (§16.2): a document's course, and the feedback kept on a document.

Every document a deployment holds keeps its content and reads as filed under no course, and a
rollback leaves each of them as it was.

Against a database of its own, staged at 0099, for the reason `test_migrations.py` gives.
"""

from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.eulen.data.test_migrations import _columns, _old_schema_user, _run, unmigrated_url

__all__ = ["unmigrated_url"]  # the fixture this module requests


async def test_documents_are_kept_through_the_upgrade_and_a_rollback(unmigrated_url: str) -> None:
    engine = create_async_engine(unmigrated_url)
    document = uuid.uuid4()
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "0099")
            user = await connection.run_sync(_old_schema_user)
            await connection.execute(
                text(
                    "INSERT INTO documents (id, user_id, kind, title, content)"
                    " VALUES (:id, :user, 'doc', 'Essay', '{\"blocks\": []}')"
                ),
                {"id": document, "user": user.id},
            )
            await connection.run_sync(_run, "0100")
            course = (
                await connection.execute(text("SELECT course_id FROM documents"))
            ).scalar_one()
            await connection.execute(
                text(
                    "INSERT INTO document_feedback (id, user_id, document_id, version)"
                    " VALUES (:id, :user, :document, 1)"
                ),
                {"id": uuid.uuid4(), "user": user.id, "document": document},
            )
            await connection.run_sync(_run, "0099", downgrade=True)
            kept = (await connection.execute(text("SELECT title FROM documents"))).scalar_one()
            columns = await connection.run_sync(_columns, "documents")
            table = (
                await connection.execute(text("SELECT to_regclass('document_feedback')"))
            ).scalar_one()
    finally:
        await engine.dispose()

    assert course is None
    assert kept == "Essay"
    assert "course_id" not in columns
    assert table is None
