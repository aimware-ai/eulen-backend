"""`GET /v1/citations/{citation_id}/source`: the student's own file a verified citation quotes
(§6.2, §21.2).

**A born-digital upload's citation had nowhere to open.** No page is rendered for one — the
student's own file is what a highlight is drawn over (`knowledge/ingestion/upload.py`) — so
`/page` is `not_found` for it, and a client could show the quote and nothing else. This route
names the file instead: which of the viewer's own Library uploads or attachments the citation
quotes, and where in it the passage is. Never a URL — the file is read through its own route,
after that route's ownership check — and never another student's file.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import httpx2
import pytest
from fastapi import status
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.agent.models import GroupRole, StudyGroup, StudyGroupMember
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.chat.models import Message, MessageCitation, MessageRole, Thread
from eulen.data.objects import StoragePrefix, content_addressed_key
from eulen.knowledge.models import CorpusChunk, CorpusDocument, DocumentKind
from eulen.workspace.models import LibraryIngestStatus, LibraryItem, LibraryItemKind
from eulen.workspace.runtime import WorkspaceRuntime
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import signed_in_fresh

TOKEN = "source-student"
OTHER = "source-stranger"

BBOX = {"top": 0.25, "left": 0.125, "width": 0.5, "height": 0.0625}
QUOTE = "Ribosomes translate messenger RNA"

pytestmark = pytest.mark.usefixtures("api_app")


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    return await signed_in_fresh(api, identity, TOKEN)


@pytest.fixture
async def stranger(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    return await signed_in_fresh(api, identity, OTHER)


def _digest() -> str:
    return uuid.uuid4().hex * 2


async def _library_upload(
    session: AsyncSession,
    owner: uuid.UUID,
    *,
    title: str = "cell-biology.pdf",
    mime: str = "application/pdf",
) -> uuid.UUID:
    """A ready Library upload and the corpus document it was ingested into, one id for both."""
    digest = _digest()
    item = LibraryItem(
        user_id=owner,
        kind=LibraryItemKind.UPLOAD,
        title=title,
        tags=[],
        mime=mime,
        bytes=10,
        sha256=digest,
        storage_key=content_addressed_key(StoragePrefix.ATTACHMENT, digest),
        ingest_status=LibraryIngestStatus.READY,
    )
    session.add(item)
    await session.flush()
    await _document(session, item.id, owner=owner)
    return item.id


async def _attachment(
    session: AsyncSession, owner: uuid.UUID, *, status: IngestStatus = IngestStatus.READY
) -> uuid.UUID:
    """An attachment and the corpus document it was ingested into, one id for both."""
    digest = _digest()
    attachment = Attachment(
        owner_user_id=owner,
        filename="lecture.pdf",
        storage_key=content_addressed_key(StoragePrefix.ATTACHMENT, digest),
        mime="application/pdf",
        bytes=10,
        sha256=digest,
        ingest_status=status,
    )
    session.add(attachment)
    await session.flush()
    await _document(session, attachment.id, owner=owner)
    return attachment.id


async def _document(
    session: AsyncSession,
    document_id: uuid.UUID | None = None,
    *,
    owner: uuid.UUID | None,
    kind: DocumentKind = DocumentKind.USER_UPLOAD,
) -> uuid.UUID:
    document = CorpusDocument(
        id=document_id or uuid.uuid4(),
        kind=kind,
        title="Cell biology",
        language="en",
        owner_user_id=owner,
        born_digital=True,
        licence_cleared_at=datetime.now(UTC),
    )
    session.add(document)
    await session.flush()
    return document.id


async def _cited(
    session: AsyncSession,
    *,
    thread_owner: uuid.UUID,
    document_id: uuid.UUID,
    verified: bool = True,
    shared_into: uuid.UUID | None = None,
) -> uuid.UUID:
    """A released answer in `thread_owner`'s thread citing page 3 of `document_id`."""
    chunk = CorpusChunk(
        document_id=document_id,
        text="Ribosomes translate messenger RNA into protein.",
        token_count=8,
        order_index=0,
        page=3,
        bbox=BBOX,
    )
    session.add(chunk)
    thread = Thread(user_id=thread_owner, title="A thread", shared_thread_id=shared_into)
    session.add(thread)
    await session.flush()
    identifier = uuid.uuid4()
    session.add(
        Message(
            id=identifier,
            thread_id=thread.id,
            role=MessageRole.ASSISTANT,
            content="Ribosomes translate mRNA.",
            branch_root_id=identifier,
            sequence=0,
        )
    )
    await session.flush()
    citation = MessageCitation(
        message_id=identifier,
        chunk_id=chunk.id,
        quote=QUOTE,
        char_start=0,
        char_end=len(QUOTE),
        page=3,
        verified=verified,
    )
    session.add(citation)
    await session.flush()
    return citation.id


async def _source(
    api: httpx2.AsyncClient, citation: uuid.UUID, token: str = TOKEN
) -> httpx2.Response:
    return await api.get(f"/v1/citations/{citation}/source", headers=bearer(token))


async def test_a_citation_of_the_students_own_library_upload_names_the_item(
    api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
) -> None:
    async with workspace.database.session() as session:
        item = await _library_upload(session, student)
        citation = await _cited(session, thread_owner=student, document_id=item)

    response = await _source(api, citation)

    assert response.status_code == status.HTTP_200_OK, response.text
    assert response.json() == {
        "kind": "library_item",
        "id": str(item),
        "mime": "application/pdf",
        "page": 3,
        "bbox": BBOX,
        "starts_at_seconds": None,
        "quote": QUOTE,
        "char_start": 0,
        "char_end": len(QUOTE),
    }


