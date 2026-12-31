"""§16.1's Library lifecycle: removal hides, restoration revives, erasure destroys.

**Three different acts, and this file keeps them apart.** `remove_item` keeps every row so an
identical re-upload can restore the same ids and reconnect the citations pointing at them;
`restore_item` clears one column per row and rebuilds nothing; `erase_item` is the separate,
explicit act that genuinely deletes. Half of what is asserted here is therefore about what is
*kept*, because that is the property the whole design turns on — the other half is about what a
student and retrieval can and cannot see.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.errors import ApiError
from eulen.accounts.models import User
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.knowledge import corpus as corpus_service
from eulen.knowledge import ranking
from eulen.knowledge.ingestion.staging import staged_key
from eulen.knowledge.models import (
    EMBEDDING_DIMENSIONS,
    CorpusChunk,
    CorpusChunkEmbedding,
    CorpusDocument,
    DocumentKind,
)
from eulen.workspace import library, writer
from eulen.workspace.models import (
    DocumentCitation,
    EditorKind,
    LibraryIngestStatus,
    LibraryItem,
    LibraryItemKind,
)

pytestmark = pytest.mark.usefixtures("database")

DIAGRAM_BOUND = 20_000
CONTENT_BOUND = 2_000_000
QUOTE = "Mitosis separates the chromosomes into two identical sets."


async def _user(session: AsyncSession) -> User:
    user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
    session.add(user)
    await session.flush()
    return user


async def _uploaded_item(
    session: AsyncSession, owner: uuid.UUID
) -> tuple[LibraryItem, CorpusChunk]:
    """One student's own upload: the Library item, its document and a chunk, with a vector.

    The document's id *is* the item's, which is what makes restoration a matter of clearing a
    column rather than rebuilding anything — and the vector is there because it is the thing a
    re-upload would otherwise pay to compute a second time (§18.9).
    """
    item_id = uuid.uuid4()
    document = await corpus_service.add_document(
        session,
        kind=DocumentKind.USER_UPLOAD,
        title="Biology notes",
        language="en",
        licence_cleared_at=datetime.now(UTC),
        owner_user_id=owner,
        document_id=item_id,
    )
    chunk = await corpus_service.add_chunk(
        session,
        document,
        body=QUOTE,
        order_index=0,
        page=3,
        bbox={"top": 0.1, "left": 0.1, "width": 0.5, "height": 0.05},
        english_configuration="english",
        arabic_configuration="arabic",
    )
    session.add(
        CorpusChunkEmbedding(
            chunk_id=chunk.id, model="test-model", embedding=[0.0] * EMBEDDING_DIMENSIONS
        )
    )
    item = LibraryItem(
        id=item_id,
        user_id=owner,
        kind=LibraryItemKind.UPLOAD,
        title="Biology notes",
        mime="application/pdf",
        bytes=2048,
        sha256=uuid.uuid4().hex * 2,
        storage_key=f"att/{uuid.uuid4().hex}",
        ingest_status=LibraryIngestStatus.READY,
    )
    session.add(item)
    await session.flush()
    return item, chunk


async def _lexical_hits(session: AsyncSession, user_id: uuid.UUID, query: str = "mitosis") -> int:
    """How many of this student's chunks the lexical arm would return (§10.5)."""
    candidates = await ranking.lexical_arm(
        session,
        query=query,
        configuration="english",
        kinds=(DocumentKind.USER_UPLOAD,),
        user_id=user_id,
        document_ids=None,
        limit=10,
    )
    return len(candidates)


def _citing_document(content_quote: str, chunk_id: uuid.UUID) -> dict[str, object]:
    return {
        "blocks": [
            {
                "type": "paragraph",
                "runs": [
                    {
                        "text": content_quote,
                        "citation": {"chunk_id": str(chunk_id), "quote": content_quote},
                    }
                ],
            }
        ]
    }


async def _cite(session: AsyncSession, user_id: uuid.UUID, chunk_id: uuid.UUID) -> uuid.UUID:
    document = await writer.create_document(
        session,
        user_id,
        kind=EditorKind.DOC,
        title="Essay",
        content=_citing_document(QUOTE, chunk_id),
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )
    return document.id


async def _citations(session: AsyncSession, document_id: uuid.UUID) -> list[DocumentCitation]:
    found = await session.execute(
        select(DocumentCitation).where(DocumentCitation.document_id == document_id)
    )
    return list(found.scalars().all())


# ------------------------------------------------------- the content address (§32.22) ---


