"""`GET /v1/citations/{citation_id}/page`: the rendered page behind a verified citation (§6.2,
§10.3.1, §21.2).

**The page images were stored and could not be found.** Pages were written under a content
address that says nothing about which document or page they were, and the key was thrown away
— so "exactly where the claim came from" had a rectangle and nothing to draw it over, and for a
book (whose scan is never served to a student) there was no other way to see the page at all.
`corpus_page_images` is the address; this route is the one door, and it opens only through a
citation, never by page number: handing pages out by address would be handing out the book.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.ledger import Purpose
from eulen.chat.models import (
    Generation,
    GenerationStatus,
    Message,
    MessageCitation,
    MessageRole,
    Thread,
)
from eulen.data.engine import Database
from eulen.data.objects import StoragePrefix, content_addressed_key
from eulen.knowledge.models import CorpusChunk, CorpusDocument, CorpusPageImage, DocumentKind
from tests.conftest import StubIdentityProvider, bearer

TOKEN = "page-student"
OTHER = "page-stranger"

pytestmark = pytest.mark.usefixtures("api_app")


@pytest.fixture(autouse=True)
def with_storage(api_app: FastAPI, object_storage_environment: dict[str, str]) -> None:
    """The running application, pointed at the real private bucket: the `test` profile
    configures none, and a page is served as a presigned read of the object (a deployment with
    no storage answers `not_found`, there being nothing to sign)."""
    from dataclasses import replace

    from config import Environment, load_settings
    from eulen.chat.runtime import STATE_ATTRIBUTE, ChatRuntime
    from eulen.data.objects import ObjectStorage

    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    assert isinstance(runtime, ChatRuntime)
    storage = ObjectStorage(
        load_settings(Environment.TEST).model_copy(
            update={key.lower(): value for key, value in object_storage_environment.items()}
        )
    )
    setattr(api_app.state, STATE_ATTRIBUTE, replace(runtime, storage=storage))


@pytest.fixture
def database(api_app: FastAPI) -> Database:
    """The database the running application is using, so a test reads what it wrote."""
    from eulen.chat.runtime import STATE_ATTRIBUTE, ChatRuntime

    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    assert isinstance(runtime, ChatRuntime)
    return runtime.database


async def _signed_in(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, token: str
) -> uuid.UUID:
    identity.issue(token, subject=f"{token}-{uuid.uuid4().hex}")
    me = await api.get("/v1/me", headers=bearer(token))
    assert me.status_code == status.HTTP_200_OK, me.text
    return uuid.UUID(me.json()["id"])


async def _cited(
    session: AsyncSession,
    *,
    reader: uuid.UUID,
    document_owner: uuid.UUID | None,
    kind: DocumentKind,
    verified: bool = True,
    with_image: bool = True,
    page: int = 3,
) -> uuid.UUID:
    """A released answer in `reader`'s thread that cites one chunk of one document."""
    document = CorpusDocument(
        kind=kind,
        title="Cell biology",
        language="en",
        owner_user_id=document_owner,
        born_digital=True,
        licence_cleared_at=datetime.now(UTC) if kind is DocumentKind.BOOK else None,
    )
    session.add(document)
    await session.flush()
    chunk = CorpusChunk(
        document_id=document.id,
        text="Ribosomes translate messenger RNA.",
        token_count=8,
        order_index=0,
        page=page,
        bbox={"top": 0.05, "left": 0.1, "width": 0.6, "height": 0.015},
    )
    session.add(chunk)
    if with_image:
        session.add(
            CorpusPageImage(
                document_id=document.id,
                page=page,
                storage_key=content_addressed_key(StoragePrefix.PAGE_IMAGE, uuid.uuid4().hex * 2),
                width=1700,
                height=2200,
            )
        )
    thread = Thread(user_id=reader, title="A thread")
    session.add(thread)
    await session.flush()
    identifier = uuid.uuid4()
    message = Message(
        id=identifier,
        thread_id=thread.id,
        role=MessageRole.ASSISTANT,
        content="Ribosomes translate mRNA.",
        branch_root_id=identifier,
        sequence=0,
    )
    session.add(message)
    await session.flush()
    session.add(
        Generation(
            user_id=reader,
            message_id=message.id,
            status=GenerationStatus.COMPLETE,
            purpose=Purpose.CHAT,
            reasoning_effort="high",
        )
    )
    citation = MessageCitation(
        message_id=message.id,
        chunk_id=chunk.id,
        quote="Ribosomes translate messenger RNA",
        char_start=0,
        char_end=33,
        verified=verified,
    )
    session.add(citation)
    await session.flush()
    return citation.id


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    return await _signed_in(api, identity, TOKEN)


async def test_a_students_own_upload_page_is_served_through_its_citation(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    async with database.session() as session:
        citation = await _cited(
            session, reader=student, document_owner=student, kind=DocumentKind.USER_UPLOAD
        )

    response = await api.get(f"/v1/citations/{citation}/page", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_200_OK, response.text
    body = response.json()
    assert (body["page"], body["width"], body["height"]) == (3, 1700, 2200)
    assert "Signature" in body["url"] or "X-Amz-Signature" in body["url"]


async def test_a_books_page_is_served_only_through_a_citation_to_it(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The book's scan is never served (§10.3.1); the page behind a quotation from it is the
    one place a page of it leaves the system."""
    async with database.session() as session:
        citation = await _cited(
            session, reader=student, document_owner=None, kind=DocumentKind.BOOK
        )

    response = await api.get(f"/v1/citations/{citation}/page", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_200_OK, response.text


@pytest.mark.parametrize(
    "case",
    ["unverified", "no_image", "unknown_citation"],
)
async def test_a_citation_that_cannot_show_a_page_is_not_found(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID, case: str
) -> None:
    """One answer for all three, so a prober learns nothing from which they got (§21.2)."""
    async with database.session() as session:
        citation = await _cited(
            session,
            reader=student,
            document_owner=student,
            kind=DocumentKind.USER_UPLOAD,
            verified=case != "unverified",
            with_image=case != "no_image",
        )
    target = uuid.uuid4() if case == "unknown_citation" else citation

    response = await api.get(f"/v1/citations/{target}/page", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_an_answer_the_viewer_cannot_read_gives_up_no_page(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    student: uuid.UUID,
) -> None:
    async with database.session() as session:
        citation = await _cited(
            session, reader=student, document_owner=student, kind=DocumentKind.USER_UPLOAD
        )
    await _signed_in(api, identity, OTHER)

    response = await api.get(f"/v1/citations/{citation}/page", headers=bearer(OTHER))

    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_a_page_of_another_students_private_file_is_not_served_even_in_a_readable_answer(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    student: uuid.UUID,
) -> None:
    """A shared answer may quote a participant's private upload that the group saw a span of;
    the span is not the page."""
    stranger = await _signed_in(api, identity, OTHER)
    async with database.session() as session:
        citation = await _cited(
            session, reader=student, document_owner=stranger, kind=DocumentKind.USER_UPLOAD
        )

    response = await api.get(f"/v1/citations/{citation}/page", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_the_route_needs_a_principal(api: httpx2.AsyncClient) -> None:
    response = await api.get(f"/v1/citations/{uuid.uuid4()}/page")

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