async def test_a_citation_of_the_students_own_attachment_names_the_attachment(
    api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
) -> None:
    async with workspace.database.session() as session:
        attachment = await _attachment(session, student)
        citation = await _cited(session, thread_owner=student, document_id=attachment)

    response = await _source(api, citation)

    assert response.status_code == status.HTTP_200_OK, response.text
    body = response.json()
    assert (body["kind"], body["id"], body["mime"], body["page"], body["bbox"]) == (
        "attachment",
        str(attachment),
        "application/pdf",
        3,
        BBOX,
    )


async def test_a_citation_of_the_students_own_image_upload_names_its_type(
    api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
) -> None:
    """The type is what tells a client a picture from a PDF it can open at a page, without a
    second read of the item."""
    async with workspace.database.session() as session:
        item = await _library_upload(session, student, title="whiteboard.png", mime="image/png")
        citation = await _cited(session, thread_owner=student, document_id=item)

    response = await _source(api, citation)

    assert response.status_code == status.HTTP_200_OK, response.text
    body = response.json()
    assert (body["kind"], body["id"], body["mime"]) == ("library_item", str(item), "image/png")


async def test_a_removed_library_item_is_not_found_and_its_restoration_brings_it_back(
    api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
) -> None:
    """Removal through the Library's own route, which hides the item and its document."""
    async with workspace.database.session() as session:
        item = await _library_upload(session, student)
        citation = await _cited(session, thread_owner=student, document_id=item)

    removed = await api.delete(f"/v1/library/items/{item}", headers=bearer(TOKEN))
    assert removed.status_code == status.HTTP_204_NO_CONTENT, removed.text
    assert (await _source(api, citation)).status_code == status.HTTP_404_NOT_FOUND

    restored = await api.post(f"/v1/library/items/{item}/restore", headers=bearer(TOKEN))
    assert restored.status_code == status.HTTP_200_OK, restored.text
    assert (await _source(api, citation)).status_code == status.HTTP_200_OK


async def test_another_participants_file_in_a_shared_thread_is_not_found(
    api: httpx2.AsyncClient,
    workspace: WorkspaceRuntime,
    student: uuid.UUID,
    stranger: uuid.UUID,
) -> None:
    """The group saw the quoted span, not the file (§16.5.1): the thread is the viewer's own and
    shared into a group, and the answer quotes a member's attachment."""
    async with workspace.database.session() as session:
        group = StudyGroup(owner_user_id=student, name="Cell biology")
        session.add(group)
        await session.flush()
        session.add(
            StudyGroupMember(group_id=group.id, user_id=stranger, role=GroupRole.CONTRIBUTOR)
        )
        theirs = await _attachment(session, stranger)
        citation = await _cited(
            session, thread_owner=student, document_id=theirs, shared_into=group.id
        )

    response = await _source(api, citation)

    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_a_viewer_who_cannot_read_the_answer_is_not_told_of_their_own_file(
    api: httpx2.AsyncClient,
    workspace: WorkspaceRuntime,
    student: uuid.UUID,
    stranger: uuid.UUID,
) -> None:
    """The file is the asker's, the answer is not: the thread is the gate, not the file."""
    async with workspace.database.session() as session:
        theirs = await _attachment(session, stranger)
        citation = await _cited(session, thread_owner=student, document_id=theirs)

    response = await _source(api, citation, OTHER)

    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.parametrize(
    "case",
    [
        "unverified",
        "book",
        "owned_document_with_no_file",
        "pinned_passage",
        "attachment_not_ready",
        "deleted_answer",
        "unknown_citation",
    ],
)
async def test_a_citation_that_names_no_file_of_the_viewers_is_not_found(
    api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID, case: str
) -> None:
    """One answer for every reason, so a prober learns nothing from which they got (§21.2)."""
    async with workspace.database.session() as session:
        if case == "book":
            document = await _document(session, owner=None, kind=DocumentKind.BOOK)
        elif case == "owned_document_with_no_file":
            document = await _document(session, owner=student)
        elif case == "pinned_passage":
            document = await _document(session, owner=student)
            session.add(
                LibraryItem(
                    id=document,
                    user_id=student,
                    kind=LibraryItemKind.PINNED_PASSAGE,
                    title="Cell biology",
                    tags=[],
                )
            )
            await session.flush()
        elif case == "attachment_not_ready":
            document = await _attachment(session, student, status=IngestStatus.PROCESSING)
        else:
            document = await _library_upload(session, student)
        citation = await _cited(
            session,
            thread_owner=student,
            document_id=document,
            verified=case != "unverified",
        )
        if case == "deleted_answer":
            cited = await session.get(MessageCitation, citation)
            assert cited is not None
            message = await session.get(Message, cited.message_id)
            assert message is not None
            message.deleted_at = datetime.now(UTC)
    target = uuid.uuid4() if case == "unknown_citation" else citation

    response = await _source(api, target)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["error"]["code"] == "not_found"


async def test_the_route_needs_a_principal(api: httpx2.AsyncClient) -> None:
    response = await api.get(f"/v1/citations/{uuid.uuid4()}/source")

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
