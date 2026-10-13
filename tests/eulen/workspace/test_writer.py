"""§16.2's Writer service: validated content, verified citations, append-only
revisions, and a revert that adds rather than deletes (§32.54).
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.knowledge import corpus as corpus_service
from eulen.knowledge import lifecycle
from eulen.knowledge.models import DocumentKind
from eulen.workspace import writer, writer_content
from eulen.workspace.models import Document, DocumentCitation, EditorKind, RevisionOrigin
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
    assert document.id not in {item.id for item in listed.items}


# ------------------------------------------------------------ citations: every block ---

QUOTE = "The mitochondria is the powerhouse of the cell."
_UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")


async def _chunk(
    session: AsyncSession, *, owner: User | None = None, cleared: bool = True
) -> tuple[uuid.UUID, uuid.UUID]:
    """A chunk of the corpus's own book, or of one student's private upload: `(document, chunk)`."""
    row = await corpus_service.add_document(
        session,
        kind=DocumentKind.USER_UPLOAD if owner is not None else DocumentKind.BOOK,
        title="Source",
        language="en",
        licence_cleared_at=datetime.now(UTC) if cleared else None,
        owner_user_id=owner.id if owner is not None else None,
    )
    chunk = await corpus_service.add_chunk(
        session,
        row,
        body=QUOTE,
        order_index=0,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    return row.id, chunk.id


def _list_with(chunk_id: uuid.UUID, quote: str) -> dict[str, Any]:
    cited = {"text": quote, "citation": {"chunk_id": str(chunk_id), "quote": quote}}
    return {"blocks": [{"type": "bullet_list", "items": [[cited]]}]}


async def _create(session: AsyncSession, user: User, content: dict[str, Any]) -> Document:
    return await writer.create_document(
        session,
        user.id,
        kind=EditorKind.DOC,
        title="Notes",
        content=content,
        diagram_max_characters=DIAGRAM_BOUND,
    )


async def test_a_fabricated_citation_in_a_list_item_is_refused(session: AsyncSession) -> None:
    user = await _user(session)
    _, chunk_id = await _chunk(session)

    with pytest.raises(writer.CitationVerificationError):
        await _create(session, user, _list_with(chunk_id, "The moon is made of cheese."))


async def test_a_true_citation_in_a_list_item_is_accepted_and_recorded(
    session: AsyncSession,
) -> None:
    user = await _user(session)
    _, chunk_id = await _chunk(session)

    document = await _create(session, user, _list_with(chunk_id, QUOTE))

    recorded = await session.execute(
        select(DocumentCitation).where(DocumentCitation.document_id == document.id)
    )
    assert [row.chunk_id for row in recorded.scalars()] == [chunk_id]


async def test_another_students_private_chunk_cannot_be_cited(session: AsyncSession) -> None:
    """The refusal reads the same as for a chunk that does not exist, so the check cannot be
    used to learn whether someone's private upload contains a phrase."""
    user, other = await _user(session), await _user(session)
    _, private_chunk = await _chunk(session, owner=other)

    with pytest.raises(writer.CitationVerificationError) as private:
        await _create(session, user, _list_with(private_chunk, QUOTE))
    with pytest.raises(writer.CitationVerificationError) as missing:
        await _create(session, user, _list_with(uuid.uuid4(), QUOTE))

    assert _UUID.sub("X", str(private.value)) == _UUID.sub("X", str(missing.value))


async def test_a_chunk_of_an_unlicensed_document_cannot_be_cited(session: AsyncSession) -> None:
    user = await _user(session)
    _, chunk_id = await _chunk(session, cleared=False)

    with pytest.raises(writer.CitationVerificationError):
        await _create(session, user, _list_with(chunk_id, QUOTE))


async def test_a_verified_citation_survives_its_source_being_deleted(
    session: AsyncSession,
) -> None:
    """The student removed the source from their Library; the sentence they wrote from it is
    still theirs. Saving and reverting must not start failing because of it."""
    user = await _user(session)
    source_id, chunk_id = await _chunk(session, owner=user)
    document = await _create(session, user, _list_with(chunk_id, QUOTE))
    first = (await writer.list_revisions(session, user.id, document.id))[0]

    await lifecycle.purge(session, source_id)

    edited = _list_with(chunk_id, QUOTE)
    blocks = edited["blocks"]
    assert isinstance(blocks, list)
    blocks.append({"type": "paragraph", "runs": [{"text": "A new paragraph."}]})
    await writer.update_document(
        session, user.id, document.id, content=edited, diagram_max_characters=DIAGRAM_BOUND
    )
    reverted = await writer.revert_to(
        session, user.id, document.id, first.id, diagram_max_characters=DIAGRAM_BOUND
    )
    assert reverted.content == _list_with(chunk_id, QUOTE)


