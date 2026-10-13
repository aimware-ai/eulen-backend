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

import difflib
import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel
from sqlalchemy import delete, func, select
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


class VersionConflictError(RuntimeError):
    """A save carried the version another device has already moved past (§16.2)."""

    def __init__(self, document_id: uuid.UUID, expected: int, actual: int) -> None:
        self.document_id = document_id
        self.expected = expected
        self.actual = actual
        super().__init__(f"document {document_id} is at version {actual}, not {expected}")


def _stored(parsed: BaseModel, max_content_bytes: int) -> dict[str, Any]:
    """Content as it will be stored, having passed the byte bound — or a refusal.

    The bound is checked against `writer_content.size_of`, the UTF-8 length of the
    serialised form, rather than against `len(str(...))`, so a document stated to be a
    number of bytes is held to that number (§16.2, §4.3).
    """
    stored = writer_content.serialise(parsed)
    size = writer_content.size_of(stored)
    if size > max_content_bytes:
        raise writer_content.ContentTooLargeError(
            f"the document is {size} bytes, over the {max_content_bytes}-byte bound"
        )
    return stored


async def _verify_citations(
    session: AsyncSession, *, owner_user_id: uuid.UUID, citations: tuple[Citation, ...]
) -> None:
    """§10.12's two checks, run against every citation a `doc`'s content carries.

    Unlike Chat, a failed citation here is refused outright rather than stripped and
    retried: a document is edited deliberately rather than streamed, so there is no
    student-facing answer already in flight to salvage — the honest response to a
    fabricated citation in a draft is to refuse the write and say which one.

    **Read through the reviewer's own eyes.** A citation asserts a source the student can
    stand behind, so the passage is resolved with the same tenant and licence predicates
    retrieval applies (`corpus.chunk_texts_readable`, §32.21): another student's private
    upload reads here exactly as a chunk that never existed, which is what makes
    "the quote is not in the source" the whole of what a refusal can mean.
    """
    if not citations:
        return
    chunks = await corpus.chunk_texts_readable(
        session,
        user_id=owner_user_id,
        chunk_ids=tuple(citation.chunk_id for citation in citations),
    )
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
    max_content_bytes: int,
) -> Document:
    """Create a document and its first revision, from validated, normalised content.

    `stored` is what the schema accepted, never the client's own dict, so a key the model
    dropped or a reference it normalised is what the row and every later revision hold
    (§16.2).
    """
    parsed = writer_content.validate(kind, content, diagram_max_characters=diagram_max_characters)
    stored = _stored(parsed, max_content_bytes)
    document = Document(
        id=uuid.uuid4(), user_id=owner_user_id, kind=kind, title=title, content=stored
    )
    session.add(document)
    await session.flush()
    await _write_revision(
        session,
        document,
        content=stored,
        parsed=parsed,
        origin=RevisionOrigin.USER,
        owner_user_id=owner_user_id,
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
    max_content_bytes: int,
    max_revisions: int,
    expected_version: int | None = None,
) -> Document:
    """Apply one edit — a student's own, or an assistant-authored suggestion — as a new
    revision (§16.2, §32.54).

    **An edit that changes nothing writes no revision.** A `PATCH` that re-sends the content
    it already had is the same document, and recording it would put a duplicate snapshot in
    the history whose only effect is to grow it — the bounded-snapshot side of §32.54.

    **`expected_version` is optimistic concurrency** (§16.2). A caller that loaded the
    document at a version sends it back, and a save whose version the document has already
    moved past is refused rather than silently overwriting whatever the other device wrote.
    Absent, the check is skipped — a client that never saw the field loses nothing.
    """
    document = await get_document(session, owner_user_id, document_id)
    if expected_version is not None and expected_version != document.version:
        raise VersionConflictError(document.id, expected_version, document.version)
    if title is not None:
        document.title = title
    if content is not None:
        parsed = writer_content.validate(
            document.kind, content, diagram_max_characters=diagram_max_characters
        )
        stored = _stored(parsed, max_content_bytes)
        if stored != document.content:
            document.content = stored
            document.version += 1
            await _write_revision(
                session,
                document,
                content=stored,
                parsed=parsed,
                origin=origin,
                generation_id=generation_id,
                owner_user_id=owner_user_id,
            )
            await _prune_revisions(session, document.id, max_revisions)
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
    owner_user_id: uuid.UUID,
    generation_id: uuid.UUID | None = None,
    verify: bool = True,
    citations_from: DocumentRevision | None = None,
) -> DocumentRevision:
    """Append one revision, and the citation rows that belong to it (§16.2, §32.54).

    `verify` is `False` only for a revert. The content of an earlier revision was checked
    against the corpus when it was written, and re-checking it now would refuse a student's
    own restore because a source it cited has since been deleted or superseded — the case
    §32.54's "reversible" has to survive. The citations are copied from the revision being
    restored rather than re-derived, so a passage whose source is gone keeps its quote and
    the `chunk_id` the corpus already nulled, instead of being re-checked into a refusal.
    """
    revision = DocumentRevision(
        id=uuid.uuid4(),
        document_id=document.id,
        content=content,
        # The document's own counter, bumped before this call — a total order for the history
        # that `created_at` cannot give (`DocumentRevision.sequence`).
        sequence=document.version,
        origin=origin,
        generation_id=generation_id,
    )
    session.add(revision)
    await session.flush()

    if isinstance(parsed, DocContent):
        if verify:
            citations = writer_content.citations_in(parsed)
            await _verify_citations(session, owner_user_id=owner_user_id, citations=citations)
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
        elif citations_from is not None:
            source = await session.execute(
                select(DocumentCitation).where(DocumentCitation.revision_id == citations_from.id)
            )
            for row in source.scalars().all():
                session.add(
                    DocumentCitation(
                        id=uuid.uuid4(),
                        document_id=document.id,
                        revision_id=revision.id,
                        chunk_id=row.chunk_id,
                        quote=row.quote,
                        page=row.page,
                        verified=row.verified,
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
        .order_by(DocumentRevision.sequence.desc())
    )
    return tuple(found.scalars().all())


async def _revision_of(
    session: AsyncSession, document_id: uuid.UUID, revision_id: uuid.UUID
) -> DocumentRevision:
    """One revision of `document_id`, or `not_found` — the ownership check is the caller's."""
    revision = await session.get(DocumentRevision, revision_id)
    if revision is None or revision.document_id != document_id:
        raise errors.not_found()
    return revision


async def get_revision(
    session: AsyncSession, owner_user_id: uuid.UUID, document_id: uuid.UUID, revision_id: uuid.UUID
) -> DocumentRevision:
    """One revision's full content, for a client to inspect rather than only to revert to
    (§16.2). Ownership is checked through the document, as every other revision read is."""
    await get_document(session, owner_user_id, document_id)
    return await _revision_of(session, document_id, revision_id)


async def diff(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    document_id: uuid.UUID,
    revision_id: uuid.UUID,
    against_id: uuid.UUID,
) -> str:
    """A unified diff of two revisions' text (§16.2).

    Compared as **plain text**, not as JSON: what a student reads is the prose, and a
    structural diff of the content model would show key paths rather than the sentences that
    changed. Either revision may be the older; the diff is labelled by the two ids, so the
    direction is in the output rather than assumed.

    A **revert is diffable too**: it is a new revision like any other, so "what did the revert
    actually change" is the same question with the same answer.
    """
    document = await get_document(session, owner_user_id, document_id)
    target = await _revision_of(session, document.id, revision_id)
    other = await _revision_of(session, document.id, against_id)
    before = writer_content.plain_text_of(document.kind, other.content)
    after = writer_content.plain_text_of(document.kind, target.content)
    return "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=str(against_id),
            tofile=str(revision_id),
        )
    )


