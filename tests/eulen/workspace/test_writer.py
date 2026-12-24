"""§16.2's Writer service: validated content, verified citations, append-only
revisions, and a revert that adds rather than deletes (§32.54).
"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.data.engine import Database
from eulen.knowledge import corpus as corpus_service
from eulen.knowledge import lifecycle
from eulen.knowledge.models import CorpusDocument, DocumentKind
from eulen.workspace import writer, writer_content
from eulen.workspace.models import Document, DocumentCitation, EditorKind, RevisionOrigin
from tests.conftest import until_waiting_on_a_lock
from tests.eulen.workspace.test_writer_content import DIAGRAM_BOUND

pytestmark = pytest.mark.usefixtures("database")

DOC_CONTENT = {"blocks": [{"type": "paragraph", "runs": [{"text": "Hello, world."}]}]}

CONTENT_BOUND = 2_000_000
"""`document_content_max_bytes`'s default, which every write path passes."""


def _content(text: str) -> dict[str, object]:
    """A one-paragraph document's content, as the client sends it."""
    return {"blocks": [{"type": "paragraph", "runs": [{"text": text}]}]}


def _citing(quote: str, chunk_id: uuid.UUID) -> dict[str, object]:
    """A one-paragraph document citing `chunk_id` with `quote`, as the client sends it."""
    return {
        "blocks": [
            {
                "type": "paragraph",
                "runs": [{"text": quote, "citation": {"chunk_id": str(chunk_id), "quote": quote}}],
            }
        ]
    }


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
        max_content_bytes=CONTENT_BOUND,
    )

    revisions = [
        entry.revision
        for entry in (await writer.list_revisions(session, user.id, document.id)).items
    ]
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
            max_content_bytes=CONTENT_BOUND,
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
        max_content_bytes=CONTENT_BOUND,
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
            max_content_bytes=CONTENT_BOUND,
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
        max_content_bytes=CONTENT_BOUND,
    )
    first_revision_id = (
        (await writer.list_revisions(session, user.id, document.id)).items[0].revision.id
    )

    updated_content = {"blocks": [{"type": "paragraph", "runs": [{"text": "Edited text."}]}]}
    await writer.update_document(
        session,
        user.id,
        document.id,
        content=updated_content,
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )

    reverted = await writer.revert_to(
        session, user.id, document.id, first_revision_id, diagram_max_characters=DIAGRAM_BOUND
    )

    assert reverted.content == DOC_CONTENT
    revisions = [
        entry.revision
        for entry in (await writer.list_revisions(session, user.id, document.id)).items
    ]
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
        max_content_bytes=CONTENT_BOUND,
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
        max_content_bytes=CONTENT_BOUND,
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
    first = (await writer.list_revisions(session, user.id, document.id)).items[0].revision

    await lifecycle.purge(session, source_id)

    edited = _list_with(chunk_id, QUOTE)
    blocks = edited["blocks"]
    assert isinstance(blocks, list)
    blocks.append({"type": "paragraph", "runs": [{"text": "A new paragraph."}]})
    await writer.update_document(
        session,
        user.id,
        document.id,
        content=edited,
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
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
        max_content_bytes=CONTENT_BOUND,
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
        max_content_bytes=CONTENT_BOUND,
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
            max_content_bytes=CONTENT_BOUND,
        )


async def test_an_older_sheet_can_be_copied(session: AsyncSession) -> None:
    user = await _user(session)
    document = await _legacy_sheet(session, user)

    copy = await writer.copy_document(
        session,
        user.id,
        document.id,
        title="Copy",
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )

    assert copy.content == document.content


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
        max_content_bytes=CONTENT_BOUND,
    )
    stored = (
        (await writer.list_revisions(session, user.id, document.id)).items[0].revision
    )  # newest first
    stored.content = legacy
    await session.flush()
    await writer.update_document(
        session,
        user.id,
        document.id,
        content=_sheet_with({"name": "Fresh", "cells": {}}),
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )

    restored = await writer.revert_to(
        session, user.id, document.id, stored.id, diagram_max_characters=DIAGRAM_BOUND
    )

    assert restored.content == legacy


# ----------------------------------------------- revisions, versions and snapshots ---


