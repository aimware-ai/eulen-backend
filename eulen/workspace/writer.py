"""Writer's document service: one shell, three sub-editors, one drafts-with-you
interaction model (§16.2, §32.54).

**Every write goes through `content.validate` first.** A student's own edit and an
assistant-authored one are validated identically — the same schema, the same citation
check — because §16.2's guarantee ("suggestions and edits appear in the document,
attributable and reversible") has to hold regardless of which produced the content.

**Citation verification reuses §10.12's own two checks, not its regex extraction.**
`eulen/knowledge/citations.py` parses a citation marker out of chat prose; a Writer
document already carries citations as structured `Citation` objects
(`writer_content.py`), so there is nothing to extract — only the same two checks to run:
the quote is a literal substring of the chunk it names, and a claimed page falls within
that chunk's own span.

**Revisions are append-only, and a revert is a new revision, never a deletion.** §32.54:
reverting to an earlier state is one more entry in the history, so "what did this
document look like an hour ago" never depends on nothing having reverted it since.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.knowledge import corpus
from eulen.knowledge import text as text_tools
from eulen.workspace import pagination, writer_content
from eulen.workspace.models import (
    Document,
    DocumentCitation,
    DocumentRevision,
    EditorKind,
    RevisionOrigin,
)
from eulen.workspace.writer_content import Citation, DocContent


class CitationVerificationError(ValueError):
    """A citation embedded in a document's content did not check out against the
    corpus (§10.12)."""


type CitationKey = tuple[uuid.UUID, str, int | None]
"""What identifies one citation for the purpose of "was this already verified": the chunk, the
words quoted from it and the claimed page. Equal keys are the same claim."""


def _key(citation: Citation) -> CitationKey:
    return (citation.chunk_id, citation.quote, citation.page)


async def _recorded(session: AsyncSession, document_id: uuid.UUID) -> frozenset[CitationKey]:
    """Every citation `document_citations` holds for this document, in any revision — each
    one verified when it entered the document."""
    found = await session.execute(
        select(DocumentCitation.chunk_id, DocumentCitation.quote, DocumentCitation.page).where(
            DocumentCitation.document_id == document_id, DocumentCitation.verified.is_(True)
        )
    )
    return frozenset((chunk_id, quote, page) for chunk_id, quote, page in found.all())


async def _verify_citations(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    citations: tuple[Citation, ...],
    *,
    trusted: frozenset[CitationKey] = frozenset(),
) -> None:
    """§10.12's two checks, run against every citation a `doc`'s content carries — in
    paragraphs and in list items alike (`writer_content.citations_in`).

    Unlike Chat, a failed citation here is refused outright rather than stripped and
    retried: a document is edited deliberately rather than streamed, so there is no
    student-facing answer already in flight to salvage — the honest response to a
    fabricated citation in a draft is to refuse the write and say which one.

    **A citation is verified once, when it enters a document, and stays verified in it.**
    `trusted` is the set the document already recorded: those are carried over without a
    second look. Re-checking them would make a document unsaveable, and unrevertable, the day
    the source it quotes was deleted from the Library — the student asked for that source to
    stop existing, and the sentence they wrote from it is still theirs. Only a citation that
    is *new* to the document is checked. History is not a way round that: the set holds only
    what this document verified, so a citation can be restored from a revision but never
    introduced from nowhere.

    **Against what this student may cite** (`corpus.citable_chunk_texts`): a chunk that does
    not exist and a chunk of another student's private upload are refused with the same
    words, so the check cannot be used to learn whether a private document contains a phrase.
    """
    pending = tuple(citation for citation in citations if _key(citation) not in trusted)
    if not pending:
        return
    chunks = await corpus.citable_chunk_texts(
        session, tuple({citation.chunk_id for citation in pending}), user_id=owner_user_id
    )
    for citation in pending:
        body, page = chunks.get(citation.chunk_id, (None, None))
        if body is None:
            raise CitationVerificationError(f"chunk {citation.chunk_id} does not exist")
        if text_tools.contains(body, citation.quote) < 0:
            raise CitationVerificationError(
                f"the quoted text does not appear in chunk {citation.chunk_id}"
            )
        if citation.page is not None and citation.page != page:
            raise CitationVerificationError(
                f"page {citation.page} does not match chunk {citation.chunk_id}"
            )


async def list_documents(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    *,
    limit: int = pagination.DEFAULT_PAGE_SIZE,
    cursor: pagination.Cursor | None = None,
) -> pagination.Page[Document]:
    """A page of this student's documents, most recently edited first, and where the next
    starts.

    Ordered by `(updated_at, id)`: a document edited while the student pages through moves to
    the head of the list, which is where they would look for it, and no other row is skipped or
    repeated by that."""
    found = await session.execute(
        select(Document)
        .where(
            Document.user_id == owner_user_id,
            Document.deleted_at.is_(None),
            *pagination.after(Document.updated_at, Document.id, cursor),
        )
        .order_by(Document.updated_at.desc(), Document.id.desc())
        .limit(limit + 1)
    )
    return pagination.paged(
        found.scalars().all(),
        limit,
        lambda document: pagination.Cursor(document.updated_at, document.id),
    )


async def get_document(
    session: AsyncSession, owner_user_id: uuid.UUID, document_id: uuid.UUID
) -> Document:
    document = await session.get(Document, document_id)
    if document is None or document.user_id != owner_user_id or document.deleted_at is not None:
        raise errors.not_found()
    return document


async def create_document(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    *,
    kind: EditorKind,
    title: str,
    content: dict[str, Any],
    diagram_max_characters: int,
    max_content_bytes: int | None = None,
) -> Document:
    parsed = await asyncio.to_thread(
        writer_content.gate,
        kind,
        content,
        diagram_max_characters=diagram_max_characters,
        max_content_bytes=max_content_bytes,
    )
    document = Document(
        id=uuid.uuid4(), user_id=owner_user_id, kind=kind, title=title, content=content
    )
    session.add(document)
    await session.flush()
    await _write_revision(
        session,
        document,
        content=content,
        parsed=parsed,
        origin=RevisionOrigin.USER,
        carry_over=False,
    )
    return document


async def update_document(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    document_id: uuid.UUID,
    *,
    title: str | None = None,
    content: dict[str, Any] | None = None,
    origin: RevisionOrigin = RevisionOrigin.USER,
    generation_id: uuid.UUID | None = None,
    diagram_max_characters: int,
    max_content_bytes: int | None = None,
) -> Document:
    """Apply one edit — a student's own, or an assistant-authored suggestion — as a new
    revision (§16.2, §32.54).

    A spreadsheet's tabs that this edit leaves as they were are carried over without meeting
    write rules they predate (`writer_content.check_sheet`); the ones it changes meet all of
    them."""
    document = await get_document(session, owner_user_id, document_id)
    if title is not None:
        document.title = title
    if content is not None:
        parsed = await asyncio.to_thread(
            writer_content.gate,
            document.kind,
            content,
            diagram_max_characters=diagram_max_characters,
            max_content_bytes=max_content_bytes,
            unchanged=writer_content.unchanged_tabs(document.content)
            if document.kind is EditorKind.SHEET
            else frozenset(),
        )
        document.content = content
        await _write_revision(
            session,
            document,
            content=content,
            parsed=parsed,
            origin=origin,
            generation_id=generation_id,
            carry_over=True,
        )
    await session.flush()
    await _read_back_updated_at(session, document)
    return document


async def _read_back_updated_at(session: AsyncSession, document: Document) -> None:
    """Load the `updated_at` the database just wrote.

    `updated_at` is `onupdate=func.now()`, so a flushed edit leaves it expired on the
    instance, and SQLAlchemy's automatic eager defaults fetch server values on INSERT only.
    Every caller hands the row to a response after its session has let it go, where reading
    an expired attribute raises `DetachedInstanceError` — which is what every
    `PATCH /v1/documents/{id}` and every revert answered, as a 500.
    """
    await session.refresh(document, attribute_names=["updated_at"])


async def _write_revision(
    session: AsyncSession,
    document: Document,
    *,
    content: dict[str, Any],
    parsed: object,
    origin: RevisionOrigin,
    carry_over: bool,
    generation_id: uuid.UUID | None = None,
) -> DocumentRevision:
    """Append one revision, verifying the citations it introduces.

    `carry_over` lets the citations this document already verified stand (`_verify_citations`).
    They are read *before* the new revision exists, so a revision can never vouch for itself.
    """
    trusted = await _recorded(session, document.id) if carry_over else frozenset()
    revision = DocumentRevision(
        id=uuid.uuid4(),
        document_id=document.id,
        content=content,
        origin=origin,
        generation_id=generation_id,
    )
    session.add(revision)
    await session.flush()

    if isinstance(parsed, DocContent):
        citations = writer_content.citations_in(parsed)
        await _verify_citations(session, document.user_id, citations, trusted=trusted)
        for citation in citations:
            session.add(
                DocumentCitation(
                    id=uuid.uuid4(),
                    document_id=document.id,
                    revision_id=revision.id,
                    chunk_id=citation.chunk_id,
                    quote=citation.quote,
                    page=citation.page,
                    verified=True,
                )
            )
        await session.flush()
    return revision


async def list_revisions(
    session: AsyncSession, owner_user_id: uuid.UUID, document_id: uuid.UUID
) -> tuple[DocumentRevision, ...]:
    await get_document(session, owner_user_id, document_id)
    found = await session.execute(
        select(DocumentRevision)
        .where(DocumentRevision.document_id == document_id)
        .order_by(DocumentRevision.created_at.desc())
    )
    return tuple(found.scalars().all())


async def revert_to(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    document_id: uuid.UUID,
    revision_id: uuid.UUID,
    *,
    diagram_max_characters: int,
) -> Document:
    """Restore an earlier revision's content, as a new revision (§32.54).

    Recorded as `RevisionOrigin.USER`: accepting or discarding a prior state — even one
    an assistant wrote — is the student's own act.
    """
    document = await get_document(session, owner_user_id, document_id)
    target = await session.get(DocumentRevision, revision_id)
    if target is None or target.document_id != document.id:
        raise errors.not_found()
    # Content that was once stored is restorable whatever rules have been added since: every tab
    # of a revision is one the document has held, so none is held to a rule it predates.
    parsed = await asyncio.to_thread(
        writer_content.gate,
        document.kind,
        target.content,
        diagram_max_characters=diagram_max_characters,
        unchanged=writer_content.unchanged_tabs(target.content)
        if document.kind is EditorKind.SHEET
        else frozenset(),
    )
    document.content = target.content
    await _write_revision(
        session,
        document,
        content=target.content,
        parsed=parsed,
        origin=RevisionOrigin.USER,
        carry_over=True,
    )
    await session.flush()
    await _read_back_updated_at(session, document)
    return document


async def verify_exportable(
    session: AsyncSession, owner_user_id: uuid.UUID, document_id: uuid.UUID, content: DocContent
) -> None:
    """Refuse to render a document whose citations were never verified.

    Every write verifies what it introduces, so for a document written since then this finds
    nothing to do: each citation is in `document_citations`. What it catches is content
    stored before list items were checked, which can carry a citation nothing ever verified
    and which the export would print as a numbered source. Such a citation is checked now,
    against what the student may cite; one that fails is a fabricated or unauthorized source
    and the export is refused, naming it, rather than a hand-in carrying it.

    A citation that *was* verified and whose source has since been deleted is not this: it is
    recorded, so it passes, and the export prints it as the words that were quoted
    (`export/references.py`).
    """
    citations = writer_content.citations_in(content)
    if not citations:
        return
    recorded = await _recorded(session, document_id)
    await _verify_citations(session, owner_user_id, citations, trusted=recorded)


async def delete_document(
    session: AsyncSession, owner_user_id: uuid.UUID, document_id: uuid.UUID
) -> None:
    document = await get_document(session, owner_user_id, document_id)
    document.deleted_at = datetime.now(UTC)
    await session.flush()


__all__ = [
    "CitationVerificationError",
    "create_document",
    "delete_document",
    "get_document",
    "list_documents",
    "list_revisions",
    "revert_to",
    "update_document",
    "verify_exportable",
]
