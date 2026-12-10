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
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Final, Literal

from sqlalchemy import delete, func, literal, or_, select
from sqlalchemy import update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from eulen.accounts import errors
from eulen.accounts.entitlements import entitlements_for
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.chat import service as chat_service
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.chat.models import Message, MessageCitation
from eulen.data.locks import lock_content_address
from eulen.knowledge import corpus, lifecycle
from eulen.knowledge.models import (
    CorpusChunk,
    CorpusDocument,
    CorpusDocumentReferences,
    DocumentKind,
)
from eulen.services import pagination
from eulen.workspace.bibliography import author_name
from eulen.workspace.indexing import Indexing
from eulen.workspace.models import (
    DocumentCitation,
    LibraryIngestStatus,
    LibraryItem,
    LibraryItemKind,
    ReferenceImportRecord,
)

MAX_LISTED_TAGS: Final = 200
"""The most tags `tag_counts` returns: enough for every tag a real Library carries (one item
holds at most twenty), and a bound on a response whose size would otherwise be the student's to
choose."""


class _Unchanged(Enum):
    UNCHANGED = "unchanged"


UNCHANGED: Final = _Unchanged.UNCHANGED
"""`update`'s "leave this field as it is" — distinct from `None`, which clears a note."""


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
    kinds: Collection[LibraryItemKind] = (),
    limit: int = pagination.DEFAULT_PAGE_SIZE,
    cursor: pagination.Cursor | None = None,
) -> pagination.Page[LibraryItem]:
    """A flat, newest-first page of this student's Library (§16.1), and where the next starts.

    `query` matches, case-insensitively and as a substring, what the student wrote or sees on
    the item: its title, its note, or any one of its tags — each tag on its own, so a query never
    matches across the boundary between two tags. The corpus text behind an item is retrieval's
    own concern, not a second search surface duplicating it. Its `%`/`_` are literal, not
    wildcards. `tag` is one exact tag, and `kinds`, where given, the kinds an item may be.
    Ordered `(created_at, id)` descending so a page boundary never falls through the rows an
    import wrote in one instant (`services/pagination.py`); the filters apply to every page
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
        pattern = _like_pattern(query)
        one_tag = func.unnest(LibraryItem.tags).table_valued("value").render_derived()
        statement = statement.where(
            or_(
                LibraryItem.title.ilike(pattern, escape="\\"),
                LibraryItem.note.ilike(pattern, escape="\\"),
                select(literal(1))
                .select_from(one_tag)
                .where(one_tag.c.value.ilike(pattern, escape="\\"))
                .exists(),
            )
        )
    if tag:
        statement = statement.where(LibraryItem.tags.contains([tag]))
    if kinds:
        statement = statement.where(LibraryItem.kind.in_(tuple(kinds)))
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
    title: str | None = None,
    note: str | Literal[_Unchanged.UNCHANGED] | None = UNCHANGED,
) -> LibraryItem:
    """Edit a Library item's own metadata — never the document behind it.

    `tags` and `title` change where given. `note` changes where it is anything but
    `UNCHANGED`: a note, or `None` (or an empty one) to clear it, stored as `None` either way so a
    cleared note reads one way.

    **The title is the item's, not its document's.** Retrieval, a citation and a pinned passage's
    `source_title` keep naming the document by its own title; this is what the student's Library
    list shows and searches by (§16.1)."""
    item = await get_item(session, owner_user_id, item_id)
    if tags is not None:
        item.tags = list(tags)
    if title is not None:
        item.title = title
    if note is not UNCHANGED:
        item.note = note or None
    await session.flush()
    return item


async def tag_counts(session: AsyncSession, owner_user_id: uuid.UUID) -> list[tuple[str, int]]:
    """Every tag on this student's live items, with how many items carry it (§16.1).

    Most-used first, then by name, so the order is total and stable; at most `MAX_LISTED_TAGS`.
    A removed item's tags are not counted — it is not in the Library."""
    one_tag = func.unnest(LibraryItem.tags).label("name")
    tagged = (
        select(one_tag)
        .where(LibraryItem.user_id == owner_user_id, LibraryItem.deleted_at.is_(None))
        .subquery()
    )
    uses = func.count().label("uses")
    found = await session.execute(
        select(tagged.c.name, uses)
        .group_by(tagged.c.name)
        .order_by(uses.desc(), tagged.c.name.asc())
        .limit(MAX_LISTED_TAGS)
    )
    return [(str(row.name), int(row.uses)) for row in found]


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