async def test_one_student_cannot_hold_two_entries_for_the_same_file(
    session: AsyncSession,
) -> None:
    """The database is the invariant, and it is not the same thing as the lookup (§32.22).

    "Has this student already uploaded these bytes" is a read followed by a write, so the upload
    path can be raced; the unique index cannot. `data/locks.py` settles the race so the loser takes
    the ordinary path, and this is what makes the duplicate impossible for a writer that never
    takes it — a migration, a backfill, an older deploy mid-rollout.
    """
    user = await _user(session)
    item, _ = await _uploaded_item(session, user.id)
    duplicate = LibraryItem(
        id=uuid.uuid4(),
        user_id=user.id,
        kind=LibraryItemKind.UPLOAD,
        title="Notes again",
        mime="application/pdf",
        bytes=2048,
        sha256=item.sha256,
        storage_key=item.storage_key,
        ingest_status=LibraryIngestStatus.READY,
    )

    # A savepoint, so the refusal rolls back to it and the session stays usable below.
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            session.add(duplicate)
            await session.flush()

    # **One row per student, not one per file.** Another student's identical upload is a different
    # address entirely — the same object, their own entry, which is what content addressing means.
    other = await _user(session)
    session.add(
        LibraryItem(
            id=uuid.uuid4(),
            user_id=other.id,
            kind=LibraryItemKind.UPLOAD,
            title="Notes",
            mime="application/pdf",
            bytes=2048,
            sha256=item.sha256,
            storage_key=item.storage_key,
            ingest_status=LibraryIngestStatus.READY,
        )
    )
    # And the predicate is partial: a kind with no digest is unaffected, so a student may bookmark
    # as many documents as they like.
    for _ in range(2):
        session.add(
            LibraryItem(
                id=uuid.uuid4(),
                user_id=user.id,
                kind=LibraryItemKind.BOOKMARK,
                title="Book",
                bookmarked_document_id=item.id,
            )
        )
    await session.flush()


# ------------------------------------------------------------------ removal (§16.1) ---


async def test_removal_hides_the_item_and_keeps_every_row(session: AsyncSession) -> None:
    """A removed item is invisible to the student and to retrieval, and nothing it is made of
    has been thrown away — which is what makes the removal reversible."""
    user = await _user(session)
    item, chunk = await _uploaded_item(session, user.id)

    await library.remove_item(session, user.id, item.id)

    # Invisible everywhere a student looks ...
    assert (await library.list_items(session, user.id)).items == ()
    with pytest.raises(ApiError):
        await library.get_item(session, user.id, item.id)
    # ... and unreachable by retrieval, which is the half that matters for a turn.
    assert await _lexical_hits(session, user.id) == 0
    # ... while every row it is made of is still there.
    kept_item = await session.get(LibraryItem, item.id)
    kept_document = await session.get(CorpusDocument, item.id)
    assert kept_item is not None and kept_item.deleted_at is not None
    assert kept_document is not None and kept_document.deleted_at is not None
    assert await session.get(CorpusChunk, chunk.id) is not None
    assert await session.get(CorpusChunkEmbedding, (chunk.id, "test-model")) is not None


async def test_removing_twice_keeps_the_instant_it_was_first_removed(
    session: AsyncSession,
) -> None:
    """Idempotent: a retried `DELETE` is the same state, not a later one."""
    user = await _user(session)
    item, _ = await _uploaded_item(session, user.id)

    await library.remove_item(session, user.id, item.id)
    removed = await session.get(LibraryItem, item.id)
    assert removed is not None
    first = removed.deleted_at
    await library.remove_item(session, user.id, item.id)

    again = await session.get(LibraryItem, item.id)
    assert again is not None
    assert again.deleted_at == first


# -------------------------------------------------------------- restoration (§16.2) ---


async def test_restoring_revives_the_same_rows_and_ids(session: AsyncSession) -> None:
    """The item comes back as itself: same id, same document, same chunk, same vector — no
    re-ingestion, and nothing to charge for."""
    user = await _user(session)
    item, chunk = await _uploaded_item(session, user.id)
    await library.remove_item(session, user.id, item.id)

    restored = await library.restore_item(session, user.id, item.id)

    assert restored.id == item.id
    assert restored.deleted_at is None
    revived_document = await session.get(CorpusDocument, item.id)
    revived_chunk = await session.get(CorpusChunk, chunk.id)
    assert revived_document is not None and revived_document.deleted_at is None
    assert [entry.id for entry in (await library.list_items(session, user.id)).items] == [item.id]
    assert await _lexical_hits(session, user.id) == 1
    assert revived_chunk is not None and revived_chunk.document_id == item.id
    assert await session.get(CorpusChunkEmbedding, (chunk.id, "test-model")) is not None
    # Restoring what is already live is a no-op rather than an error.
    assert (await library.restore_item(session, user.id, item.id)).deleted_at is None


async def test_a_new_citation_to_a_removed_source_is_refused(session: AsyncSession) -> None:
    """A removed document is not one a *new* claim may point at (§10.12, §16.1)."""
    user = await _user(session)
    item, chunk = await _uploaded_item(session, user.id)
    await library.remove_item(session, user.id, item.id)

    with pytest.raises(writer.CitationVerificationError):
        await _cite(session, user.id, chunk.id)


