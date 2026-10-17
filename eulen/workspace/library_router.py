"""§26.2's Library routes (§16.1): a flat, searchable, taggable list; a presigned upload
exactly like an attachment's; bookmarking a source without copying it; pinning a passage
out of a chat answer.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Annotated, Final

from fastapi import APIRouter, Header, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.credits import refusal_error
from eulen.accounts.dependencies import (
    ConsumingPrincipalDep,
    PrincipalDep,
    enforce_workload_limit,
)
from eulen.accounts.dependencies import runtime_of as accounts_runtime_of
from eulen.accounts.metering import Action
from eulen.accounts.storage import require_room
from eulen.accounts.subscriptions import Subscription
from eulen.data.locks import lock_content_address
from eulen.data.objects import StoragePrefix, content_addressed_key
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.knowledge.ingestion.metering import one_page_hold
from eulen.knowledge.ingestion.registry import by_mime
from eulen.knowledge.ingestion.upload import IngestErrorReason
from eulen.worker import queue_for
from eulen.workspace import library, pagination
from eulen.workspace.models import LibraryIngestStatus, LibraryItem, LibraryItemKind
from eulen.workspace.reference_export import (
    ReferenceFormat,
    ReferenceList,
    render,
    stored_references,
)
from eulen.workspace.runtime import runtime_of

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["library"])

INGEST_LIBRARY_ITEM_JOB = "ingest_library_item"
_DIGEST_PATTERN = r"^[0-9a-f]{64}$"

MAX_TAGS: Final = 20
"""The most tags one Library item may carry.

§16.1's organisation is flat and tag-first: a tag set is what a student types into a box,
not a taxonomy, and twenty is generous for one item. The bound is here rather than on the
array column because Postgres will store whatever the application allows into
`models.LibraryItem.tags` — an unbounded list was arbitrary text reaching a column nothing
judged."""

MAX_TAG_CHARACTERS: Final = 100
"""A single tag's ceiling — and the search parameter's, so a filter cannot be arbitrarily
longer than any value it could match.

Matches the shortest user-authored label bound in the codebase, a chart category
(`workspace/diagrams.Chart.categories`, `max_length=100`), because a tag is the same kind of
thing: a word a student types to find something again."""

MAX_NOTE_CHARACTERS: Final = 1_000
"""A Library note's ceiling — the same bound an operator's study-group report note carries
(`agent.schemas.MAX_NOTE_CHARACTERS`), being the same kind of thing: one student's own
sentence about why a saved item matters."""

Tag = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TAG_CHARACTERS)
]
"""One tag, as a student writes it: trimmed, non-empty, bounded.

The trim keeps `" bio "` and `"bio"` one tag rather than two rows nothing can find; the
floor refuses the blank tag that would render as an unnamed chip. The whole set is replaced
on every write (`library.update`), so these bounds apply to the set as sent."""

Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=MAX_NOTE_CHARACTERS)]
"""One note: trimmed and bounded, with no floor.