async def test_a_new_citation_to_a_deleted_source_is_still_refused(session: AsyncSession) -> None:
    user = await _user(session)
    source_id, chunk_id = await _chunk(session, owner=user)
    await lifecycle.purge(session, source_id)

    with pytest.raises(writer.CitationVerificationError):
        await _create(session, user, _list_with(chunk_id, QUOTE))


async def test_an_export_refuses_a_citation_nothing_ever_verified(session: AsyncSession) -> None:
    """Content stored before list items were checked can carry a citation with no record. It is
    verified now, and a fabricated one stops the export."""
    user = await _user(session)
    _, chunk_id = await _chunk(session)
    document = await _create(session, user, DOC_CONTENT)
    legacy = _list_with(chunk_id, "The moon is made of cheese.")
    document.content = legacy
    await session.flush()

    with pytest.raises(writer.CitationVerificationError):
        await writer.verify_exportable(
            session, user.id, document.id, writer_content.DocContent.model_validate(legacy)
        )


async def test_an_export_accepts_a_recorded_citation_whose_source_is_gone(
    session: AsyncSession,
) -> None:
    user = await _user(session)
    source_id, chunk_id = await _chunk(session, owner=user)
    content = _list_with(chunk_id, QUOTE)
    document = await _create(session, user, content)
    await lifecycle.purge(session, source_id)

    await writer.verify_exportable(
        session, user.id, document.id, writer_content.DocContent.model_validate(content)
    )


# ------------------------------------------------------------- spreadsheets stored earlier ---

_LEGACY_TAB = {
    "name": "Old/Name",
    "cells": {"A1": {"formula": 'HYPERLINK("http://x.example")'}},
}


def _sheet_with(*tabs: dict[str, Any]) -> dict[str, Any]:
    return {"sheets": list(tabs)}


async def _legacy_sheet(session: AsyncSession, user: User) -> Document:
    """A spreadsheet stored before the write gate's rules: its content is set directly, the way
    a row written by an earlier release is."""
    document = await writer.create_document(
        session,
        user.id,
        kind=EditorKind.SHEET,
        title="Old sheet",
        content=_sheet_with({"name": "Notes", "cells": {"A1": {"value": "hello"}}}),
        diagram_max_characters=DIAGRAM_BOUND,
    )
    document.content = _sheet_with(_LEGACY_TAB, {"name": "Notes", "cells": {"A1": {"value": "x"}}})
    await session.flush()
    return document


async def test_editing_one_tab_of_an_older_sheet_is_not_refused_over_another(
    session: AsyncSession,
) -> None:
    user = await _user(session)
    document = await _legacy_sheet(session, user)
    edited = _sheet_with(_LEGACY_TAB, {"name": "Notes", "cells": {"A1": {"value": "changed"}}})

    updated = await writer.update_document(
        session,
        user.id,
        document.id,
        content=edited,
        diagram_max_characters=DIAGRAM_BOUND,
    )

    assert updated.content == edited


async def test_a_tab_changed_in_an_older_sheet_meets_the_current_rules(
    session: AsyncSession,
) -> None:
    user = await _user(session)
    document = await _legacy_sheet(session, user)
    changed = {"name": "Old/Name", "cells": {"A1": {"formula": 'WEBSERVICE("http://y.example")'}}}

    with pytest.raises(writer_content.ContentValidationError):
        await writer.update_document(
            session,
            user.id,
            document.id,
            content=_sheet_with(changed, {"name": "Notes", "cells": {}}),
            diagram_max_characters=DIAGRAM_BOUND,
        )


async def test_an_older_sheet_revision_can_be_restored(session: AsyncSession) -> None:
    user = await _user(session)
    document = await _legacy_sheet(session, user)
    legacy = _sheet_with(_LEGACY_TAB)
    await writer.update_document(
        session,
        user.id,
        document.id,
        content=_sheet_with(_LEGACY_TAB, {"name": "Notes", "cells": {}}),
        diagram_max_characters=DIAGRAM_BOUND,
    )
    stored = (await writer.list_revisions(session, user.id, document.id))[0]  # newest first
    stored.content = legacy
    await session.flush()
    await writer.update_document(
        session,
        user.id,
        document.id,
        content=_sheet_with({"name": "Fresh", "cells": {}}),
        diagram_max_characters=DIAGRAM_BOUND,
    )

    restored = await writer.revert_to(
        session, user.id, document.id, stored.id, diagram_max_characters=DIAGRAM_BOUND
    )

    assert restored.content == legacy