async def test_a_restored_source_is_citable_again(session: AsyncSession) -> None:
    """The other half of the same rule: restoration puts the source back in reach of a new
    citation, without anything being rebuilt."""
    user = await _user(session)
    item, chunk = await _uploaded_item(session, user.id)
    await library.remove_item(session, user.id, item.id)
    await library.restore_item(session, user.id, item.id)

    document_id = await _cite(session, user.id, chunk.id)

    (citation,) = await _citations(session, document_id)
    assert citation.chunk_id == chunk.id
    assert citation.verified is True


async def test_restoring_reconnects_a_citation_whose_pointer_was_nulled(
    session: AsyncSession,
) -> None:
    """A citation an earlier *destructive* removal nulled (migration 0029) is pointed back at
    its chunk — the "reconnect verified citations" half of restoration, which is normally a
    no-op precisely because soft deletion nulls nothing."""
    user = await _user(session)
    item, chunk = await _uploaded_item(session, user.id)
    document_id = await _cite(session, user.id, chunk.id)
    (citation,) = await _citations(session, document_id)
    # Every id the assertions below need, captured before the expiry: reading an expired
    # attribute would attempt IO outside an `await`, which SQLAlchemy refuses.
    citation_id, chunk_id = citation.id, chunk.id

    # What a destructive removal used to leave behind: the row kept, the pointer gone.
    citation.chunk_id = None
    await session.flush()

    await library.remove_item(session, user.id, item.id)
    await library.restore_item(session, user.id, item.id)

    session.expire_all()
    reconnected = await session.get(DocumentCitation, citation_id)
    assert reconnected is not None
    assert reconnected.chunk_id == chunk_id
    assert reconnected.quote == QUOTE


# ---------------------------------------------------------------- isolation (§32.21) ---


async def test_another_student_cannot_remove_restore_or_erase_the_item(
    session: AsyncSession,
) -> None:
    """Every one of the three acts is scoped to its owner, and a refusal discloses nothing:
    another student's item reads exactly as one that does not exist."""
    owner = await _user(session)
    other = await _user(session)
    item, _ = await _uploaded_item(session, owner.id)

    for act in (library.remove_item, library.restore_item, library.erase_item):
        with pytest.raises(ApiError):
            await act(session, other.id, item.id)

    untouched = await session.get(LibraryItem, item.id)
    assert untouched is not None and untouched.deleted_at is None
    assert await session.get(CorpusDocument, item.id) is not None


# ------------------------------------------------------------------ erasure (§16.1) ---


async def test_erasure_deletes_the_rows_and_keeps_the_students_own_quotation(
    session: AsyncSession,
) -> None:
    """Erasure is the act that genuinely deletes — and even then, the quotation in a student's
    own document survives: it is their content, and only the pointer to the source goes."""
    user = await _user(session)
    item, chunk = await _uploaded_item(session, user.id)
    document_id = await _cite(session, user.id, chunk.id)

    orphaned = await library.erase_item(session, user.id, item.id)

    assert await session.get(LibraryItem, item.id) is None
    assert await session.get(CorpusDocument, item.id) is None
    assert await session.get(CorpusChunk, chunk.id) is None
    assert await session.get(CorpusChunkEmbedding, (chunk.id, "test-model")) is None
    # `orphaned` is what the caller may delete from the bucket: the copy the file was sent as,
    # and the one object nothing else named any more.
    assert orphaned == (staged_key(item.id), item.storage_key)

    (citation,) = await _citations(session, document_id)
    assert citation.quote == QUOTE
    assert citation.chunk_id is None


async def test_erasing_one_sharer_keeps_the_object_the_other_still_names(
    session: AsyncSession,
) -> None:
    """Uploads are content-addressed, so two students who sent the same file share one object.
    Erasing one must never destroy the other's file — the key leaves only when nothing names it
    (§4.6, `accounts.storage.still_named`)."""
    first = await _user(session)
    second = await _user(session)
    item, _ = await _uploaded_item(session, first.id)
    shared_key = item.storage_key
    other, _ = await _uploaded_item(session, second.id)
    other.storage_key = shared_key
    other.sha256 = item.sha256
    await session.flush()

    assert await library.erase_item(session, first.id, item.id) == (staged_key(item.id),)

    assert await library.erase_item(session, second.id, other.id) == (
        staged_key(other.id),
        shared_key,
    )


async def test_an_attachment_naming_the_object_also_keeps_it(session: AsyncSession) -> None:
    """The other door onto the same content address: a file sent in a chat shares the object
    with a Library upload of the same bytes, so erasing the upload leaves it alone."""
    user = await _user(session)
    item, _ = await _uploaded_item(session, user.id)
    session.add(
        Attachment(
            id=uuid.uuid4(),
            owner_user_id=user.id,
            filename="mitosis-notes.pdf",
            storage_key=item.storage_key,
            mime="application/pdf",
            bytes=item.bytes or 0,
            sha256=item.sha256 or "0" * 64,
            ingest_status=IngestStatus.READY,
        )
    )
    await session.flush()

    assert await library.erase_item(session, user.id, item.id) == (staged_key(item.id),)
