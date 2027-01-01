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
import difflib
import logging
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from itertools import accumulate
from typing import Any, Final, Literal

from pydantic import BaseModel
from sqlalchemy import ColumnElement, func, literal_column, or_, select
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import catalogue, errors
from eulen.accounts.copy import SAVED_ANSWER_TITLE
from eulen.accounts.models import User
from eulen.chat import service as chat_service
from eulen.chat.models import Message, MessageRole
from eulen.data.engine import Database
from eulen.knowledge import corpus, retraction
from eulen.knowledge import text as text_tools
from eulen.knowledge.models import CorpusChunk
from eulen.services import pagination
from eulen.workspace import exports, writer_content
from eulen.workspace.export.message_content import document_from, editable
from eulen.workspace.models import (
    Document,
    DocumentCitation,
    DocumentEditRequest,
    DocumentRevision,
    EditorKind,
    EditRequestStatus,
    LibraryItem,
    RevisionOrigin,
)
from eulen.workspace.writer_content import Citation, DocContent, HeadingBlock

logger = logging.getLogger(__name__)

TITLE_MAX_CHARACTERS: Final = 300
"""The longest title a document may carry."""

REMOVED_LIMIT: Final = 100
"""The most deleted documents listed at once, the last deleted first."""


class _Unchanged(Enum):
    """The one value that means "leave this alone", where `None` means "clear it"."""

    UNCHANGED = "unchanged"


UNCHANGED: Final = _Unchanged.UNCHANGED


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


async def _gate(
    kind: EditorKind,
    content: dict[str, Any],
    *,
    diagram_max_characters: int,
    max_content_bytes: int | None,
    carried_from: dict[str, Any] | None = None,
) -> BaseModel:
    """`writer_content.gate`, in a worker thread: serialising, the schema, the diagram and sheet
    checks are synchronous CPU work over up to the whole bound, and a large edit must never
    hold the event loop every other request shares.

    `carried_from` is the stored content an edit starts from or a copy is made of, or the
    revision a revert restores: a spreadsheet's tabs that are byte-for-byte ones it holds are
    carried over without meeting write rules they predate (`writer_content.check_sheet`); the
    ones that change meet all of them.
    """
    unchanged = (
        writer_content.unchanged_tabs(carried_from)
        if kind is EditorKind.SHEET and carried_from is not None
        else frozenset()
    )
    return await asyncio.to_thread(
        writer_content.gate,
        kind,
        content,
        diagram_max_characters=diagram_max_characters,
        max_content_bytes=max_content_bytes,
        unchanged=unchanged,
    )


async def _resolved_citations(
    session: AsyncSession, *, owner_user_id: uuid.UUID, citations: tuple[Citation, ...]
) -> dict[uuid.UUID, corpus.CitableChunk]:
    """§10.12's two checks, over every citation that still names a readable chunk.

    Unlike Chat, a failed citation here is refused outright rather than stripped and
    retried: a document is edited deliberately rather than streamed, so there is no
    student-facing answer already in flight to salvage — the honest response to a
    fabricated citation in a draft is to refuse the write and say which one.

    **Read through the reviewer's own eyes.** A citation asserts a source the student can
    stand behind, so the passage is resolved with the same tenant and licence predicates
    retrieval applies (`corpus.chunk_texts_readable`, §32.21): another student's private
    upload reads here exactly as a chunk that never existed, which is what makes
    "the quote is not in the source" the whole of what a refusal can mean.

    **A citation whose chunk is gone is absent from the result rather than refused here**, and
    that split is deliberate: whether it may be kept is a question about the *document's
    history* (has this document already cited it?) which only `_write_revision` can answer. A
    school that deleted its source must still be editable; a draft that cites something that
    never existed must not be.
    """
    if not citations:
        return {}
    chunks = await corpus.chunk_texts_readable(
        session,
        user_id=owner_user_id,
        chunk_ids=tuple(citation.chunk_id for citation in citations),
    )
    for citation in citations:
        resolved = chunks.get(citation.chunk_id)
        if resolved is None:
            continue
        if text_tools.contains(resolved.text, citation.quote) < 0:
            raise CitationVerificationError(
                f"the quoted text does not appear in chunk {citation.chunk_id}"
            )
        if citation.page is not None and citation.page != resolved.page:
            raise CitationVerificationError(
                f"page {citation.page} does not match chunk {citation.chunk_id}"
            )
    return chunks