SaveOutcome = Literal["created", "existing", "restored"]
"""What saving a source or a passage did: wrote a new item, found the student's live one, or
put back the one they had removed."""


@dataclass(frozen=True, slots=True)
class Saved:
    """One bookmark or pin, and whether it is new."""

    item: LibraryItem
    outcome: SaveOutcome


async def _already_saved(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    kind: LibraryItemKind,
    target: uuid.UUID,
) -> Saved | None:
    """The student's item of `kind` for `target` — live, or else removed and now restored.

    **Serialised on `(student, kind, target)` before the read** (`data/locks.py`), in the
    transaction that will insert where nothing is found: two simultaneous saves of one source both
    reading "not saved" is the race this closes, and the second instead finds the first's row. A
    lock rather than a unique index because the rows this predates may already hold duplicates —
    neither door deduplicated before — and an index could not be built over them without deleting
    a student's own items; where there are several, the live one, then the newest, is the answer.

    Taken with the row's write lock, so a concurrent removal or restoration of the same item waits
    for this to decide.
    """
    await lock_content_address(session, str(owner_user_id), kind.value, str(target))
    column = (
        LibraryItem.bookmarked_document_id
        if kind is LibraryItemKind.BOOKMARK
        else LibraryItem.source_chunk_id
    )
    found = await session.execute(
        select(LibraryItem)
        .where(LibraryItem.user_id == owner_user_id, LibraryItem.kind == kind, column == target)
        .order_by(
            LibraryItem.deleted_at.is_not(None), LibraryItem.created_at.desc(), LibraryItem.id
        )
        .limit(1)
        .with_for_update()
    )
    item = found.scalars().first()
    if item is None:
        return None
    if item.deleted_at is None:
        return Saved(item=item, outcome="existing")
    return Saved(item=await restore_item(session, owner_user_id, item.id), outcome="restored")


async def create_bookmark(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    *,
    document_id: uuid.UUID,
    tags: tuple[str, ...] = (),
    note: str | None = None,
) -> Saved:
    """Point at an existing corpus document, never a copy of it (§16.1).

    **One bookmark per document per student.** Bookmarking a document the student already has
    bookmarked answers with that item, unchanged — its tags and note are the student's own and a
    second tap is not an edit — and one they removed is put back (`_already_saved`)."""
    document = await _bookmarkable(session, owner_user_id, document_id)
    saved = await _already_saved(session, owner_user_id, LibraryItemKind.BOOKMARK, document.id)
    if saved is not None:
        return saved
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
    return Saved(item=item, outcome="created")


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
) -> Saved:
    """Save one cited passage as a new, personal document — never the whole source
    (§16.1).

    **One pin per passage per student.** A citation whose chunk the student already has pinned
    answers with that item, unchanged, and one they removed is put back (`_already_saved`) — keyed
    on the source chunk rather than the citation, because two answers quoting one passage are one
    passage. Nothing is written or embedded on either path, so nothing is charged.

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
    saved = await _already_saved(session, owner_user_id, LibraryItemKind.PINNED_PASSAGE, chunk.id)
    if saved is not None:
        return saved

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
    return Saved(item=item, outcome="created")


# ------------------------------------------------------- the file a citation quotes ---


CitedSourceKind = Literal["library_item", "attachment"]
"""Which of the student's two doors a cited file came in through, and so which read signs its
URL: `GET /v1/library/items/{id}` or `GET /v1/attachments/{id}`."""


@dataclass(frozen=True, slots=True)
class CitedSource:
    """The viewer's own file behind one verified citation, and where in it the passage is."""

    kind: CitedSourceKind
    id: uuid.UUID
    """The Library item's or the attachment's id, which is the cited corpus document's id."""
    mime: str
    """The file's own type, as the item or the attachment records it."""
    page: int | None
    bbox: dict[str, float] | None
    quote: str
    char_start: int
    char_end: int


