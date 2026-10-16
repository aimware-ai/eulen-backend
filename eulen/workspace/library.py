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

from sqlalchemy import delete, literal, select
from sqlalchemy import update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.entitlements import entitlements_for
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.chat import service as chat_service
from eulen.chat.attachments import Attachment
from eulen.chat.models import Message, MessageCitation
from eulen.knowledge import corpus, lifecycle
from eulen.knowledge.models import (
    CorpusChunk,
    CorpusDocument,
    DocumentKind,
)
from eulen.workspace import pagination
from eulen.workspace.indexing import Indexing
from eulen.workspace.models import (
    DocumentCitation,
    LibraryItem,
    LibraryItemKind,
    ReferenceImportRecord,
)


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
    limit: int = pagination.DEFAULT_PAGE_SIZE,
    cursor: pagination.Cursor | None = None,
) -> pagination.Page[LibraryItem]:
    """A flat, newest-first page of this student's Library (§16.1), and where the next starts.

    `query` matches the denormalised `title` alone — a Library item's title is what a
    student searches by, and the corpus text behind it is retrieval's own concern, not
    a second search surface duplicating it — and its `%`/`_` are literal, not wildcards.
    Ordered `(created_at, id)` descending so a page boundary never falls through the rows an
    import wrote in one instant (`workspace/pagination.py`); the filters apply to every page
    alike.
    """
    statement = select(LibraryItem).where(
        LibraryItem.user_id == owner_user_id,
        # **A removed item is not in the Library** (§16.1). Its row is kept — that is what
        # lets an identical re-upload restore it with its own ids — which is exactly why this
        # filter has to exist rather than being implied by the row's absence.
        LibraryItem.deleted_at.is_(None),
        *pagination.after(LibraryItem.created_at, LibraryItem.id, cursor),
    )
    if query:
        statement = statement.where(LibraryItem.title.ilike(_like_pattern(query), escape="\\"))
    if tag:
        statement = statement.where(LibraryItem.tags.contains([tag]))
    statement = statement.order_by(LibraryItem.created_at.desc(), LibraryItem.id.desc()).limit(
        limit + 1
    )
    found = await session.execute(statement)
    return pagination.paged(
        found.scalars().all(), limit, lambda item: pagination.Cursor(item.created_at, item.id)
    )


async def get_item(
    session: AsyncSession, owner_user_id: uuid.UUID, item_id: uuid.UUID
) -> LibraryItem:
    """One *live* item of this student's (§16.1).

    A removed item reads here exactly as an item that never existed, which is the same
    direction `corpus.chunk_texts_readable` takes and for the same reason: the removal is the
    student's own statement that this is no longer in their Library. `_locked_item` is the
    writer's counterpart and deliberately does *not* filter, because restoring one has to find
    it and removing one has to be idempotent.
    """
    found = await session.execute(
        select(LibraryItem).where(
            LibraryItem.id == item_id,
            LibraryItem.user_id == owner_user_id,
            LibraryItem.deleted_at.is_(None),
        )
    )
    item = found.scalars().first()
    if item is None:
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


async def _locked_item(
    session: AsyncSession, owner_user_id: uuid.UUID, item_id: uuid.UUID
) -> LibraryItem:
    """One of this student's items, taken with a write lock — live or removed.

    The lock is what serialises removal, restoration and erasure against each other and against
    the identical-re-upload path that takes the same row (`library.router.create_upload`): two
    requests that both observed "not removed" and then both wrote would otherwise let a
    re-upload resurrect an item a removal is clearing, or a removal outlive a restoration.
    """
    found = await session.execute(
        select(LibraryItem)
        .where(LibraryItem.id == item_id, LibraryItem.user_id == owner_user_id)
        .with_for_update()
    )
    item = found.scalars().first()
    if item is None:
        raise errors.not_found()
    return item


