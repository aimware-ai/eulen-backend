"""A turn scoped to Library items or attachments is refused at submission when it names any the
student cannot use (§10.6), instead of being accepted and answered ungrounded.

The refusal is one typed error for every reason — nonexistent, another student's, deleted, not
cleared — so it cannot be used to learn whose an identifier is, and nothing is stored.

An edit or a regeneration is asked from the same sources as the message it stands beside (§7.3):
the original's scope is carried, checked again exactly as a send's is, and refused the same way
when something it named can no longer be used. Nothing is dropped from it silently.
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
from eulen.chat.attachments import IngestStatus
from eulen.chat.models import TurnRequest, TurnRequestKind
from eulen.data.engine import Database
from eulen.knowledge import corpus
from eulen.knowledge.models import CorpusDocument, DocumentKind
from eulen.workspace.models import LibraryItem, LibraryItemKind
from tests.conftest import bearer
from tests.eulen.chat.conftest import answering, install
from tests.eulen.chat.test_turn_attachments import _file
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


async def _post(
    api: httpx2.AsyncClient,
    thread_id: str,
    *ids: uuid.UUID,
    kind: str = "library_item",
    attachments: tuple[uuid.UUID, ...] = (),
) -> httpx2.Response:
    body: dict[str, Any] = {
        "content": "Summarise this",
        "scope": {"kind": kind, "ids": [str(item) for item in ids]},
    }
    if attachments:
        body["attachment_ids"] = [str(attachment) for attachment in attachments]
    return await api.post(f"/v1/threads/{thread_id}/messages", json=body, headers=bearer(TOKEN))


async def _stranger(database: Database) -> uuid.UUID:
    async with database.session() as session:
        stranger = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(stranger)
        await session.flush()
        return stranger.id


async def _asked(api: httpx2.AsyncClient, thread_id: str) -> str:
    """The id of the student message on the thread's active path."""
    read = await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))
    assert read.status_code == status.HTTP_200_OK, read.text
    asked: str = next(
        message["id"] for message in read.json()["messages"] if message["role"] == "user"
    )
    return asked


async def _edit(api: httpx2.AsyncClient, message_id: str) -> httpx2.Response:
    return await api.patch(
        f"/v1/messages/{message_id}",
        json={"content": "Summarise it briefly"},
        headers=bearer(TOKEN),
    )


async def _regenerate(api: httpx2.AsyncClient, message_id: str) -> httpx2.Response:
    return await api.post(f"/v1/messages/{message_id}/regenerate", headers=bearer(TOKEN))


async def _scope_of(database: Database, kind: TurnRequestKind) -> dict[str, Any] | None:
    async with database.session() as session:
        stored: dict[str, Any] | None = (
            await session.execute(select(TurnRequest.scope).where(TurnRequest.kind == kind))
        ).scalar_one()
    return stored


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


@pytest.mark.parametrize("again", [_edit, _regenerate], ids=["edit", "regenerate"])
async def test_an_edit_or_a_regeneration_is_asked_from_the_originals_sources(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str, again: Any
) -> None:
    runtime = install(api_app, answering())
    first = await _upload(runtime.database, uuid.UUID(student))
    second = await _upload(runtime.database, uuid.UUID(student))
    thread_id = await _thread(api)
    assert (await _post(api, thread_id, first, second)).status_code == status.HTTP_200_OK

    response = await again(api, await _asked(api, thread_id))

    assert response.status_code == status.HTTP_200_OK, response.text
    kind = TurnRequestKind.EDIT if again is _edit else TurnRequestKind.REGENERATE
    assert await _scope_of(runtime.database, kind) == {
        "kind": "library_item",
        "ids": [str(first), str(second)],
    }


@pytest.mark.parametrize("again", [_edit, _regenerate], ids=["edit", "regenerate"])
async def test_an_unscoped_message_is_edited_or_regenerated_unscoped(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str, again: Any
) -> None:
    runtime = install(api_app, answering())
    thread_id = await _thread(api)
    sent = await api.post(
        f"/v1/threads/{thread_id}/messages", json={"content": "Hello"}, headers=bearer(TOKEN)
    )
    assert sent.status_code == status.HTTP_200_OK

    response = await again(api, await _asked(api, thread_id))

    assert response.status_code == status.HTTP_200_OK, response.text
    kind = TurnRequestKind.EDIT if again is _edit else TurnRequestKind.REGENERATE
    assert await _scope_of(runtime.database, kind) is None


@pytest.mark.parametrize("again", [_edit, _regenerate], ids=["edit", "regenerate"])
async def test_a_carried_scope_is_checked_again_and_refused_whole(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str, again: Any
) -> None:
    """An item the student could use when they asked, and can no longer, refuses the edit with
    the error a send gets — never an edit quietly answered from fewer sources."""
    runtime = install(api_app, answering())
    kept = await _upload(runtime.database, uuid.UUID(student))
    withdrawn = await _upload(runtime.database, uuid.UUID(student))
    thread_id = await _thread(api)
    assert (await _post(api, thread_id, kept, withdrawn)).status_code == status.HTTP_200_OK
    async with runtime.database.session() as session:
        document = await session.get(CorpusDocument, withdrawn)
        assert document is not None
        document.licence_cleared_at = None

    response = await again(api, await _asked(api, thread_id))

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    error = response.json()["error"]
    assert error["code"] == ErrorCode.SCOPE_UNAVAILABLE.value
    assert error["details"] == {"ids": [str(withdrawn)]}
    async with runtime.database.session() as session:
        kinds = (await session.execute(select(TurnRequest.kind))).scalars().all()
    assert kinds == [TurnRequestKind.SEND]


async def test_a_scope_naming_another_students_or_no_attachment_is_refused(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    runtime = install(api_app, answering())
    mine = await _file(runtime.database, uuid.UUID(student), IngestStatus.READY)
    theirs = await _file(runtime.database, await _stranger(runtime.database), IngestStatus.READY)
    thread_id = await _thread(api)

    for unusable in (theirs, uuid.uuid4()):
        response = await _post(api, thread_id, mine, unusable, kind="attachment")

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        error = response.json()["error"]
        assert error["code"] == ErrorCode.SCOPE_UNAVAILABLE.value
        assert error["details"] == {"ids": [str(unusable)]}
    async with runtime.database.session() as session:
        assert (await session.execute(select(TurnRequest))).first() is None


async def test_a_scope_naming_the_students_own_attachments_is_accepted(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """Accepted wherever the student can use the file: one this thread already carries, one this
    message carries, and one of theirs from elsewhere — the reader's "ask about this passage"
    opens a new conversation scoped to the file it shows."""
    runtime = install(api_app, answering())
    earlier = await _file(runtime.database, uuid.UUID(student), IngestStatus.READY)
    elsewhere = await _file(runtime.database, uuid.UUID(student), IngestStatus.READY)
    thread_id = await _thread(api)
    carried = await _post(api, thread_id, earlier, kind="attachment", attachments=(earlier,))
    assert carried.status_code == status.HTTP_200_OK, carried.text

    in_thread = await _post(api, thread_id, earlier, kind="attachment")
    other = await _post(api, await _thread(api), elsewhere, kind="attachment")

    assert in_thread.status_code == status.HTTP_200_OK, in_thread.text
    assert other.status_code == status.HTTP_200_OK, other.text
