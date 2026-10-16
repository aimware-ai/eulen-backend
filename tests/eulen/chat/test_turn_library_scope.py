"""A turn scoped to Library items is refused at submission when it names any the student cannot
use (§10.6), instead of being accepted and answered ungrounded.

The refusal is one typed error for every reason — nonexistent, another student's, deleted, not
cleared — so it cannot be used to learn whose an identifier is, and nothing is stored.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import select

from eulen.accounts.errors import ErrorCode
from eulen.accounts.models import User
from eulen.chat.models import TurnRequest
from eulen.data.engine import Database
from eulen.knowledge import corpus
from eulen.knowledge.models import DocumentKind
from eulen.workspace.models import LibraryItem, LibraryItemKind
from tests.conftest import bearer
from tests.eulen.chat.conftest import answering, install
from tests.eulen.chat.test_turn_queue import TOKEN, _thread, student

__all__ = ["student"]  # the fixture this module requests

pytestmark = pytest.mark.usefixtures("api_app")


async def _upload(database: Database, owner: uuid.UUID, *, cleared: bool = True) -> uuid.UUID:
    """An upload and its Library item (the item has its document's id)."""
    async with database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.USER_UPLOAD,
            title="Notes",
            language="en",
            licence_cleared_at=datetime.now(UTC) if cleared else None,
            owner_user_id=owner,
        )
        session.add(
            LibraryItem(
                id=document.id,
                user_id=owner,
                kind=LibraryItemKind.UPLOAD,
                title="Notes",
            )
        )
        return document.id


async def _post(api: httpx2.AsyncClient, thread_id: str, *ids: uuid.UUID) -> httpx2.Response:
    body: dict[str, Any] = {
        "content": "Summarise this",
        "scope": {"kind": "library_item", "ids": [str(item) for item in ids]},
    }
    return await api.post(f"/v1/threads/{thread_id}/messages", json=body, headers=bearer(TOKEN))


async def test_a_scope_naming_the_students_own_item_is_accepted(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    runtime = install(api_app, answering())
    mine = await _upload(runtime.database, uuid.UUID(student))
    thread_id = await _thread(api)

    response = await _post(api, thread_id, mine)

    assert response.status_code == status.HTTP_200_OK


async def test_unreadable_items_are_refused_with_one_typed_error_and_nothing_is_stored(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    runtime = install(api_app, answering())
    async with runtime.database.session() as session:
        stranger = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(stranger)
        await session.flush()
        stranger_id = stranger.id
    theirs = await _upload(runtime.database, stranger_id)
    uncleared = await _upload(runtime.database, uuid.UUID(student), cleared=False)
    mine = await _upload(runtime.database, uuid.UUID(student))
    thread_id = await _thread(api)

    bodies = []
    for unreadable in (theirs, uncleared, uuid.uuid4()):
        response = await _post(api, thread_id, mine, unreadable)

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        error = response.json()["error"]
        assert error["code"] == ErrorCode.SCOPE_UNAVAILABLE.value
        # Only the client's own value is echoed, and only the unreadable one of the two.
        assert error["details"] == {"ids": [str(unreadable)]}
        bodies.append({key: value for key, value in error.items() if key != "details"})

    # Whatever the reason, the error says the same thing.
    assert bodies[0] == bodies[1] == bodies[2]
    async with runtime.database.session() as session:
        assert (await session.execute(select(TurnRequest))).first() is None