async def _owned_document(session: AsyncSession, document_id: uuid.UUID) -> CorpusDocument | None:
    """The corpus document a Library item owns, locked, or `None`.

    `None` is ordinary for a bookmark, which owns nothing, and for a `pinned_passage` or
    `reference_import` whose document write has not happened yet.
    """
    found = await session.execute(
        select(CorpusDocument).where(CorpusDocument.id == document_id).with_for_update()
    )
    return found.scalars().first()


async def remove_item(
    session: AsyncSession, owner_user_id: uuid.UUID, item_id: uuid.UUID
) -> LibraryItem:
    """Take a Library item — and the corpus document it owns — out of the Library (§16.1).

    **Removal hides; it does not destroy.** The item, its document, its chunks, its vectors, its
    page renders, its OCR checkpoint and every citation pointing at it all stay exactly where
    they are; one instant on each of the two rows is what takes them out of retrieval
    (`ranking.eligible`), out of the Library listing, and out of what a new citation may name
    (`corpus.chunk_texts_readable`).

    **Why not the destructive path this replaces.** It answered a request to stop *using* a
    source by deleting a hosted-OCR bill and a paid embedding run — so re-adding the same file
    paid for both again — and it cascaded into `document_citations`, leaving a Writer document's
    citations pointing at chunks that no longer existed. Keeping the rows keeps the *identity*,
    which is what makes an identical re-upload a restoration of the same records and ids rather
    than a second ingestion.

    **Idempotent**: an item already removed keeps the instant it was removed at, so a retried
    `DELETE` changes nothing. **Ownership is the lock's own predicate** — `_locked_item` raises
    `not_found` for another student's item, so no state is disclosed by a refusal.
    """
    item = await _locked_item(session, owner_user_id, item_id)
    if item.deleted_at is not None:
        return item
    at = datetime.now(UTC)
    item.deleted_at = at
    if item.kind is not LibraryItemKind.BOOKMARK:
        document = await _owned_document(session, item.id)
        if document is not None:
            document.deleted_at = at
    await session.flush()
    return item


async def restore_item(
    session: AsyncSession, owner_user_id: uuid.UUID, item_id: uuid.UUID
) -> LibraryItem:
    """Put a removed item back: **the same rows, the same ids, the same citations** (§16.1).

    Nothing is rebuilt, so nothing is re-ingested, re-OCR'd, re-embedded or re-charged — there
    is no second copy of the file to read and no second vector to write. The item and its
    document simply become live again.

    **Idempotent**, and safe to call on an item that was never removed: it returns the item
    unchanged. That is what lets the upload path call it unconditionally on a hit.

    Citations are reconnected by `_reconnect_citations` — normally a no-op, because soft
    deletion never nulled a pointer, and run anyway so the guarantee does not depend on which
    path a row came through.
    """
    item = await _locked_item(session, owner_user_id, item_id)
    if item.deleted_at is None:
        return item
    item.deleted_at = None
    if item.kind is not LibraryItemKind.BOOKMARK:
        document = await _owned_document(session, item.id)
        if document is not None:
            document.deleted_at = None
    await _reconnect_citations(session, item)
    await session.flush()
    return item


async def _reconnect_citations(session: AsyncSession, item: LibraryItem) -> int:
    """Re-point `chunk_id` at the chunk each citation snapped as its source (§16.2).

    A citation whose chunk a *destructive* removal once deleted had its `chunk_id` nulled by
    migration 0029's foreign key while `source_chunk_id` kept the provenance. Soft deletion
    nulls nothing, so this updates no rows in the ordinary case — and it runs regardless, so
    the reconnection is a property of restoration rather than of which path wrote the row. Rows
    already pointing somewhere are not matched, which is what makes it idempotent.
    """
    reconnected = await session.execute(
        sql_update(DocumentCitation)
        .where(
            DocumentCitation.chunk_id.is_(None),
            DocumentCitation.source_chunk_id.in_(
                select(CorpusChunk.id).where(CorpusChunk.document_id == item.id)
            ),
        )
        .values(chunk_id=DocumentCitation.source_chunk_id)
    )
    return int(getattr(reconnected, "rowcount", 0) or 0)


