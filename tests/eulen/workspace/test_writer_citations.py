"""§10.12's citation verification inside a Writer document: where a citation may live, when it
is checked, and what happens to it when its source goes away.

**The regression this file exists for.** `writer_content.citations_in` used to read paragraphs
only, while `export/references.py` numbered a citation in a *list item* too — so a fabricated
source written into a bullet was printed as a numbered reference in a handed-in DOCX without
ever having been checked. The first test here fails on the code before that fix.

**And the other half of it.** A citation is checked once, when it enters the document. A
document must not become unsaveable — or unrevertable — because the student later removed the
source it quotes from their Library, which is a change they asked for.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.knowledge import corpus, lifecycle
from eulen.knowledge.models import CorpusChunk, CorpusDocument, DocumentKind
from eulen.workspace import writer, writer_content
from eulen.workspace.models import DocumentCitation, DocumentRevision, EditorKind, RevisionOrigin
from tests.eulen.workspace.test_writer import CONTENT_BOUND
from tests.eulen.workspace.test_writer_content import DIAGRAM_BOUND

pytestmark = pytest.mark.usefixtures("database")

QUOTE = "The mitochondria is the powerhouse of the cell."


async def _user(session: AsyncSession) -> User:
    user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
    session.add(user)
    await session.flush()
    return user


async def _source(session: AsyncSession) -> CorpusChunk:
    """A licence-cleared, ownerless chunk — what any student may cite."""
    document = await corpus.add_document(
        session,
        kind=DocumentKind.BOOK,
        title="Cell Biology",
        language="en",
        licence_cleared_at=datetime.now(UTC),
    )
    return await corpus.add_chunk(
        session,
        document,
        body=QUOTE,
        order_index=0,
        english_configuration="english",
        arabic_configuration="arabic",
    )


def _bullet(chunk_id: uuid.UUID, quote: str) -> dict[str, object]:
    return {"text": "A bullet.", "citation": {"chunk_id": str(chunk_id), "quote": quote}}


def _list_citation(chunk_id: uuid.UUID, quote: str) -> dict[str, object]:
    """A `doc` whose only citation is inside a bullet — the shape that used to escape."""
    return {"blocks": [{"type": "bullet_list", "items": [[_bullet(chunk_id, quote)]]}]}


async def test_a_fabricated_citation_inside_a_list_item_is_refused(
    session: AsyncSession,
) -> None:
    """The regression: this used to be stored, and printed as a numbered source on export."""
    user = await _user(session)
    chunk = await _source(session)

    with pytest.raises(writer.CitationVerificationError):
        await writer.create_document(
            session,
            user.id,
            kind=EditorKind.DOC,
            title="Notes",
            content=_list_citation(chunk.id, "The moon is made of cheese."),
            diagram_max_characters=DIAGRAM_BOUND,
            max_content_bytes=CONTENT_BOUND,
        )


async def test_a_true_citation_inside_a_list_item_is_accepted_and_recorded(
    session: AsyncSession,
) -> None:
    user = await _user(session)
    chunk = await _source(session)

    document = await writer.create_document(
        session,
        user.id,
        kind=EditorKind.DOC,
        title="Notes",
        content=_list_citation(chunk.id, QUOTE),
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )

    revision = (await writer.list_revisions(session, user.id, document.id)).items[0].revision
    recorded = await session.execute(
        select(DocumentCitation.chunk_id, DocumentCitation.quote).where(
            DocumentCitation.revision_id == revision.id
        )
    )
    assert (chunk.id, QUOTE) in {tuple(row) for row in recorded.all()}


async def test_a_citation_already_verified_survives_its_sources_deletion(
    session: AsyncSession,
) -> None:
    """The source is purged as a Library item's removal purges it, and the student's own
    sentence must still be saveable — they asked for the source to stop existing, not for
    their document to become read-only."""
    user = await _user(session)
    chunk = await _source(session)
    document = await writer.create_document(
        session,
        user.id,
        kind=EditorKind.DOC,
        title="Notes",
        content=_list_citation(chunk.id, QUOTE),
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )

    await lifecycle.purge(session, chunk.document_id)
    await session.execute(delete(CorpusDocument).where(CorpusDocument.id == chunk.document_id))
    await session.flush()
    assert (await session.get(CorpusChunk, chunk.id)) is None

    edited = await writer.update_document(
        session,
        user.id,
        document.id,
        content={
            "blocks": [
                {
                    "type": "bullet_list",
                    "items": [
                        [
                            {
                                "text": "A bullet, reworded.",
                                "citation": {"chunk_id": str(chunk.id), "quote": QUOTE},
                            }
                        ]
                    ],
                }
            ]
        },
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )

    revisions = [
        entry.revision for entry in (await writer.list_revisions(session, user.id, edited.id)).items
    ]
    assert len(revisions) == 2  # create, edit — the edit was not refused


async def test_a_new_citation_for_a_deleted_source_is_still_refused(
    session: AsyncSession,
) -> None:
    """Trusted is *recorded*, not *absent*: a citation the document never carried is checked
    even while an unrelated one is trusted."""
    user = await _user(session)
    chunk = await _source(session)
    document = await writer.create_document(
        session,
        user.id,
        kind=EditorKind.DOC,
        title="Notes",
        content=_list_citation(chunk.id, QUOTE),
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )
    await lifecycle.purge(session, chunk.document_id)
    await session.flush()

    with pytest.raises(writer.CitationVerificationError):
        await writer.update_document(
            session,
            user.id,
            document.id,
            content={
                "blocks": [
                    {
                        "type": "paragraph",
                        "runs": [
                            {
                                "text": "A new claim.",
                                "citation": {
                                    "chunk_id": str(uuid.uuid4()),
                                    "quote": "something else entirely",
                                },
                            }
                        ],
                    }
                ]
            },
            diagram_max_characters=DIAGRAM_BOUND,
            max_content_bytes=CONTENT_BOUND,
        )


async def test_a_revision_whose_citation_was_never_verified_is_restored_but_not_exported(
    session: AsyncSession,
) -> None:
    """A revision stored before list items were checked — the shape this fix exists for.

    Restoring it is the student's own act and brings back what the document once held, whatever
    rules have been added since (§32.54, `writer.revert_to`), so the revert is not refused. What
    must never happen is that citation reaching a handed-in document as a numbered source, and
    the export gate is where that is enforced: `verify_exportable` refuses it.
    """
    user = await _user(session)
    document = await writer.create_document(
        session,
        user.id,
        kind=EditorKind.DOC,
        title="Notes",
        content={"blocks": [{"type": "paragraph", "runs": [{"text": "Fine."}]}]},
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )
    # A revision as the old code would have written it: a list citation with no
    # `document_citations` row behind it, numbered as every write numbers its revision.
    document.version += 1
    legacy = DocumentRevision(
        id=uuid.uuid4(),
        document_id=document.id,
        content=_list_citation(uuid.uuid4(), "nothing ever verified this"),
        sequence=document.version,
        origin=RevisionOrigin.USER,
    )
    session.add(legacy)
    await session.flush()

    restored = await writer.revert_to(
        session,
        user.id,
        document.id,
        legacy.id,
        diagram_max_characters=DIAGRAM_BOUND,
    )

    with pytest.raises(writer.CitationVerificationError):
        await writer.verify_exportable(
            session,
            user.id,
            document.id,
            writer_content.DocContent.model_validate(restored.content),
        )


async def test_verify_exportable_accepts_a_recorded_citation_whose_source_is_gone(
    session: AsyncSession,
) -> None:
    """The export may print the words that were quoted; it may not print an unverified source
    as though it had been checked."""
    user = await _user(session)
    chunk = await _source(session)
    document = await writer.create_document(
        session,
        user.id,
        kind=EditorKind.DOC,
        title="Notes",
        content=_list_citation(chunk.id, QUOTE),
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )
    parsed = writer_content.DocContent.model_validate(document.content)
    await lifecycle.purge(session, chunk.document_id)
    await session.flush()

    await writer.verify_exportable(session, user.id, document.id, parsed)  # must not raise


async def test_verify_exportable_refuses_a_citation_nothing_recorded(
    session: AsyncSession,
) -> None:
    user = await _user(session)
    document = await writer.create_document(
        session,
        user.id,
        kind=EditorKind.DOC,
        title="Notes",
        content={"blocks": [{"type": "paragraph", "runs": [{"text": "Fine."}]}]},
        diagram_max_characters=DIAGRAM_BOUND,
        max_content_bytes=CONTENT_BOUND,
    )
    legacy = writer_content.DocContent.model_validate(
        _list_citation(uuid.uuid4(), "a quotation nothing verified")
    )

    with pytest.raises(writer.CitationVerificationError):
        await writer.verify_exportable(session, user.id, document.id, legacy)