async def cited_source(
    session: AsyncSession, viewer_id: uuid.UUID, citation_id: uuid.UUID, *, entitled: bool
) -> CitedSource:
    """The student's own file a verified citation quotes, for reading it at the passage (§6.2).

    **Why this exists.** §6.2 promises "exactly where the claim came from", and for a
    born-digital upload no page is rendered (`knowledge/ingestion/upload.py`
    `_store_page_images`: the student's own file is what a highlight is drawn over), so
    `GET /v1/citations/{id}/page` has nothing to serve. The file is the page: a client opens
    it at `page` and draws `bbox` over it. This says which file, and nothing that would let
    anyone read it — the URL is signed by the item's or the attachment's own read, after that
    read's own ownership check.

    **Here rather than in `chat`**, beside `chat.service.cited_page_image`, because the answer
    turns on `library_items`, and `chat` sits beneath `workspace` (`pyproject.toml`'s `layers`
    contract) — the direction `_owned_citation` already reads citations in.

    **The viewer's own files only.** A shared answer may quote another participant's private
    upload; the group saw the quoted span, not the file (`cited_page_image`'s rule, and
    `_owned_citation`'s). A book or any other document nobody owns has no file a student
    holds, so it is refused too; its page, where one was rendered, is `/page`'s.

    **Only a file the student can open now**: a live, ready Library upload, or a ready
    attachment of theirs. A removed Library item hides its document (`remove_item`), so the
    document's own `deleted_at` refuses both doors at once — including an attachment whose
    duplicate migration 0034 hid. A Library item is preferred where both rows somehow name
    one document, since the Library is where the student keeps it. A superseded chunk is not
    refused: both doors' files are immutable and content-addressed, so its rectangle still
    describes the bytes the student holds.

    Every refusal is `not_found`, so a prober learns nothing from which they got (§21.2), except
    `readable`'s own `not_entitled` for a thread that visibly exists to a member whose plan no
    longer admits them (§16.5) — the answer the thread itself gives them.
    """
    found = await session.execute(
        select(
            MessageCitation.message_id,
            MessageCitation.quote,
            MessageCitation.char_start,
            MessageCitation.char_end,
            CorpusChunk.document_id,
            CorpusChunk.page,
            CorpusChunk.bbox,
        )
        .join(CorpusChunk, CorpusChunk.id == MessageCitation.chunk_id)
        .join(CorpusDocument, CorpusDocument.id == CorpusChunk.document_id)
        .where(
            MessageCitation.id == citation_id,
            MessageCitation.verified.is_(True),
            CorpusDocument.owner_user_id == viewer_id,
            CorpusDocument.deleted_at.is_(None),
        )
    )
    row = found.first()
    if row is None:
        raise errors.not_found()
    message = await session.get(Message, row.message_id)
    if message is None or message.deleted_at is not None:
        raise errors.not_found()
    await chat_service.readable(session, message.thread_id, viewer_id, entitled=entitled)

    kind: CitedSourceKind
    mime = await session.scalar(
        select(LibraryItem.mime).where(
            LibraryItem.id == row.document_id,
            LibraryItem.user_id == viewer_id,
            LibraryItem.kind == LibraryItemKind.UPLOAD,
            LibraryItem.deleted_at.is_(None),
            LibraryItem.ingest_status == LibraryIngestStatus.READY,
            LibraryItem.storage_key.is_not(None),
            LibraryItem.mime.is_not(None),
        )
    )
    if mime is not None:
        kind = "library_item"
    else:
        mime = await session.scalar(
            select(Attachment.mime).where(
                Attachment.id == row.document_id,
                Attachment.owner_user_id == viewer_id,
                Attachment.ingest_status == IngestStatus.READY,
            )
        )
        if mime is None:
            raise errors.not_found()
        kind = "attachment"
    return CitedSource(
        kind=kind,
        id=row.document_id,
        mime=mime,
        page=row.page,
        bbox=dict(row.bbox) if row.bbox is not None else None,
        quote=row.quote,
        char_start=row.char_start,
        char_end=row.char_end,
    )


# ------------------------------------------------------------- what an item carries ---


