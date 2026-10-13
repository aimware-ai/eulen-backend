"""The Library service: flat, searchable, taggable — search-first, never a folder tree
(§16.1).

**Three ways a `library_items` row is born**, and this module owns all three write paths
beyond the upload one (`ingestion.py` owns that, because it is asynchronous):

- `create_bookmark` — a pointer at a document already in the corpus, never a copy.
- `pin_passage` — a specific chat citation, copied into a new personal document.
- Reference-manager import lands its own rows through
  `reference_manager/service.py`, which this module does not call.

**A bookmark never crosses tenancy.** A student may only bookmark a document that is
either unowned (book/paper/web) or their own — never another student's personal upload,
which `_bookmarkable` refuses before a row is written.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.entitlements import entitlements_for
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.chat import service as chat_service
from eulen.chat.models import Message, MessageCitation
from eulen.knowledge import corpus, lifecycle
from eulen.knowledge.models import (
    CorpusChunk,
    CorpusDocument,
    DocumentKind,
)
from eulen.workspace.indexing import Indexing
from eulen.workspace.models import LibraryItem, LibraryItemKind, ReferenceImportRecord


def _like_pattern(query: str) -> str:
    """`query` as a `LIKE` pattern with its own wildcards escaped (§16.1).

    A student searching for `100%` or `a_b` means those characters literally; unescaped, `%`
    matches any run of characters and `_` any single one, so the search quietly returns rows
    the student did not ask for. The backslash is escaped first, so it cannot escape this
    function's own escaping.
    """
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


async def list_items(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    *,
    query: str | None = None,
    tag: str | None = None,
    limit: int = 50,
    before: datetime | None = None,
) -> tuple[LibraryItem, ...]:
    """A flat, newest-first page of this student's Library (§16.1).

    `query` matches the denormalised `title` alone — a Library item's title is what a
    student searches by, and the corpus text behind it is retrieval's own concern, not
    a second search surface duplicating it — and its `%`/`_` are literal, not wildcards.
    """
    statement = select(LibraryItem).where(LibraryItem.user_id == owner_user_id)
    if query:
        statement = statement.where(LibraryItem.title.ilike(_like_pattern(query), escape="\\"))
    if tag:
        statement = statement.where(LibraryItem.tags.contains([tag]))
    if before is not None:
        statement = statement.where(LibraryItem.created_at < before)
    statement = statement.order_by(LibraryItem.created_at.desc()).limit(limit)
    found = await session.execute(statement)
    return tuple(found.scalars().all())


async def get_item(
    session: AsyncSession, owner_user_id: uuid.UUID, item_id: uuid.UUID
) -> LibraryItem:
    item = await session.get(LibraryItem, item_id)
    if item is None or item.user_id != owner_user_id:
        raise errors.not_found()
    return item


async def update(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    item_id: uuid.UUID,
    *,
    tags: tuple[str, ...] | None = None,
    note: str | None = None,
) -> LibraryItem:
    """Edit a Library item's own metadata — never the document behind it."""
    item = await get_item(session, owner_user_id, item_id)
    if tags is not None:
        item.tags = list(tags)
    if note is not None:
        item.note = note
    await session.flush()
    return item


async def delete_item(
    session: AsyncSession, owner_user_id: uuid.UUID, item_id: uuid.UUID
) -> tuple[str, ...]:
    """Remove a Library item, and the corpus document it owns, if any.

    A bookmark owns nothing — removing it only removes the pointer. Every other kind
    owns a `corpus_documents` row, and removing the item removes that document's chunks,
    embeddings and the document itself, so no orphaned personal content lingers in the
    corpus after its Library entry is gone.

    **Returns the page renders nothing else names any more**, for the caller to delete from
    storage once this transaction has committed. They are derived data, made by OCR from the
    student's file and addressed by nothing but this document, so they go with it; content
    addressing shares an object between documents scanned from the same pages, so a render is
    returned only when no other page address still points at it. **The student's own upload is
    not among them**: §4.6 decides that user content is retained indefinitely and that no
    request path deletes it (confirmed by the founders, 2026-10-12), and `purge` already goes as
    far as a data-ownership request can without reopening that — the text, vectors, citations
    and OCR checkpoint stop existing.
    """
    item = await get_item(session, owner_user_id, item_id)
    orphaned: list[str] = []
    if item.kind is not LibraryItemKind.BOOKMARK:
        orphaned.extend(await lifecycle.forget_pages(session, item.id))
        # Purged, not superseded (`knowledge/lifecycle.py`). The student asked for their own
        # content to stop existing, so retaining the chunks to keep an old citation
        # resolvable would answer a data-ownership request with a retention guarantee.
        # `purge` takes the citations with the chunks, which is what this path could not do
        # before: deleting a chunk a released answer had cited raised a foreign-key
        # violation and the removal failed outright (`eval/thinking/REPORT.md` §3.6). A Writer
        # document that cited one of these chunks keeps its citation row, whose `chunk_id` the
        # schema now nulls rather than the row being lost (migration 0024).
        await lifecycle.purge(session, item.id)
        await session.execute(delete(CorpusDocument).where(CorpusDocument.id == item.id))
    await session.delete(item)
    # A `reference_import` item owns its bibliographic record, and the record goes with it.
    # Kept, it counted the entry as a duplicate on the next sync (`reference_manager/service.
    # _existing` reads records, not items) and held the row's full `raw_metadata` the student
    # had asked to be rid of — so a deleted entry could never be imported again. Deleted
    # through the ORM so the unit of work orders it after the item that references it.
    if item.source_record_id is not None:
        record = await session.get(ReferenceImportRecord, item.source_record_id)
        if record is not None:
            await session.delete(record)
    await session.flush()
    return tuple(orphaned)