On the edit door, absence means "leave the note as it is" — so the empty string stays the way
a client clears one, and stays accepted. On the two creation doors it is simply a note that
is not there."""


class LibraryItemResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    kind: LibraryItemKind
    title: str
    tags: tuple[str, ...]
    note: str | None = None
    ingest_status: str | None = None
    error_reason: str | None = None
    bookmarked_document_id: uuid.UUID | None = None
    upload: dict[str, str] | None = None


def _response(item: LibraryItem, *, upload: dict[str, str] | None = None) -> LibraryItemResponse:
    return LibraryItemResponse(
        id=item.id,
        kind=item.kind,
        title=item.title,
        tags=tuple(item.tags),
        note=item.note,
        ingest_status=item.ingest_status.value if item.ingest_status is not None else None,
        error_reason=item.error_reason,
        bookmarked_document_id=item.bookmarked_document_id,
        upload=upload,
    )


@router.get("/library/items", summary="Search the Library")
async def list_library_items(
    request: Request,
    response: Response,
    principal: PrincipalDep,
    query: Annotated[str | None, Query()] = None,
    tag: Annotated[str | None, Query(max_length=MAX_TAG_CHARACTERS)] = None,
    limit: pagination.Limit = pagination.DEFAULT_PAGE_SIZE,
    cursor: pagination.CursorParameter = None,
) -> list[LibraryItemResponse]:
    """A page of the Library, newest first. The next page, if there is one, is announced on
    the `Link` and `X-Next-Cursor` headers (`workspace/pagination.py`)."""
    position = pagination.parse(cursor)
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        page = await library.list_items(
            session, principal.user_id, query=query, tag=tag, limit=limit, cursor=position
        )
        session.expunge_all()
    pagination.announce(request, response, page.next)
    return [_response(item) for item in page.items]


class UploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str = Field(min_length=1, max_length=255)
    mime: str = Field(min_length=1, max_length=255)
    bytes: int = Field(gt=0)
    sha256: str = Field(pattern=_DIGEST_PATTERN)
    tags: tuple[Tag, ...] = Field(default=(), max_length=MAX_TAGS)


@router.post(
    "/library/items/upload", status_code=status.HTTP_201_CREATED, summary="Open a Library upload"
)
async def create_upload(
    request: Request,
    principal: ConsumingPrincipalDep,
    body: UploadRequest,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> LibraryItemResponse:
    """A presigned Library upload — the same shape and the same discipline
    `POST /v1/attachments` uses (§7.6, §16.1, §18.5)."""
    runtime = runtime_of(request)
    accounts = accounts_runtime_of(request)
    await enforce_workload_limit(
        request,
        principal,
        action="library_upload",
        setting="library_upload_rate_limit_per_hour",
    )

    # The same two refusals a chat attachment gets, from the same registry: a type this
    # deployment cannot read is not offered, and the cap is the row's own. A Library door that
    # skipped either would accept uploads the pipeline then fails after the student has waited.
    entry = by_mime(body.mime)
    offered = {accepted.mime for accepted in runtime.ingestor.pipeline.accepted_types()}
    if entry is None or entry.mime not in offered:
        raise errors.attachment_rejected()
    if body.bytes > entry.max_bytes:
        raise errors.attachment_too_large(entry.max_bytes)

    digest = body.sha256.casefold()
    retrying: uuid.UUID | None = None
    async with runtime.database.session() as session:
        # Serialised here as well as at the insert, so two simultaneous requests for one file
        # cannot both find a removed item and both restore it, and so the answer a client gets is
        # decided by the order the locks were taken rather than by the order the reads ran.
        await lock_content_address(session, str(principal.user_id), digest)
        answered, retrying = await _settle_existing(request, session, principal, digest)
    if answered is not None:
        return answered

    async with runtime.database.session() as session:
        await require_room(
            session,
            principal.user_id,
            digest=digest,
            size=body.bytes,
            allowance=accounts.settings.storage_allowance_bytes,
        )

    # One page's bound, as an attachment holds: the job tops it up to the file's own bound
    # before anything is billed (`eulen/knowledge/ingestion/metering.py`).
    now = datetime.now(UTC)
    async with accounts.database.session() as session:
        admission = await accounts.credits.reserve(
            session,
            principal.entitlements.subscription,
            action=Action.ATTACHMENT_PROCESSING,
            now=now,
            hold=one_page_hold(accounts.credits, runtime.ingestor.pipeline.ocr_engine_name, now),
        )
    if admission.reservation is None:
        raise refusal_error(admission)

    key = content_addressed_key(StoragePrefix.ATTACHMENT, digest)
    already_stored = await runtime.storage.exists(key) if runtime.storage.is_configured() else False

    try:
        async with runtime.database.session() as session:
            # **Serialised on the content address before deciding to insert** (`data/locks.py`).
            # The read above and this write are separate transactions, so a request for the same
            # bytes may have committed in between — and the answer then is that request's entry,
            # not a second ingestion of a file the student already has.
            await lock_content_address(session, str(principal.user_id), digest)
            # Re-applied under the lock, through the *same* function the read above used: between
            # that read and here the request this one is racing may have committed, and the answer
            # is then its entry — or its row to retry, where that is what its state means. A second
            # copy of that rule is how the retry stopped working.
            answered, discovered = await _settle_existing(request, session, principal, digest)
            if answered is not None:
                await _return_reservation(request, principal, admission.reservation.id)
                return answered
            retrying = discovered if discovered is not None else retrying

            item = await session.get(LibraryItem, retrying) if retrying is not None else None
            if item is None:
                item = LibraryItem(
                    id=uuid.uuid4(),
                    user_id=principal.user_id,
                    kind=LibraryItemKind.UPLOAD,
                    title=body.filename.strip()[:200] or "Untitled upload",
                    tags=list(body.tags),
                    mime=entry.mime,
                    bytes=body.bytes,
                    sha256=digest,
                    storage_key=key,
                    ingest_status=LibraryIngestStatus.PENDING,
                )
                session.add(item)
            else:
                item.mime = entry.mime
                item.ingest_status = LibraryIngestStatus.PENDING
                item.ingest_status_changed_at = datetime.now(UTC)
                item.error_reason = None
            await session.flush()
            upload = None if already_stored else await _upload_for(request, item)
            created = _response(item, upload=upload)
    except IntegrityError:
        # The unique index is the invariant, and this is its one legitimate refusal: a writer that
        # did not take the lock above — another process, an older deploy mid-rollout — inserted
        # the row first. It is not an error to report: the reservation is returned in full
        # (nothing was ingested) and the answer is the entry that won.
        settled = await _after_duplicate(request, principal, digest, admission.reservation.id)
        if settled is None:
            raise  # a constraint violation with no competing row: a real defect, not this race
        return settled

    dispatched = await _enqueue(
        request,
        item_id=created.id,
        reservation_id=admission.reservation.id,
        subscription=principal.entitlements.subscription,
    )
    if dispatched:
        return created
    # Failed rather than pending, with nothing to upload to: the response says what the
    # row now says.
    return created.model_copy(
        update={
            "ingest_status": LibraryIngestStatus.FAILED.value,
            "error_reason": IngestErrorReason.NOT_DISPATCHED,
            "upload": None,
        }
    )


async def _answered(request: Request, item: LibraryItem) -> LibraryItemResponse:
    """The answer for an entry this student already holds (§32.22).

    The row itself, and an upload URL **only** where the object is still missing: a re-`POST` after
    a completed upload is a client that lost the response, not one that needs to send the bytes
    again.
    """
    runtime = runtime_of(request)
    stored = (
        await runtime.storage.exists(item.storage_key)
        if runtime.storage.is_configured() and item.storage_key is not None
        else False
    )
    return _response(item, upload=None if stored else await _upload_for(request, item))


async def _settle_existing(
    request: Request, session: AsyncSession, principal: ConsumingPrincipalDep, digest: str
) -> tuple[LibraryItemResponse | None, uuid.UUID | None]:
    """What this student's existing entry for these bytes means for *this* request (§16.1).

    Reads the row under the caller's lock and applies the one policy both reads need — which is why
    it is a function rather than a block. The read before the reservation and the re-read under the
    lock have to reach the same conclusion, and a second copy of this rule is exactly how the retry
    below stops working.

    - a **removed** entry is restored and then answered: identical bytes are how a student undoes a
      removal, and nothing is charged for it — the chunks, vectors and page renders are all still
      there and the entry never left `ready`;
    - a **failed** one is not answered at all; it is the id to retry, because returning a dead row
      makes every transient failure permanent (`POST /v1/attachments` makes the same call);
    - anything else is answered exactly as a repeat `POST` of the same file would be.

    `(None, None)` means there is no entry, and the caller creates one.
    """
    existing = await _existing_upload(session, principal.user_id, digest)
    if existing is None:
        return None, None
    if existing.deleted_at is not None:
        existing = await library.restore_item(session, principal.user_id, existing.id)
    if existing.ingest_status is LibraryIngestStatus.FAILED:
        return None, existing.id
    session.expunge_all()
    return await _answered(request, existing), None


async def _return_reservation(
    request: Request, principal: ConsumingPrincipalDep, reservation_id: uuid.UUID
) -> None:
    """Give back a hold nothing was ingested against (§18.5).

    The mirror of `_enqueue`'s failure path: a request that ends without dispatching a job has read
    no bytes and written no vectors, so the reservation goes back in full rather than expiring as a
    charge for work nobody did. A student who double-taps upload must not pay for two ingestions
    of one file — and must not pay for the one that never happened either.
    """
    accounts = accounts_runtime_of(request)
    async with accounts.database.session() as session:
        await accounts.credits.release_by_id(
            session,
            principal.entitlements.subscription,
            reservation_id=reservation_id,
            at=datetime.now(UTC),
        )


async def _after_duplicate(
    request: Request,
    principal: ConsumingPrincipalDep,
    digest: str,
    reservation_id: uuid.UUID,
) -> LibraryItemResponse | None:
    """What a request that lost the race for its own content address answers with (§32.22).

    The reservation is returned first and unconditionally: nothing was ingested either way. Then
    the entry that won is read back through the same policy a repeat `POST` gets — the same id, and
    an upload URL only where the bytes are still missing.

    `None` where no competing row exists, which is not this race at all but a genuine constraint
    violation; the caller re-raises rather than disguising a defect as a success.
    """
    await _return_reservation(request, principal, reservation_id)
    async with runtime_of(request).database.session() as session:
        answered, _ = await _settle_existing(request, session, principal, digest)
    return answered


async def _existing_upload(
    session: AsyncSession, user_id: uuid.UUID, digest: str
) -> LibraryItem | None:
    """This student's item for these exact bytes, live or removed, **taken with a write lock**.

    The lock is what makes the upload path concurrency-safe against itself: two requests for the
    same file serialise here, so the second observes the first's outcome — a restored item reads
    as a live one and is answered as "already stored" — rather than both deciding to restore, or
    one restoring while the other starts a second ingestion of the same bytes.

    Removed items are *included* deliberately: skipping them was what made a re-upload create a
    second, freshly-billed ingestion of a file the corpus already held.
    """
    found = await session.execute(
        select(LibraryItem)
        .where(
            LibraryItem.user_id == user_id,
            LibraryItem.sha256 == digest,
            LibraryItem.kind == LibraryItemKind.UPLOAD,
        )
        .order_by(LibraryItem.created_at.desc())
        .limit(1)
        .with_for_update()
    )
    return found.scalars().first()


async def _upload_for(request: Request, item: LibraryItem) -> dict[str, str] | None:
    runtime = runtime_of(request)
    if not runtime.storage.is_configured() or item.storage_key is None or item.mime is None:
        return None
    url = await runtime.storage.presigned_write_url(
        item.storage_key, content_type=item.mime, content_length=item.bytes or 0
    )
    return {"url": url, "method": "PUT", "content_type": item.mime}


async def _enqueue(
    request: Request,
    *,
    item_id: uuid.UUID,
    reservation_id: uuid.UUID,
    subscription: Subscription,
) -> bool:
    """Hand the upload to a worker with the reservation it has to close.

    **An upload no worker receives is failed, not left `pending`.** Nothing sweeps a pending
    Library item back into the queue, and this one holds a reservation: left as it was, the
    student would watch it "pending" forever with the credits spent. The row records
    `not_dispatched` and the reservation is returned in full — the request itself still
    succeeds, and the item's own state is what says what happened (§7.7's visible state).
    """
    runtime = runtime_of(request)
    if runtime.queue is not None:
        try:
            await runtime.queue.enqueue_job(
                INGEST_LIBRARY_ITEM_JOB,
                str(item_id),
                str(reservation_id),
                _queue_name=queue_for(INGEST_LIBRARY_ITEM_JOB).value,
            )
            return True
        except BROKER_UNAVAILABLE:
            logger.warning("Library ingestion could not be enqueued", exc_info=True)
    else:
        logger.warning("No job queue is reachable; the Library upload cannot be ingested")
    async with runtime.database.session() as session:
        item = await session.get(LibraryItem, item_id)
        if item is not None and item.ingest_status is LibraryIngestStatus.PENDING:
            item.ingest_status = LibraryIngestStatus.FAILED
            item.error_reason = IngestErrorReason.NOT_DISPATCHED
    accounts = accounts_runtime_of(request)
    async with accounts.database.session() as session:
        await accounts.credits.release_by_id(
            session, subscription, reservation_id=reservation_id, at=datetime.now(UTC)
        )
    return False


@router.get("/library/items/{item_id}", summary="One Library item")
async def read_library_item(
    request: Request, principal: PrincipalDep, item_id: uuid.UUID
) -> LibraryItemResponse:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        item = await library.get_item(session, principal.user_id, item_id)
        session.expunge_all()
    return _response(item)


class LibraryItemUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tags: tuple[Tag, ...] | None = Field(default=None, max_length=MAX_TAGS)
    note: Note | None = None


@router.patch("/library/items/{item_id}", summary="Edit a Library item's tags or note")
async def update_library_item(
    request: Request, principal: PrincipalDep, item_id: uuid.UUID, body: LibraryItemUpdate
) -> LibraryItemResponse:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        item = await library.update(
            session, principal.user_id, item_id, tags=body.tags, note=body.note
        )
        session.expunge_all()
    return _response(item)


@router.delete(
    "/library/items/{item_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a Library item",
)
async def remove_library_item(
    request: Request, principal: PrincipalDep, item_id: uuid.UUID
) -> None:
    """Take an item out of the Library, reversibly (§16.1, §4.6).

    Nothing is destroyed and nothing is deleted from storage, so there is nothing to clean up
    after the commit — the item's own row, its document's chunks and vectors and the citations
    pointing at them all stay where they are, and stop being used. An identical re-upload
    (`POST /v1/library/items/upload`, same `sha256`) restores it with the same ids and charges
    nothing. This is the only deletion a student has: user content is retained indefinitely
    (§4.17), and a genuine erasure is an operator's act for a legitimate deletion request
    (`python -m eulen.workspace.erase`), never a route."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        await library.remove_item(session, principal.user_id, item_id)