@dataclass(frozen=True, slots=True)
class Passage:
    """A pinned passage's words, and where they came from."""

    text: str
    page: int | None
    """The 1-based page the source chunk starts on — the page a chat citation of that passage
    names — or null where the source has no pages or the chunk is gone."""
    source_title: str


@dataclass(frozen=True, slots=True)
class Reference:
    """An imported entry's bibliographic record, as the student's reference manager gave it."""

    authors: tuple[str, ...]
    year: int | None
    venue: str | None
    doi: str | None
    url: str | None
    item_type: str | None


@dataclass(frozen=True, slots=True)
class Details:
    """What an item's Library entry shows beyond its own row (§16.1)."""

    passage: Passage | None = None
    reference: Reference | None = None
    has_references: bool = False
    """Whether a reference list is stored for the item's document, i.e. whether
    `GET /v1/library/items/{id}/references` has one to give."""


async def details(session: AsyncSession, items: Sequence[LibraryItem]) -> dict[uuid.UUID, Details]:
    """`Details` for every item in `items`, in three queries whatever their number.

    A page of the Library is rendered at once, so this reads by the page — one query for the
    pinned passages, one for the imported records, one for the stored reference lists — rather
    than per item, which would be a page of round trips on the Library's busiest read.

    **Nothing here reaches past what the student already has.** A pinned passage's text and title
    are its own document's (the copy made when it was pinned, `pin_passage`); the source chunk is
    read for its page number alone.
    """
    if not items:
        return {}
    pinned = [item.id for item in items if item.kind is LibraryItemKind.PINNED_PASSAGE]
    records = [
        item.source_record_id
        for item in items
        if item.kind is LibraryItemKind.REFERENCE_IMPORT and item.source_record_id is not None
    ]
    owning = [item.id for item in items if item.kind is not LibraryItemKind.BOOKMARK]

    passages: dict[uuid.UUID, Passage] = {}
    if pinned:
        source = aliased(CorpusChunk)
        found = await session.execute(
            select(CorpusChunk.document_id, CorpusChunk.text, CorpusDocument.title, source.page)
            .join(CorpusDocument, CorpusDocument.id == CorpusChunk.document_id)
            .join(LibraryItem, LibraryItem.id == CorpusChunk.document_id)
            .outerjoin(source, source.id == LibraryItem.source_chunk_id)
            .where(CorpusChunk.document_id.in_(pinned))
            .order_by(CorpusChunk.document_id, CorpusChunk.order_index)
        )
        for row in found:
            passages.setdefault(
                row.document_id,
                Passage(text=row.text, page=row.page, source_title=row.title),
            )

    references: dict[uuid.UUID, Reference] = {}
    if records:
        found_records = await session.execute(
            select(ReferenceImportRecord).where(ReferenceImportRecord.id.in_(records))
        )
        for record in found_records.scalars():
            names = (author_name(author) for author in record.authors)
            references[record.id] = Reference(
                authors=tuple(name for name in names if name),
                year=record.year,
                venue=record.venue,
                doi=record.doi,
                url=record.url,
                item_type=record.item_type,
            )

    with_references: set[uuid.UUID] = set()
    if owning:
        found_lists = await session.execute(
            select(CorpusDocumentReferences.document_id).where(
                CorpusDocumentReferences.document_id.in_(owning),
                func.jsonb_array_length(CorpusDocumentReferences.entries) > 0,
            )
        )
        with_references = set(found_lists.scalars())

    return {
        item.id: Details(
            passage=passages.get(item.id),
            reference=references.get(item.source_record_id)
            if item.source_record_id is not None
            else None,
            has_references=item.id in with_references,
        )
        for item in items
    }


__all__ = [
    "MAX_LISTED_TAGS",
    "UNCHANGED",
    "CitationNotOwnedError",
    "CitedSource",
    "CitedSourceKind",
    "Details",
    "NotBookmarkableError",
    "Passage",
    "Reference",
    "SaveOutcome",
    "Saved",
    "cited_source",
    "create_bookmark",
    "details",
    "erase_item",
    "get_item",
    "list_items",
    "pin_passage",
    "remove_item",
    "restore_item",
    "tag_counts",
    "update",
]