async def _accepted_citations(
    session: AsyncSession, document_id: uuid.UUID, *, chunk_ids: Sequence[uuid.UUID]
) -> dict[tuple[uuid.UUID, str], DocumentCitation]:
    """This document's already-verified citations for `chunk_ids`, by `(chunk, quote)`.

    The document's own history is what licenses keeping a citation whose source is gone: a
    source the student has since deleted purges its chunks, and refusing the next save because
    of it would make their own document uneditable for a reason they cannot see. Keyed on the
    **snapshot's** chunk id, because the live pointer is null once the source is deleted.

    **Narrowed to the chunks actually in question**, so the read does not grow with a document's
    history — which is append-only and unbounded (`list_revisions`). Only the citations that did
    not resolve are looked up, and there are usually none.
    """
    if not chunk_ids:
        return {}
    found = await session.execute(
        select(DocumentCitation).where(
            DocumentCitation.document_id == document_id,
            or_(
                DocumentCitation.source_chunk_id.in_(tuple(chunk_ids)),
                DocumentCitation.chunk_id.in_(tuple(chunk_ids)),
            ),
        )
    )
    accepted: dict[tuple[uuid.UUID, str], DocumentCitation] = {}
    for row in found.scalars().all():
        identity = row.source_chunk_id if row.source_chunk_id is not None else row.chunk_id
        if identity is not None:
            accepted[(identity, row.quote)] = row
    return accepted


async def list_documents(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    *,
    query: str | None = None,
    course_id: uuid.UUID | None = None,
    limit: int = pagination.DEFAULT_PAGE_SIZE,
    cursor: pagination.Cursor | None = None,
) -> pagination.Page[Document]:
    """A page of this student's documents, most recently edited first, and where the next
    starts. `query` keeps those whose title or words hold it, `course_id` those for that course.

    Ordered by `(updated_at, id)`: a document edited while the student pages through moves to
    the head of the list, which is where they would look for it, and no other row is skipped or
    repeated by that."""
    statement = select(Document).where(
        Document.user_id == owner_user_id,
        Document.deleted_at.is_(None),
        *pagination.after(Document.updated_at, Document.id, cursor),
    )
    if query:
        pattern = f"%{re.sub(r'([\\%_])', r'\\\1', query)}%"
        statement = statement.where(or_(Document.title.ilike(pattern, escape="\\"), _says(pattern)))
    if course_id is not None:
        statement = statement.where(Document.course_id == course_id)
    found = await session.execute(
        statement.order_by(Document.updated_at.desc(), Document.id.desc()).limit(limit + 1)
    )
    return pagination.paged(
        found.scalars().all(),
        limit,
        lambda document: pagination.Cursor(document.updated_at, document.id),
    )


_WORDS: Final = (
    "strict $.**.text",
    "$.slides[*].title",
    "$.slides[*].bullets[*]",
    "$.slides[*].notes",
    "$.sheets[*].cells.*.value",
)
"""Where the words of a document, a deck and a spreadsheet are, as JSON paths. The first is `strict`
because `.**` in the lax default gives what is inside an array twice."""


def _says(pattern: str) -> ColumnElement[bool]:
    """Whether a document's words hold `pattern`.

    The pieces a path finds are run together before they are matched: a phrase that is half bold
    is two runs, and is still one phrase to whoever searches for it."""
    matches = []
    for path in _WORDS:
        found = func.jsonb_path_query(Document.content, literal_column(f"'{path}'::jsonpath"))
        pieces = found.table_valued("piece").render_derived()
        together = select(
            func.string_agg(pieces.c.piece.op("#>>")(sql_text("'{}'")), "")
        ).select_from(pieces)
        matches.append(together.scalar_subquery().ilike(pattern, escape="\\"))
    return or_(*matches)