async def _prune_revisions(
    session: AsyncSession, document_id: uuid.UUID, max_revisions: int
) -> None:
    """Keep only the newest `max_revisions` of a document's revisions (§16.2, §32.54).

    `document_revision_max_per_document`'s bound. Only the oldest tail is dropped, so the
    states a student is most likely to want back — the recent ones — are the ones kept, and a
    document edited in a loop cannot grow the table without bound. The revision's own
    citations go first, because `document_citations.revision_id` references it.

    The common case is a single `COUNT` and no deletes: a document with fewer revisions than
    the bound pays one extra statement per write, not a scan.
    """
    count = await session.scalar(
        select(func.count()).where(DocumentRevision.document_id == document_id)
    )
    excess = (count or 0) - max_revisions
    if excess <= 0:
        return
    doomed = (
        select(DocumentRevision.id)
        .where(DocumentRevision.document_id == document_id)
        .order_by(DocumentRevision.sequence.asc())
        .limit(excess)
    )
    await session.execute(delete(DocumentCitation).where(DocumentCitation.revision_id.in_(doomed)))
    await session.execute(delete(DocumentRevision).where(DocumentRevision.id.in_(doomed)))


async def revert_to(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    document_id: uuid.UUID,
    revision_id: uuid.UUID,
    *,
    diagram_max_characters: int,
    max_revisions: int,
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
    stored = writer_content.serialise(parsed)
    document.content = stored
    document.version += 1
    await _write_revision(
        session,
        document,
        content=stored,
        parsed=parsed,
        origin=RevisionOrigin.USER,
        owner_user_id=owner_user_id,
        # The restore is not a new citation claim: the content was verified when it was first
        # written, so its citations are copied rather than re-checked (§32.54, see
        # `_write_revision`). The schema is still validated above — a revision that fails a
        # rule added since it was written is refused as the edit it would be, never revived.
        verify=False,
        citations_from=target,
    )
    await _prune_revisions(session, document.id, max_revisions)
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
    "VersionConflictError",
    "create_document",
    "delete_document",
    "diff",
    "get_document",
    "get_revision",
    "list_documents",
    "list_revisions",
    "revert_to",
    "update_document",
]