@router.get(
    "/library/items/{item_id}/references",
    summary="A scholarly PDF's reference list",
    response_model=None,
)
async def read_library_item_references(
    request: Request,
    principal: PrincipalDep,
    item_id: uuid.UUID,
    format: Annotated[ReferenceFormat, Query()] = ReferenceFormat.JSON,  # noqa: A002
) -> Response | ReferenceList:
    """The bibliography Grobid read out of an uploaded paper, as JSON, BibTeX or RIS (§16.4).

    `not_found` where there is none to give — the item is not an uploaded paper, the reference
    service could not read it, or this deployment runs none."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        item = await library.get_item(session, principal.user_id, item_id)
        entries = await stored_references(session, item.id)
    if not entries:
        raise errors.not_found()
    return render(item_id, entries, format)


class BookmarkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: uuid.UUID
    tags: tuple[Tag, ...] = Field(default=(), max_length=MAX_TAGS)
    note: Note | None = None


@router.post(
    "/library/items/bookmark", status_code=status.HTTP_201_CREATED, summary="Bookmark a source"
)
async def create_bookmark_route(
    request: Request, principal: PrincipalDep, body: BookmarkRequest
) -> LibraryItemResponse:
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            item = await library.create_bookmark(
                session,
                principal.user_id,
                document_id=body.document_id,
                tags=body.tags,
                note=body.note,
            )
            session.expunge_all()
    except library.NotBookmarkableError as error:
        raise errors.not_found() from error
    return _response(item)


class PinRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_citation_id: uuid.UUID
    tags: tuple[Tag, ...] = Field(default=(), max_length=MAX_TAGS)
    note: Note | None = None


@router.post(
    "/library/items/pin", status_code=status.HTTP_201_CREATED, summary="Pin a cited passage"
)
async def create_pin(
    request: Request, principal: PrincipalDep, body: PinRequest
) -> LibraryItemResponse:
    """Pin one cited passage into the Library (§16.1).

    Pinning is free; the passage's embedding is the student's cost, charged through one
    indexing action (`eulen.workspace.indexing`). An account that may not consume credits
    (§6.2) still pins, and its passage is lexically rankable only.
    """
    runtime = runtime_of(request)
    try:
        if not principal.entitlements.may_consume_credits:
            async with runtime.database.session() as session:
                item = await library.pin_passage(
                    session,
                    principal.user_id,
                    message_citation_id=body.message_citation_id,
                    tags=body.tags,
                    note=body.note,
                    english_configuration=runtime.ingestor.english_configuration,
                    arabic_configuration=runtime.ingestor.arabic_configuration,
                )
                session.expunge_all()
            return _response(item)
        # The session commits before the indexing action closes, so the student is charged
        # only for a vector that was kept.
        async with (
            runtime.indexer.charging(principal.entitlements.subscription) as indexing,
            runtime.database.session() as session,
        ):
            item = await library.pin_passage(
                session,
                principal.user_id,
                message_citation_id=body.message_citation_id,
                tags=body.tags,
                note=body.note,
                english_configuration=runtime.ingestor.english_configuration,
                arabic_configuration=runtime.ingestor.arabic_configuration,
                indexing=indexing,
            )
            session.expunge_all()
    except library.CitationNotOwnedError as error:
        raise errors.not_found() from error
    return _response(item)


__all__ = ["INGEST_LIBRARY_ITEM_JOB", "router"]