async def removed_documents(
    session: AsyncSession, owner_user_id: uuid.UUID, *, limit: int = REMOVED_LIMIT
) -> Sequence[Document]:
    """The documents this student deleted and can bring back, the last deleted first."""
    found = await session.execute(
        select(Document)
        .where(Document.user_id == owner_user_id, Document.deleted_at.is_not(None))
        .order_by(Document.deleted_at.desc(), Document.id.desc())
        .limit(limit)
    )
    return found.scalars().all()


async def get_document(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    document_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> Document:
    """The student's own live document, or `not_found`.

    **`for_update` is what makes a write's version check true.** Every write reads the version it
    checks and then writes the next one; without the row lock two writes carrying the same
    `If-Match` both pass the check and the second silently replaces the first — the overwrite the
    check exists to refuse. Locked, the second waits for the first to commit, re-reads the row
    (`populate_existing`, since the caller may already hold it unlocked from an entitlement check)
    and is refused (§16.2).
    """
    document = await session.get(
        Document, document_id, with_for_update=for_update, populate_existing=for_update
    )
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
    course_id: uuid.UUID | None = None,
    copied_from: DocumentRevision | None = None,
) -> Document:
    """Create a document and its first revision, from validated content.

    `copied_from` is the revision a copy is made of, whose citations come with it as they were
    verified (`_write_revision`).

    `stored` is what the schema accepted, never the client's own dict, so a key the model
    dropped is what neither the row nor any later revision holds (§16.2).
    """
    parsed = await _gate(
        kind,
        content,
        diagram_max_characters=diagram_max_characters,
        max_content_bytes=max_content_bytes,
        carried_from=None if copied_from is None else content,
    )
    stored = _stored(parsed, max_content_bytes)
    document = Document(
        id=uuid.uuid4(),
        user_id=owner_user_id,
        kind=kind,
        title=title,
        content=stored,
        course_id=course_id,
    )
    if copied_from is None:
        await _check_references(session, owner_user_id, parsed, before=None)
    session.add(document)
    await session.flush()
    await _write_revision(
        session,
        document,
        content=stored,
        parsed=parsed,
        origin=RevisionOrigin.USER,
        owner_user_id=owner_user_id,
        verify=copied_from is None,
        citations_from=copied_from,
    )
    return document


async def copy_document(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    document_id: uuid.UUID,
    *,
    title: str,
    diagram_max_characters: int,
    max_content_bytes: int,
) -> Document:
    """A second document with the first one's content, course and citations, and a history of its
    own."""
    original = await get_document(session, owner_user_id, document_id)
    latest = await latest_revision_id(session, original.id)
    assert latest is not None  # a document is written with its first revision
    return await create_document(
        session,
        owner_user_id,
        kind=original.kind,
        title=title,
        content=original.content,
        diagram_max_characters=diagram_max_characters,
        max_content_bytes=max_content_bytes,
        course_id=original.course_id,
        copied_from=await _revision_of(session, original.id, latest),
    )


async def _check_references(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    parsed: BaseModel,
    *,
    before: dict[str, Any] | None,
) -> None:
    """Refuse a reference this document did not have before and that is not in the student's
    Library: a citation asserts a source they hold, as `_resolved_citations` says of a passage.

    One the document already had is kept when its Library item is gone, as a passage's citation is:
    removing a source must not make the document that cites it uneditable."""
    if not isinstance(parsed, DocContent):
        return
    named = writer_content.references_in(parsed)
    if named and before is not None:
        named -= writer_content.references_in(DocContent.model_validate(before))
    if not named:
        return
    held = await session.scalars(
        select(LibraryItem.id).where(
            LibraryItem.id.in_(named),
            LibraryItem.user_id == owner_user_id,
            LibraryItem.deleted_at.is_(None),
        )
    )
    missing = named - set(held)
    if missing:
        raise CitationVerificationError(f"reference {min(missing)} is not in the Library")


