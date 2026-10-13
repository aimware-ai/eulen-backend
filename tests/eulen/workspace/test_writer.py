"""§16.2's Writer service: validated content, verified citations, append-only
revisions, and a revert that adds rather than deletes (§32.54).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.knowledge import corpus as corpus_service
from eulen.knowledge import lifecycle
from eulen.knowledge.models import CorpusDocument, DocumentKind
from eulen.workspace import writer, writer_content
from eulen.workspace.models import DocumentCitation, EditorKind, RevisionOrigin
from tests.eulen.workspace.test_writer_content import DIAGRAM_BOUND

pytestmark = pytest.mark.usefixtures("database")

DOC_CONTENT = {"blocks": [{"type": "paragraph", "runs": [{"text": "Hello, world."}]}]}

CONTENT_BOUND = 2_000_000
"""`document_content_max_bytes`'s default, which every write path passes."""


async def _user(session: AsyncSession) -> User:
    user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
    session.add(user)
    await session.flush()
    return user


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
    first_revision_id = (await writer.list_revisions(session, user.id, document.id))[0].id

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
        session,
        user.id,
        document.id,
        first_revision_id,
        diagram_max_characters=DIAGRAM_BOUND,
    )

    # Content is stored normalised, so the assertion is on what the student wrote.
    assert reverted.content["blocks"][0]["runs"][0]["text"] == "Hello, world."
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
        max_content_bytes=CONTENT_BOUND,
    )

    await writer.delete_document(session, user.id, document.id)

    listed = await writer.list_documents(session, user.id)
    assert document.id not in {item.id for item in listed}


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
    with the pointer the schema nulls (migration 0024) rather than the revert failing."""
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
    first_revision_id = (await writer.list_revisions(session, user_id, document_id))[0].id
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
    latest = (await writer.list_revisions(session, user_id, document_id))[0]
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
    latest = (await writer.list_revisions(session, user_id, document_id))[0]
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
    first = (await writer.list_revisions(session, user.id, document.id))[0]
    await writer.update_document(
        session,
        user.id,
        document.id,
        content=_content("Changed sentence."),
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )
    second = (await writer.list_revisions(session, user.id, document.id))[0]

    inspected = await writer.get_revision(session, user.id, document.id, first.id)
    assert inspected.content["blocks"][0]["runs"][0]["text"] == "Original sentence."

    text = await writer.diff(session, user.id, document.id, second.id, first.id)
    assert "-Original sentence." in text
    assert "+Changed sentence." in text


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

    revisions = await writer.list_revisions(session, user.id, document.id)
    assert len(revisions) == 101  # the creation plus every one of the hundred edits
    # Newest first, by the document's own counter rather than by a shared transaction instant.
    assert [revision.sequence for revision in revisions] == list(range(101, 0, -1))
    assert revisions[0].content["blocks"][0]["runs"][0]["text"] == "100"
    assert revisions[-1].content["blocks"][0]["runs"][0]["text"] == "0"