async def test_a_citation_to_another_students_upload_is_refused(session: AsyncSession) -> None:
    """§32.21: a citation asserts a source the student can stand behind, so a chunk that is
    another student's own upload reads here as one that never existed."""
    owner = await _user(session)
    other_student = await _user(session)
    document_row = await corpus_service.add_document(
        session,
        kind=DocumentKind.USER_UPLOAD,
        title="The owner's private notes",
        language="en",
        licence_cleared_at=datetime.now(UTC),
        owner_user_id=owner.id,
    )
    chunk = await corpus_service.add_chunk(
        session,
        document_row,
        body="A private sentence about sorting.",
        order_index=0,
        english_configuration="english",
        arabic_configuration="arabic",
    )

    with pytest.raises(writer.CitationVerificationError):
        await writer.create_document(
            session,
            other_student.id,
            kind=EditorKind.DOC,
            title="Notes",
            content=_citing("A private sentence about sorting.", chunk.id),
            diagram_max_characters=DIAGRAM_BOUND,
            max_content_bytes=CONTENT_BOUND,
        )


async def test_reverting_after_the_cited_source_is_purged_restores_the_document(
    session: AsyncSession,
) -> None:
    """The student who deletes the source their document cited can still revert their own
    document: the revision was checked when it was written, and its citation keeps its quote
    with the pointer the schema nulls (migration 0029) rather than the revert failing."""
    user = await _user(session)
    document_row = await corpus_service.add_document(
        session,
        kind=DocumentKind.USER_UPLOAD,
        title="Source",
        language="en",
        licence_cleared_at=datetime.now(UTC),
        owner_user_id=user.id,
    )
    chunk = await corpus_service.add_chunk(
        session,
        document_row,
        body="The mitochondria is the powerhouse of the cell.",
        order_index=0,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    quote = "The mitochondria is the powerhouse of the cell."
    user_id, document_row_id = user.id, document_row.id
    chunk_uuid = chunk.id
    chunk_id = str(chunk_uuid)
    document = await writer.create_document(
        session,
        user_id,
        kind=EditorKind.DOC,
        title="Biology notes",
        content=_citing(quote, chunk.id),
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )
    document_id = document.id
    first_revision_id = (
        (await writer.list_revisions(session, user_id, document_id)).items[0].revision.id
    )
    await writer.update_document(
        session,
        user_id,
        document_id,
        content=DOC_CONTENT,
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )

    # The student removes the source. Erasure is the destructive act, and it is what this
    # test needs: the question is whether a revert survives the source's chunks going away.
    await lifecycle.purge(session, document_row_id)
    await session.execute(delete(CorpusDocument).where(CorpusDocument.id == document_row_id))
    await session.flush()
    # The revisions' citation rows are in this session's identity map and their `chunk_id` was
    # just nulled by the foreign key; expiring them makes the revert read the database's state
    # rather than the stale one. Every id it needs was captured above, so nothing expired is
    # read once IO is no longer allowed.
    session.expire_all()

    reverted = await writer.revert_to(
        session,
        user_id,
        document_id,
        first_revision_id,
        diagram_max_characters=DIAGRAM_BOUND,
    )

    assert reverted.content["blocks"][0]["runs"][0]["citation"]["chunk_id"] == chunk_id
    latest = (await writer.list_revisions(session, user_id, document_id)).items[0].revision
    rows = (
        (
            await session.execute(
                select(DocumentCitation).where(DocumentCitation.revision_id == latest.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert rows[0].quote == "The mitochondria is the powerhouse of the cell."
    # The pointer went with the source; the snapshot stayed, which is what a bibliography line
    # for a removed source is made of (§16.2).
    assert rows[0].chunk_id is None
    assert rows[0].source_chunk_id == chunk_uuid
    assert rows[0].source_title == "Source"


async def test_a_citation_to_a_chunk_that_never_existed_is_refused(
    session: AsyncSession,
) -> None:
    """A draft cannot cite something the corpus has never held: with no resolvable chunk and no
    history of this document having cited it, there is nothing to keep (§10.12, §16.2)."""
    user = await _user(session)

    with pytest.raises(writer.CitationVerificationError):
        await writer.create_document(
            session,
            user.id,
            kind=EditorKind.DOC,
            title="Notes",
            content=_citing("a claim nothing supports", uuid.uuid4()),
            diagram_max_characters=DIAGRAM_BOUND,
            max_content_bytes=CONTENT_BOUND,
        )


async def test_a_document_that_cited_a_deleted_source_stays_editable(
    session: AsyncSession,
) -> None:
    """Deleting a source must not make the student's own document uneditable (§16.2). The
    citation was verified when it was written, so an edit that keeps it is accepted with its
    snapshot rather than refused — which is what makes the deletion seamless."""
    user = await _user(session)
    document_row = await corpus_service.add_document(
        session,
        kind=DocumentKind.USER_UPLOAD,
        title="Source",
        language="en",
        licence_cleared_at=datetime.now(UTC),
        owner_user_id=user.id,
    )
    chunk = await corpus_service.add_chunk(
        session,
        document_row,
        body="A sentence worth keeping.",
        order_index=0,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    user_id, document_row_id, chunk_uuid = user.id, document_row.id, chunk.id
    document = await writer.create_document(
        session,
        user_id,
        kind=EditorKind.DOC,
        title="Notes",
        content=_citing("A sentence worth keeping.", chunk_uuid),
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )
    document_id = document.id

    await lifecycle.purge(session, document_row_id)
    await session.execute(delete(CorpusDocument).where(CorpusDocument.id == document_row_id))
    await session.flush()
    session.expire_all()

    edited = await writer.update_document(
        session,
        user_id,
        document_id,
        content={
            "blocks": [
                {
                    "type": "paragraph",
                    "runs": [
                        {
                            "text": "A sentence worth keeping.",
                            "citation": {
                                "chunk_id": str(chunk_uuid),
                                "quote": "A sentence worth keeping.",
                            },
                        }
                    ],
                },
                {"type": "paragraph", "runs": [{"text": "And a new line."}]},
            ]
        },
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )

    assert edited.version == 2
    latest = (await writer.list_revisions(session, user_id, document_id)).items[0].revision
    rows = (
        (
            await session.execute(
                select(DocumentCitation).where(DocumentCitation.revision_id == latest.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert rows[0].chunk_id is None
    assert rows[0].source_chunk_id == chunk_uuid
    assert rows[0].source_title == "Source"


async def test_a_fabricated_quote_in_a_list_item_is_refused(session: AsyncSession) -> None:
    """A list item carries runs exactly as a paragraph does, and the export numbers its
    citations — so the verification path has to see them too (§10.12, §16.2). Reading only
    paragraphs let a fabricated citation in a bullet reach a submitted document unchecked."""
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
        body="The real sentence.",
        order_index=0,
        english_configuration="english",
        arabic_configuration="arabic",
    )

    with pytest.raises(writer.CitationVerificationError):
        await writer.create_document(
            session,
            user.id,
            kind=EditorKind.DOC,
            title="Notes",
            content={
                "blocks": [
                    {
                        "type": "bullet_list",
                        "items": [
                            [
                                {
                                    "text": "A made-up claim.",
                                    "citation": {
                                        "chunk_id": str(chunk.id),
                                        "quote": "A made-up claim.",
                                    },
                                }
                            ]
                        ],
                    }
                ]
            },
            diagram_max_characters=DIAGRAM_BOUND,
            max_content_bytes=CONTENT_BOUND,
        )


async def test_a_revision_is_inspectable_and_diffable(session: AsyncSession) -> None:
    """§16.2: a client reads a revision's content and sees exactly what changed."""
    user = await _user(session)
    document = await writer.create_document(
        session,
        user.id,
        kind=EditorKind.DOC,
        title="Essay",
        content=_content("Original sentence."),
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )
    first = (await writer.list_revisions(session, user.id, document.id)).items[0].revision
    await writer.update_document(
        session,
        user.id,
        document.id,
        content=_content("Changed sentence."),
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )
    second = (await writer.list_revisions(session, user.id, document.id)).items[0].revision

    inspected = await writer.get_revision(session, user.id, document.id, first.id)
    assert inspected.revision.content["blocks"][0]["runs"][0]["text"] == "Original sentence."

    text = await writer.diff(session, user.id, document.id, second.id, first.id)
    assert text.splitlines() == [
        f"--- {first.id}",
        f"+++ {second.id}",
        "@@ -1 +1 @@",
        "-Original sentence.",
        "+Changed sentence.",
    ]


async def test_a_cell_changed_from_one_to_true_is_saved(session: AsyncSession) -> None:
    """They are different cells to a spreadsheet, and equal values to Python."""

    def holding(value: object) -> dict[str, object]:
        return {"sheets": [{"name": "Lab", "cells": {"A1": {"value": value}}}]}

    user = await _user(session)
    document = await writer.create_document(
        session,
        user.id,
        kind=EditorKind.SHEET,
        title="Results",
        content=holding(1),
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )

    updated = await writer.update_document(
        session,
        user.id,
        document.id,
        content=holding(True),
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )

    assert updated.content["sheets"][0]["cells"]["A1"]["value"] is True
    assert updated.version == 2


async def test_a_save_at_a_stale_version_is_refused(session: AsyncSession) -> None:
    """§16.2's optimistic concurrency: another device moved the document, so this save is a
    conflict the client recovers from, not a silent overwrite of what it wrote."""
    user = await _user(session)
    document = await writer.create_document(
        session,
        user.id,
        kind=EditorKind.DOC,
        title="Essay",
        content=DOC_CONTENT,
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )
    assert document.version == 1
    await writer.update_document(
        session,
        user.id,
        document.id,
        content=_content("First edit"),
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )

    with pytest.raises(writer.VersionConflictError):
        await writer.update_document(
            session,
            user.id,
            document.id,
            content=_content("Second edit"),
            diagram_max_characters=DIAGRAM_BOUND,
            max_content_bytes=CONTENT_BOUND,
            expected_version=1,
        )


async def test_two_saves_from_one_version_are_one_save_and_one_conflict(
    database: Database,
) -> None:
    """Two devices save at once, each from the version it loaded. The check holds only if the
    second save reads the version *after* the first commits: it waits on the document's row lock,
    and is then refused — rather than both passing the check on the same stale read and the
    second silently replacing the first."""
    async with database.session() as setup:
        user = await _user(setup)
        document = await writer.create_document(
            setup,
            user.id,
            kind=EditorKind.DOC,
            title="Essay",
            content=DOC_CONTENT,
            diagram_max_characters=DIAGRAM_BOUND,
            max_content_bytes=CONTENT_BOUND,
        )
        user_id, document_id = user.id, document.id

    async def save(session: AsyncSession, text: str) -> Document:
        return await writer.update_document(
            session,
            user_id,
            document_id,
            content=_content(text),
            diagram_max_characters=DIAGRAM_BOUND,
            max_content_bytes=CONTENT_BOUND,
            expected_version=1,
        )

    async with database.session() as laptop:
        await save(laptop, "From the laptop.")

        async def from_the_phone() -> None:
            async with database.session() as phone:
                await save(phone, "From the phone.")

        phone_save = asyncio.create_task(from_the_phone())
        await until_waiting_on_a_lock(database)
    # The laptop's transaction has committed; the phone's save now reads version 2.
    with pytest.raises(writer.VersionConflictError):
        await phone_save

    async with database.session() as check:
        stored = await writer.get_document(check, user_id, document_id)
        assert (stored.version, stored.content) == (2, _content("From the laptop."))


async def test_a_save_at_the_current_version_succeeds_and_bumps_it(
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
        max_content_bytes=CONTENT_BOUND,
    )

    updated = await writer.update_document(
        session,
        user.id,
        document.id,
        content=_content("First edit"),
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
        expected_version=document.version,
    )

    assert updated.version == 2


async def test_revisions_are_append_only_and_nothing_is_ever_pruned(
    session: AsyncSession,
) -> None:
    """§32.54: the history is append-only, so every accepted write is still there afterwards.

    There is no bound and no pruning: a document edited a hundred times keeps a hundred
    revisions, and "what did this look like an hour ago" is answerable for as long as the
    document exists."""
    user = await _user(session)
    document = await writer.create_document(
        session,
        user.id,
        kind=EditorKind.DOC,
        title="Essay",
        content=_content("0"),
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )
    for step in range(1, 101):
        await writer.update_document(
            session,
            user.id,
            document.id,
            content=_content(str(step)),
            diagram_max_characters=DIAGRAM_BOUND,
            max_content_bytes=CONTENT_BOUND,
        )

    # Paged: the history is unbounded, so it is read a page at a time, and the second page starts
    # exactly where the first ended.
    first = await writer.list_revisions(session, user.id, document.id, limit=100)
    assert first.next is not None
    rest = await writer.list_revisions(session, user.id, document.id, limit=100, cursor=first.next)
    assert rest.next is None
    revisions = [entry.revision for entry in (*first.items, *rest.items)]
    assert len(revisions) == 101  # the creation plus every one of the hundred edits
    # Newest first, by the document's own counter rather than by a shared transaction instant.
    assert [revision.sequence for revision in revisions] == list(range(101, 0, -1))
    assert revisions[0].content["blocks"][0]["runs"][0]["text"] == "100"
    assert revisions[-1].content["blocks"][0]["runs"][0]["text"] == "0"