async def document_from_answer(
    session: AsyncSession,
    user: User,
    message_id: uuid.UUID,
    *,
    entitled: bool,
    diagram_max_characters: int,
    max_content_bytes: int,
) -> Document:
    """A new document holding one of Eulen's answers, for the student to go on with (§16.2).

    **Whoever may read the answer may keep a copy of it** (`chat.service.readable`), as with an
    export: `not_found` for an answer that is not there for them, was hidden, or has no text yet.
    The answer's structure and its verified citations become the document's
    (`export.message_content`). A citation to a source this student may not cite themselves,
    such as another member's own file in a shared conversation, or to one since deleted, keeps
    its quoted words and loses its claim of a source, as an export's does.
    """
    message = await session.get(Message, message_id)
    if (
        message is None
        or message.role is not MessageRole.ASSISTANT
        or message.deleted_at is not None
        or not message.content.strip()
    ):
        raise errors.not_found()
    thread = await chat_service.readable(session, message.thread_id, user.id, entitled=entitled)
    stored = await exports.stored_citations(session, message.id)
    citable = await corpus.chunk_texts_readable(
        session, user_id=user.id, chunk_ids=[citation.chunk_id for citation in stored]
    )
    content = await asyncio.to_thread(
        document_from,
        message.content,
        [
            citation
            for citation in stored
            if (source := citable.get(citation.chunk_id)) is not None
            and text_tools.contains(source.text, citation.quote) >= 0
            and (citation.page is None or citation.page == source.page)
        ],
    )
    course_id = (
        thread.course_id
        if thread.user_id == user.id and thread.shared_thread_id is None and catalogue.open_to(user)
        else None
    )
    heading = next(
        (block.text for block in content.blocks if isinstance(block, HeadingBlock)), None
    )
    title = heading or thread.title or SAVED_ANSWER_TITLE.resolve(user.preferred_language)
    return await create_document(
        session,
        user.id,
        kind=EditorKind.DOC,
        title=title[:TITLE_MAX_CHARACTERS],
        content=editable(content, diagram_max_characters=diagram_max_characters),
        diagram_max_characters=diagram_max_characters,
        max_content_bytes=max_content_bytes,
        course_id=course_id,
    )


async def update_document(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    document_id: uuid.UUID,
    *,
    title: str | None = None,
    content: dict[str, Any] | None = None,
    course_id: uuid.UUID | Literal[_Unchanged.UNCHANGED] | None = UNCHANGED,
    origin: RevisionOrigin = RevisionOrigin.USER,
    generation_id: uuid.UUID | None = None,
    diagram_max_characters: int,
    max_content_bytes: int,
    expected_version: int | None = None,
) -> Document:
    """Apply one edit — a student's own, or an assistant-authored suggestion — as a new
    revision (§16.2, §32.54). `course_id` files the document under a course, or under none.

    **An edit that changes nothing writes no revision.** A `PATCH` that re-sends the content
    it already had is the same document, and recording it would put a duplicate snapshot in
    the history whose only effect is to grow it.

    **Revisions are append-only and are never pruned** (§32.54). Every accepted write adds one
    and nothing removes one, so "what did this document look like an hour ago" is answerable
    for as long as the document exists — the reason §32.54 makes the history append-only rather
    than a bounded ring.

    **`expected_version` is optimistic concurrency** (§16.2). A caller that loaded the
    document at a version sends it back, and a save whose version the document has already
    moved past is refused rather than silently overwriting whatever the other device wrote.
    Absent, the check is skipped — a client that never saw the field loses nothing.

    A spreadsheet's tabs that this edit leaves as they were are carried over without meeting
    write rules they predate (`writer_content.check_sheet`); the ones it changes meet all of
    them.
    """
    document = await get_document(session, owner_user_id, document_id, for_update=True)
    if expected_version is not None and expected_version != document.version:
        raise VersionConflictError(document.id, expected_version, document.version)
    if title is not None:
        document.title = title
    if course_id is not UNCHANGED:
        document.course_id = course_id
    if content is not None:
        parsed = await _gate(
            document.kind,
            content,
            diagram_max_characters=diagram_max_characters,
            max_content_bytes=max_content_bytes,
            carried_from=document.content,
        )
        stored = _stored(parsed, max_content_bytes)
        if writer_content.differs(document.content, stored):
            await _check_references(session, owner_user_id, parsed, before=document.content)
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

    **`verify` is `True` when the content is a new claim.** Each citation is resolved against
    the corpus and its **snapshot** — the source document's id and title at this moment — is
    written beside it, so a bibliography line can still name the source after the source is
    deleted. A citation whose chunk is gone is kept only if this document already had it
    verified (`_accepted_citations`): deleting a source must not make a document uneditable,
    and it must not let a draft cite something that never existed. The history is read
    *before* this revision's own rows exist, so a revision can never vouch for itself.

    **`verify` is `False` only for a revert.** The content of an earlier revision was checked
    when it was written, and re-checking it now would refuse a student's own restore because a
    source it cited has since been deleted or superseded — the case §32.54's "reversible" has
    to survive. The citations *and their snapshots* are copied from the revision being restored
    rather than re-derived, so a passage whose source is gone keeps its quote, its title and
    the pointers the corpus already nulled — and that revision is named on the new one
    (`restored_from_revision_id`), so the history can say what a revert restored.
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
        restored_from_revision_id=citations_from.id if citations_from is not None else None,
    )
    session.add(revision)
    await session.flush()

    if isinstance(parsed, DocContent):
        if verify:
            citations = writer_content.citations_in(parsed)
            resolved = await _resolved_citations(
                session, owner_user_id=owner_user_id, citations=citations
            )
            unresolved = tuple(
                citation.chunk_id for citation in citations if citation.chunk_id not in resolved
            )
            accepted = await _accepted_citations(session, document.id, chunk_ids=unresolved)
            for citation in citations:
                session.add(_citation_row(document, revision, citation, resolved, accepted))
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
                        # The live pointer only where the source still exists; the snapshot is
                        # carried regardless, which is what a restored citation is made of.
                        chunk_id=row.chunk_id,
                        source_chunk_id=row.source_chunk_id,
                        source_document_id=row.source_document_id,
                        source_title=row.source_title,
                        quote=row.quote,
                        page=row.page,
                        verified=row.verified,
                    )
                )
        await session.flush()
    return revision


