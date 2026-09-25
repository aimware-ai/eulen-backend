"""§16.2's Writer service: validated content, verified citations, append-only
revisions, and a revert that adds rather than deletes (§32.54).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.knowledge import corpus as corpus_service
from eulen.knowledge.models import DocumentKind
from eulen.workspace import writer, writer_content
from eulen.workspace.models import EditorKind, RevisionOrigin
from tests.eulen.workspace.test_writer_content import DIAGRAM_BOUND

pytestmark = pytest.mark.usefixtures("database")

DOC_CONTENT = {"blocks": [{"type": "paragraph", "runs": [{"text": "Hello, world."}]}]}


async def _user(session: AsyncSession) -> User:
    user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
    session.add(user)
    await session.flush()
    return user


async def test_creating_a_document_writes_its_first_revision(session: AsyncSession) -> None:
    user = await _user(session)

    document = await writer.create_document(
        session,
        user.id,
        kind=EditorKind.DOC,
        title="Essay draft",
        content=DOC_CONTENT,
        diagram_max_characters=DIAGRAM_BOUND,
    )

    revisions = await writer.list_revisions(session, user.id, document.id)
    assert len(revisions) == 1
    assert revisions[0].origin is RevisionOrigin.USER


async def test_invalid_content_is_refused(session: AsyncSession) -> None:
    user = await _user(session)
    with pytest.raises(writer_content.ContentValidationError):
        await writer.create_document(
            session,
            user.id,
            kind=EditorKind.DOC,
            title="Bad",
            content={"sheets": []},
            diagram_max_characters=DIAGRAM_BOUND,
        )


async def test_a_true_citation_is_accepted_and_recorded(session: AsyncSession) -> None:
    user = await _user(session)
    document_row = await corpus_service.add_document(
        session,
        kind=DocumentKind.BOOK,
        title="Source",
        language="en",
        licence_cleared_at=datetime.now(UTC),
    )
    chunk = await corpus_service.add_chunk(
        session,
        document_row,
        body="The mitochondria is the powerhouse of the cell.",
        order_index=0,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    content = {
        "blocks": [
            {
                "type": "paragraph",
                "runs": [
                    {
                        "text": "The mitochondria is the powerhouse of the cell.",
                        "citation": {
                            "chunk_id": str(chunk.id),
                            "quote": "The mitochondria is the powerhouse of the cell.",
                        },
                    }
                ],
            }
        ]
    }

    document = await writer.create_document(
        session,
        user.id,
        kind=EditorKind.DOC,
        title="Biology notes",
        content=content,
        diagram_max_characters=DIAGRAM_BOUND,
    )

    assert document.id is not None


async def test_a_fabricated_citation_is_refused(session: AsyncSession) -> None:
    user = await _user(session)
    document_row = await corpus_service.add_document(
        session,
        kind=DocumentKind.BOOK,
        title="Source",
        language="en",
        licence_cleared_at=datetime.now(UTC),
    )
    chunk = await corpus_service.add_chunk(
        session,
        document_row,
        body="The mitochondria is the powerhouse of the cell.",
        order_index=0,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    content = {
        "blocks": [
            {
                "type": "paragraph",
                "runs": [
                    {
                        "text": "The moon is made of cheese.",
                        "citation": {
                            "chunk_id": str(chunk.id),
                            "quote": "The moon is made of cheese.",
                        },
                    }
                ],
            }
        ]
    }

    with pytest.raises(writer.CitationVerificationError):
        await writer.create_document(
            session,
            user.id,
            kind=EditorKind.DOC,
            title="Biology notes",
            content=content,
            diagram_max_characters=DIAGRAM_BOUND,
        )


async def test_revert_adds_a_new_revision_rather_than_deleting_history(
    session: AsyncSession,
) -> None:
    user = await _user(session)
    document = await writer.create_document(
        session,
        user.id,
        kind=EditorKind.DOC,
        title="Essay",
        content=DOC_CONTENT,
        diagram_max_characters=DIAGRAM_BOUND,
    )
    first_revision_id = (await writer.list_revisions(session, user.id, document.id))[0].id

    updated_content = {"blocks": [{"type": "paragraph", "runs": [{"text": "Edited text."}]}]}
    await writer.update_document(
        session,
        user.id,
        document.id,
        content=updated_content,
        diagram_max_characters=DIAGRAM_BOUND,
    )

    reverted = await writer.revert_to(
        session, user.id, document.id, first_revision_id, diagram_max_characters=DIAGRAM_BOUND
    )

    assert reverted.content == DOC_CONTENT
    revisions = await writer.list_revisions(session, user.id, document.id)
    assert len(revisions) == 3  # create, update, revert — nothing removed


async def test_deleting_a_document_hides_it_from_listing(session: AsyncSession) -> None:
    user = await _user(session)
    document = await writer.create_document(
        session,
        user.id,
        kind=EditorKind.DOC,
        title="Essay",
        content=DOC_CONTENT,
        diagram_max_characters=DIAGRAM_BOUND,
    )

    await writer.delete_document(session, user.id, document.id)

    listed = await writer.list_documents(session, user.id)
    assert document.id not in {item.id for item in listed}