class NotBookmarkableError(ValueError):
    """A document that belongs to another student, and so may not be bookmarked."""


async def _bookmarkable(
    session: AsyncSession, owner_user_id: uuid.UUID, document_id: uuid.UUID
) -> CorpusDocument:
    document = await session.get(CorpusDocument, document_id)
    if document is None:
        raise errors.not_found()
    if document.owner_user_id is not None and document.owner_user_id != owner_user_id:
        raise NotBookmarkableError(str(document_id))
    return document


async def create_bookmark(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    *,
    document_id: uuid.UUID,
    tags: tuple[str, ...] = (),
    note: str | None = None,
) -> LibraryItem:
    """Point at an existing corpus document, never a copy of it (§16.1)."""
    document = await _bookmarkable(session, owner_user_id, document_id)
    item = LibraryItem(
        id=uuid.uuid4(),
        user_id=owner_user_id,
        kind=LibraryItemKind.BOOKMARK,
        title=document.title,
        tags=list(tags),
        note=note,
        bookmarked_document_id=document.id,
    )
    session.add(item)
    await session.flush()
    return item


class CitationNotOwnedError(ValueError):
    """A citation this student may not pin: one in a conversation they cannot read, or one
    quoting another student's own material."""


async def _owned_citation(
    session: AsyncSession, owner_user_id: uuid.UUID, message_citation_id: uuid.UUID
) -> tuple[CorpusChunk, CorpusDocument]:
    """A cited passage this student may keep (§16.1, §16.5.1).

    **Any citation in a conversation they can read**, not only in threads they created: a
    member reading an answer in a shared thread has the same use for its sources as the
    student who asked. Read from their live plan, as reading is.

    **Never another student's own material.** A shared answer may quote a participant's
    private upload they explicitly brought to the group; the group saw the quoted span, but
    pinning copies the whole passage into a new document of the pinner's own, which would
    hand them text its owner never showed them.
    """
    citation = await session.get(MessageCitation, message_citation_id)
    if citation is None:
        raise errors.not_found()
    message = await session.get(Message, citation.message_id)
    if message is None:  # pragma: no cover — a citation always has its message
        raise errors.not_found()
    subscription = await resolve_subscription(session, owner_user_id)
    try:
        await chat_service.readable(
            session,
            message.thread_id,
            owner_user_id,
            entitled=entitlements_for(subscription).study_group_membership,
        )
    except errors.ApiError as refused:
        raise CitationNotOwnedError(str(message_citation_id)) from refused
    chunk = await session.get(CorpusChunk, citation.chunk_id)
    if chunk is None:
        raise errors.not_found()
    source_document = await session.get(CorpusDocument, chunk.document_id)
    if source_document is None:  # pragma: no cover — a chunk always has its document
        raise errors.not_found()
    if source_document.owner_user_id not in (None, owner_user_id):
        raise CitationNotOwnedError(str(message_citation_id))
    return chunk, source_document


async def pin_passage(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    *,
    message_citation_id: uuid.UUID,
    tags: tuple[str, ...] = (),
    note: str | None = None,
    english_configuration: str,
    arabic_configuration: str,
    indexing: Indexing | None = None,
) -> LibraryItem:
    """Save one cited passage as a new, personal document — never the whole source
    (§16.1).

    Copies the chunk's own text and **neither its page nor its `bbox`**: a highlight
    rectangle addresses a rendered page image of the *original* document, and this new
    document has no page image of its own for it to point at.

    Neither rather than the page alone, because §10.4 makes `(document_id, page, bbox)`
    the addressing primitive and the schema's own check constraint holds the two together
    (§32.38) — a page whose rectangle was lost addresses nothing and cannot satisfy
    §10.12's second check. A pinned passage is therefore an unpaginated chunk of its own
    document, and the original's page survives on `message_citations` where it is still
    checkable.

    Embedded through `indexing`, charged to the student who pinned it
    (`eulen.workspace.indexing`); without it the passage is lexically rankable only.
    """
    chunk, source_document = await _owned_citation(session, owner_user_id, message_citation_id)

    document_id = uuid.uuid4()
    document = await corpus.add_document(
        session,
        kind=DocumentKind.USER_UPLOAD,
        title=source_document.title,
        language=source_document.language,
        licence_cleared_at=datetime.now(UTC),
        owner_user_id=owner_user_id,
        document_id=document_id,
    )
    written = await corpus.add_chunk(
        session,
        document,
        body=chunk.text,
        order_index=0,
        english_configuration=english_configuration,
        arabic_configuration=arabic_configuration,
    )
    if indexing is not None:
        await indexing.embed(session, (written,))

    item = LibraryItem(
        id=document_id,
        user_id=owner_user_id,
        kind=LibraryItemKind.PINNED_PASSAGE,
        title=source_document.title,
        tags=list(tags),
        note=note,
        source_document_id=source_document.id,
        source_chunk_id=chunk.id,
    )
    session.add(item)
    await session.flush()
    return item


__all__ = [
    "CitationNotOwnedError",
    "NotBookmarkableError",
    "create_bookmark",
    "delete_item",
    "get_item",
    "list_items",
    "pin_passage",
    "update",
]