def _citation_row(
    document: Document,
    revision: DocumentRevision,
    citation: Citation,
    resolved: dict[uuid.UUID, corpus.CitableChunk],
    accepted: dict[tuple[uuid.UUID, str], DocumentCitation],
) -> DocumentCitation:
    """One citation as it is written: verified against its source, with that source snapshotted.

    A citation whose chunk no longer resolves is written from the snapshot this document
    already holds for it — the source is gone, so the live pointer is null and the title comes
    from the earlier verification. With no such history it is a claim about nothing, and the
    write is refused.
    """
    chunk = resolved.get(citation.chunk_id)
    if chunk is not None:
        return DocumentCitation(
            id=uuid.uuid4(),
            document_id=document.id,
            revision_id=revision.id,
            chunk_id=citation.chunk_id,
            source_chunk_id=citation.chunk_id,
            source_document_id=chunk.document_id,
            source_title=chunk.document_title,
            quote=citation.quote,
            page=citation.page,
            verified=True,
        )
    previous = accepted.get((citation.chunk_id, citation.quote))
    if previous is None:
        raise CitationVerificationError(f"chunk {citation.chunk_id} does not exist")
    return DocumentCitation(
        id=uuid.uuid4(),
        document_id=document.id,
        revision_id=revision.id,
        chunk_id=None,
        source_chunk_id=previous.source_chunk_id or citation.chunk_id,
        source_document_id=previous.source_document_id,
        source_title=previous.source_title,
        quote=citation.quote,
        page=citation.page,
        verified=previous.verified,
    )


@dataclass(frozen=True, slots=True)
class RevisionEntry:
    """One revision, with the request that asked for it where the assistant wrote it."""

    revision: DocumentRevision
    instruction: str | None
    """What the student asked for, in their own words, for an assistant revision; `None` for
    the student's own edit, a revert, and an assistant revision no request names."""


