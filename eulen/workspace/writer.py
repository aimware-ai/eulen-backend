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

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.knowledge import corpus
from eulen.knowledge import text as text_tools
from eulen.workspace import writer_content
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


async def _verify_citations(session: AsyncSession, citations: tuple[Citation, ...]) -> None:
    """§10.12's two checks, run against every citation a `doc`'s content carries.

    Unlike Chat, a failed citation here is refused outright rather than stripped and
    retried: a document is edited deliberately rather than streamed, so there is no
    student-facing answer already in flight to salvage — the honest response to a
    fabricated citation in a draft is to refuse the write and say which one.
    """
    if not citations:
        return
    chunks = await corpus.chunk_texts(session, tuple(citation.chunk_id for citation in citations))
    for citation in citations:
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
    limit: int = 50,
    before: datetime | None = None,
) -> tuple[Document, ...]:
    statement = select(Document).where(
        Document.user_id == owner_user_id, Document.deleted_at.is_(None)
    )
    if before is not None:
        statement = statement.where(Document.updated_at < before)
    statement = statement.order_by(Document.updated_at.desc()).limit(limit)
    found = await session.execute(statement)
    return tuple(found.scalars().all())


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
) -> Document:
    parsed = writer_content.validate(kind, content, diagram_max_characters=diagram_max_characters)
    document = Document(
        id=uuid.uuid4(), user_id=owner_user_id, kind=kind, title=title, content=content
    )
    session.add(document)
    await session.flush()
    await _write_revision(
        session, document, content=content, parsed=parsed, origin=RevisionOrigin.USER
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
) -> Document:
    """Apply one edit — a student's own, or an assistant-authored suggestion — as a new
    revision (§16.2, §32.54)."""
    document = await get_document(session, owner_user_id, document_id)
    if title is not None:
        document.title = title
    if content is not None:
        parsed = writer_content.validate(
            document.kind, content, diagram_max_characters=diagram_max_characters
        )
        document.content = content
        await _write_revision(
            session,
            document,
            content=content,
            parsed=parsed,
            origin=origin,
            generation_id=generation_id,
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
    generation_id: uuid.UUID | None = None,
) -> DocumentRevision:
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
        await _verify_citations(session, citations)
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
    parsed = writer_content.validate(
        document.kind, target.content, diagram_max_characters=diagram_max_characters
    )
    document.content = target.content
    await _write_revision(
        session, document, content=target.content, parsed=parsed, origin=RevisionOrigin.USER
    )
    await session.flush()
    await _read_back_updated_at(session, document)
    return document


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
]