async def erase_item(
    session: AsyncSession, owner_user_id: uuid.UUID, item_id: uuid.UUID
) -> tuple[str, ...]:
    """Delete a Library item **permanently** — its data, and the bytes nothing else names.

    **The only path that destroys anything, and an operator's rather than a student's.** User
    content is retained indefinitely (§4.17), so a student asking for a source out of their
    Library gets `remove_item`, which hides and keeps. This runs only for a legitimate deletion
    request a person has decided on — a takedown, unlawful content, a verified request — through
    `python -m eulen.workspace.erase`, which records who ran it and why. No route reaches it.

    Everything the destructive path always did, and nothing less: `document_citations` pointers
    are nulled by the foreign key (the citation row and the student's own quotation survive —
    they are their content, not the source's), `message_citations` to the purged chunks go,
    chunks, chunk vectors, page vectors, page-address rows and the OCR checkpoint go, the
    document row goes, the bibliographic record backing a `reference_import` goes (so the entry
    can be imported again, §16.1), and the item row goes.

    **The stored bytes go only when nothing else names them.** User uploads are content-addressed
    (`att/<sha256>`), so two students who uploaded the same file share one object, and a stored
    page render can be shared the same way; deleting one account's item must never delete
    another's file. The check runs **after** this item's own rows are gone, so what it finds is
    another row's claim, and the keys it returns are deleted by the caller once this transaction
    has committed — a bucket delete cannot be rolled back with a database that then fails.

    **Ownership is the lock's predicate**, unchanged from every other path here. Irreversible by
    construction, so a second call finds no row and is `not_found`: the resource is gone, and
    there is nothing left to be idempotent about.
    """
    item = await _locked_item(session, owner_user_id, item_id)
    orphaned: list[str] = []
    if item.kind is not LibraryItemKind.BOOKMARK:
        orphaned.extend(await lifecycle.forget_pages(session, item.id))
        await lifecycle.purge(session, item.id)
        await session.execute(delete(CorpusDocument).where(CorpusDocument.id == item.id))
    record_id = item.source_record_id
    upload_key = item.storage_key
    await session.delete(item)
    # The item row goes first: `library_items.source_record_id` is the foreign key onto the
    # record, so deleting the record first would violate it.
    await session.flush()
    if record_id is not None:
        await session.execute(
            delete(ReferenceImportRecord).where(ReferenceImportRecord.id == record_id)
        )
        await session.flush()
    if upload_key is not None and not await _still_named(session, upload_key):
        orphaned.append(upload_key)
    return tuple(orphaned)


async def _still_named(session: AsyncSession, key: str) -> bool:
    """Whether any remaining row still names this object.

    `.objects.delete`'s precondition, asked of the content-addressed `att/` keys: the only two
    tables that ever name one are `library_items` (another item for the same bytes) and
    `attachments` (the same file sent in a chat). Nothing else in the schema holds an `att/`
    key, so two `EXISTS` probes are the whole question.
    """
    for column in (LibraryItem.storage_key, Attachment.storage_key):
        found = await session.scalar(select(literal(True)).where(column == key).limit(1))
        if found:
            return True
    return False


class NotBookmarkableError(ValueError):
    """A document that belongs to another student, and so may not be bookmarked."""


async def _bookmarkable(
    session: AsyncSession, owner_user_id: uuid.UUID, document_id: uuid.UUID
) -> CorpusDocument:
    document = await session.get(CorpusDocument, document_id)
    if document is None:
        raise errors.not_found()
    if document.licence_cleared_at is None:
        # Not cleared for a student's eyes, so not theirs to point at: a bookmark would show its
        # title, and retrieval would never serve it (`ranking.eligible`). Answered as an id that
        # names nothing, which it is, as far as any student is concerned.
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
    "erase_item",
    "get_item",
    "list_items",
    "pin_passage",
    "remove_item",
    "restore_item",
    "update",
]