async def list_revisions(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    document_id: uuid.UUID,
    *,
    limit: int = pagination.DEFAULT_PAGE_SIZE,
    cursor: pagination.SequenceCursor | None = None,
) -> pagination.Page[RevisionEntry, pagination.SequenceCursor]:
    """A page of a document's history, newest first, and where the next page starts.

    **Paged, because the history is append-only and never pruned** (§32.54): a document edited
    every few seconds by autosave grows without bound, and one response holding all of it grows
    with it. Ordered by `(sequence, id)` — the per-document counter, then the id for the tie a
    counter alone cannot rule out (`pagination.SequenceCursor`).

    **Attributed in one more query per page, never one per row.** The instructions of every
    assistant revision on the page are read together (`_instructions`).
    """
    await get_document(session, owner_user_id, document_id)
    found = await session.execute(
        select(DocumentRevision)
        .where(
            DocumentRevision.document_id == document_id,
            *pagination.after_sequence(DocumentRevision.sequence, DocumentRevision.id, cursor),
        )
        .order_by(DocumentRevision.sequence.desc(), DocumentRevision.id.desc())
        .limit(limit + 1)
    )
    page = pagination.paged(
        found.scalars().all(),
        limit,
        lambda revision: pagination.SequenceCursor(revision.sequence, revision.id),
    )
    instructions = await _instructions(session, page.items)
    return pagination.Page(
        items=tuple(
            RevisionEntry(revision=revision, instruction=instructions.get(revision.id))
            for revision in page.items
        ),
        next=page.next,
    )


async def _instructions(
    session: AsyncSession, revisions: Sequence[DocumentRevision]
) -> dict[uuid.UUID, str]:
    """The instruction behind each assistant revision in `revisions`, by revision id.

    **The earliest applied request naming a revision is the one that wrote it.** A request whose
    answer changed nothing writes no revision and names the one the document already stood at
    (`latest_revision_id`), so a revision can be named by later requests than its own; the
    first is the one that made it. Only assistant revisions are looked up: a student's edit or a
    revert is never what a request asked for, even where a no-op request names it.
    """
    assistant = [
        revision.id for revision in revisions if revision.origin is RevisionOrigin.ASSISTANT
    ]
    if not assistant:
        return {}
    found = await session.execute(
        select(DocumentEditRequest.revision_id, DocumentEditRequest.instruction)
        .where(
            DocumentEditRequest.revision_id.in_(assistant),
            DocumentEditRequest.status == EditRequestStatus.APPLIED,
        )
        .order_by(
            DocumentEditRequest.revision_id,
            DocumentEditRequest.created_at,
            DocumentEditRequest.id,
        )
        .distinct(DocumentEditRequest.revision_id)
    )
    return {
        revision_id: instruction
        for revision_id, instruction in found.tuples().all()
        if revision_id is not None
    }


async def latest_revision_id(session: AsyncSession, document_id: uuid.UUID) -> uuid.UUID | None:
    """The newest revision of a document, or `None` where it has none.

    Read after an assistant edit to name the revision it produced (`drafting.draft_document`
    records it as the outcome of the request that caused it). An edit that changed nothing
    writes no revision, so this then names the revision the document already stood at — which
    is the document the request left behind. Ordered by `sequence`, the per-document counter
    every revision is numbered by, so two revisions written in one transaction still have one
    newest.
    """
    found = await session.execute(
        select(DocumentRevision.id)
        .where(DocumentRevision.document_id == document_id)
        .order_by(DocumentRevision.sequence.desc())
        .limit(1)
    )
    return found.scalars().first()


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
) -> RevisionEntry:
    """One revision's full content, for a client to inspect rather than only to revert to
    (§16.2), attributed as the list attributes it. Ownership is checked through the document, as
    every other revision read is."""
    await get_document(session, owner_user_id, document_id)
    revision = await _revision_of(session, document_id, revision_id)
    instructions = await _instructions(session, (revision,))
    return RevisionEntry(revision=revision, instruction=instructions.get(revision.id))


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
    return await asyncio.to_thread(_unified, document.kind, other, target)


MAX_LINES_WEIGHED: Final = 4_000_000
"""The most lines and pairs of equal lines a diff may weigh, about a second of work. An ordinary
edit weighs a few times its document; lines that repeat, or change every other one, multiply."""


class _WeighedMatcher(difflib.SequenceMatcher[str]):
    """A line matcher that refuses once it has weighed `MAX_LINES_WEIGHED`."""

    def __init__(self, old: list[str], new: list[str]) -> None:
        super().__init__(None, old, new)
        places = self.b2j  # type: ignore[attr-defined]
        self._weight = [0, *accumulate(1 + len(places.get(line, ())) for line in old)]
        self._weighed = 0

    def find_longest_match(
        self, alo: int = 0, ahi: int | None = None, blo: int = 0, bhi: int | None = None
    ) -> difflib.Match:
        self._weighed += self._weight[-1 if ahi is None else ahi] - self._weight[alo]
        if self._weighed > MAX_LINES_WEIGHED:
            raise writer_content.ContentTooLargeError("the revisions are too long to compare")
        return super().find_longest_match(alo, ahi, blo, bhi)


def _unified(kind: EditorKind, before: DocumentRevision, after: DocumentRevision) -> str:
    """`diff`'s text. CPU work over both revisions: call it off the event loop."""
    old, new = (
        writer_content.plain_text_of(kind, revision.content).splitlines()
        for revision in (before, after)
    )
    _WeighedMatcher(old, new).get_matching_blocks()
    return "\n".join(difflib.unified_diff(old, new, str(before.id), str(after.id), lineterm=""))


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

    **Content that was once stored is restorable whatever rules have been added since.** Every
    tab of a revision is one the document has held, so none is held to a sheet rule it predates
    (`writer_content.check_sheet`), and its citations are copied rather than re-checked
    (`_write_revision`). The schema itself is still applied: content whose shape no longer
    parses is not revived.

    The new revision names the one it restored (`restored_from_revision_id`).
    """
    document = await get_document(session, owner_user_id, document_id, for_update=True)
    target = await _revision_of(session, document.id, revision_id)
    parsed = await _gate(
        document.kind,
        target.content,
        diagram_max_characters=diagram_max_characters,
        max_content_bytes=None,
        carried_from=target.content,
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
        verify=False,
        citations_from=target,
    )
    await session.flush()
    await _read_back_updated_at(session, document)
    return document


async def verify_exportable(
    session: AsyncSession, owner_user_id: uuid.UUID, document_id: uuid.UUID, content: DocContent
) -> None:
    """Refuse to render a document carrying a citation that was never verified.

    Every write verifies what it introduces, so for a document written since then this finds
    nothing to do. What it catches is content stored before list items were checked, which can
    carry a citation nothing ever verified and which the export would print as a numbered
    source. Each citation is checked now, as a write would check it: one that still names a
    readable passage must quote it, and one that does not must be one this document already
    verified. A citation that fails is a fabricated or unauthorized source, and the export is
    refused, naming it, rather than a hand-in carrying it.

    A citation that *was* verified and whose source has since been deleted is not this: the
    document's history vouches for it, so it passes, and the export prints it from its snapshot
    (`export/references.py`).
    """
    await _check_citations(
        session, owner_user_id, document_id, writer_content.citations_in(content)
    )


async def _check_citations(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    document_id: uuid.UUID,
    citations: tuple[Citation, ...],
) -> None:
    """Every check `_write_revision` makes of a citation, without writing a row.

    One that still names a readable passage must quote it (`_resolved_citations`), and one that
    does not must be one this document already verified (`_accepted_citations`); anything else
    is refused, naming it. What an export runs before it renders and what a proposal runs before
    it is kept — the same two answers a write would give, so neither can admit what a write
    would refuse.
    """
    if not citations:
        return
    resolved = await _resolved_citations(session, owner_user_id=owner_user_id, citations=citations)
    unresolved = tuple(
        citation.chunk_id for citation in citations if citation.chunk_id not in resolved
    )
    accepted = await _accepted_citations(session, document_id, chunk_ids=unresolved)
    for citation in citations:
        if (
            citation.chunk_id not in resolved
            and (citation.chunk_id, citation.quote) not in accepted
        ):
            raise CitationVerificationError(f"chunk {citation.chunk_id} does not exist")


async def retracted_sources(
    database: Database, kind: EditorKind, content: dict[str, Any]
) -> list[uuid.UUID]:
    """The sources `content` cites that are, or are headed by, papers known to be retracted,
    by the names it cites them by: a passage's `chunk_id` and a Library reference's id (§32.166).

    Said and never refused: the document is the student's, and refusing its next save because a
    paper it cites was retracted would leave them unable to edit it.

    **Never raises, and never waits long.** It is asked once the document is stored, and a save that
    answered an error would be sent again and refused as a conflict with itself. None are named
    where it cannot be told, or not within `retraction.NOTE_SECONDS`. That limit may cancel a
    query, because this session is its own and opened when the caller's has ended.
    """
    if kind is not EditorKind.DOC:
        return []
    try:
        parsed = await asyncio.to_thread(DocContent.model_validate, content)
        chunks = {citation.chunk_id for citation in writer_content.citations_in(parsed)}
        references = writer_content.references_in(parsed)
        if not chunks and not references:
            return []
        async with asyncio.timeout(retraction.NOTE_SECONDS), database.session() as session:
            found = await session.execute(
                select(CorpusChunk.id, CorpusChunk.document_id).where(CorpusChunk.id.in_(chunks))
            )
            documents = dict(found.tuples().all())
            known = await retraction.retracted(session, {*documents.values(), *references})
    except Exception:
        logger.warning("Whether cited sources are retracted could not be read", exc_info=True)
        return []
    return sorted(
        {chunk for chunk, document in documents.items() if document in known} | (references & known)
    )


async def checked_content(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    document: Document,
    content: dict[str, Any],
    *,
    diagram_max_characters: int,
    max_content_bytes: int,
) -> dict[str, Any]:
    """`content` as `update_document` would store it, having passed every check that write
    makes — or the refusal that write would raise — with nothing written.

    What a proposal is held to before it is kept (`drafting.propose_document`): the gate and
    the size bound, with the document's own tabs carried as a write carries them, and every
    citation checked against the corpus and the document's history (`_check_citations`). A
    proposal that passes is one an accept can write; the accept still runs the write's own
    checks, because a source can be deleted between the two.
    """
    parsed = await _gate(
        document.kind,
        content,
        diagram_max_characters=diagram_max_characters,
        max_content_bytes=max_content_bytes,
        carried_from=document.content,
    )
    stored = _stored(parsed, max_content_bytes)
    if isinstance(parsed, DocContent):
        await _check_references(session, owner_user_id, parsed, before=document.content)
        await _check_citations(
            session, owner_user_id, document.id, writer_content.citations_in(parsed)
        )
    return stored


async def delete_document(
    session: AsyncSession, owner_user_id: uuid.UUID, document_id: uuid.UUID
) -> None:
    """§4.6's soft delete: the document is hidden and kept, and `restore_document` brings it
    back."""
    document = await get_document(session, owner_user_id, document_id)
    document.deleted_at = datetime.now(UTC)
    await session.flush()


async def restore_document(
    session: AsyncSession, owner_user_id: uuid.UUID, document_id: uuid.UUID
) -> Document:
    """Bring back the student's own deleted document — the undo of `delete_document`.

    **A delete is a hide** (§4.6), and nothing purges a deleted document: user content is kept
    indefinitely (`AIMWARE_CONCEPT.md` §4.17), so there is no window after which an undo stops
    working. Restoring a document that is not deleted is the same document, returned unchanged,
    so a client that retries an undo after the first one landed is answered rather than refused.
    A document that is not this student's, or never existed, is `not_found`, as every read is.

    Its content, version and history are exactly what they were; only `deleted_at` is cleared,
    which `updated_at` records like any other change to the row.
    """
    document = await session.get(Document, document_id, with_for_update=True)
    if document is None or document.user_id != owner_user_id:
        raise errors.not_found()
    if document.deleted_at is not None:
        document.deleted_at = None
        await session.flush()
        await _read_back_updated_at(session, document)
    return document


__all__ = [
    "UNCHANGED",
    "CitationVerificationError",
    "RevisionEntry",
    "VersionConflictError",
    "checked_content",
    "copy_document",
    "create_document",
    "delete_document",
    "diff",
    "get_document",
    "get_revision",
    "latest_revision_id",
    "list_documents",
    "list_revisions",
    "removed_documents",
    "restore_document",
    "revert_to",
    "update_document",
    "verify_exportable",
]
