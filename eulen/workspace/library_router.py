"""§26.2's Library routes (§16.1): a flat, searchable, taggable list; a presigned upload
exactly like an attachment's; bookmarking a source without copying it; pinning a passage
out of a chat answer, or saving one selected while reading the student's own file; putting back
what was removed; the student's own file a citation quotes; where the student is in each of their
files, and in each course; and the limits all of these enforce.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated, Final

from fastapi import APIRouter, Header, Query, Request, Response, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import catalogue, errors
from eulen.accounts.credits import refusal_error
from eulen.accounts.dependencies import (
    ConsumingPrincipalDep,
    PrincipalDep,
    enforce_workload_limit,
    release_reservation,
)
from eulen.accounts.dependencies import runtime_of as accounts_runtime_of
from eulen.accounts.metering import Action
from eulen.accounts.models import Course
from eulen.accounts.storage import require_room, stored_bytes
from eulen.accounts.subscriptions import Subscription
from eulen.data.locks import lock_content_address
from eulen.data.objects import StoragePrefix, content_addressed_key
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.knowledge.external.works import LookupFailure, WorkLookupError
from eulen.knowledge.ingestion.metering import one_page_hold
from eulen.knowledge.ingestion.registry import by_mime
from eulen.knowledge.ingestion.upload import IngestErrorReason
from eulen.services import pagination
from eulen.workspace import library, reading
from eulen.workspace.indexing import Indexing
from eulen.workspace.models import LibraryIngestStatus, LibraryItem, LibraryItemKind
from eulen.workspace.reference_export import (
    ReferenceFormat,
    ReferenceList,
    render,
    stored_references,
)
from eulen.workspace.reference_fields import ReferenceFields, entry_of, fields_from_work
from eulen.workspace.reference_manager import file_import
from eulen.workspace.reference_manager import service as reference_service
from eulen.workspace.runtime import WorkspaceRuntime, runtime_of

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["library"])

INGEST_LIBRARY_ITEM_JOB = "ingest_library_item"
RECORD_READING_JOB: Final = "record_reading"
"""`retention.jobs.record_reading`, by name: `workspace` may not import the block beside it."""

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
(`services/diagrams.ChartSpec.categories`, `max_length=100`), because a tag is the same kind of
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

MAX_TITLE_CHARACTERS: Final = 200
"""A Library item's title ceiling — the bound an upload's file name is already cut to when it
becomes the title (`create_upload`), so a renamed item and an uploaded one obey one rule."""

MAX_PAGE: Final = 100_000
"""The highest page a passage or a reading position may name. Where a file's page count is known
it is the bound (`library.require_page`); where it is not, this keeps the value inside the
column's `integer` — no file Eulen reads has this many pages — and is the ceiling the client's
own address check uses."""

MAX_QUERY_CHARACTERS: Final = 200
"""The search parameter's ceiling: as long as the longest title it could be typed to find."""

Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=MAX_NOTE_CHARACTERS)]
"""One note: trimmed and bounded, with no floor.

On the edit door, `null` or the empty string clears the note and an absent field leaves it as
it is (`LibraryItemUpdate`). On the two creation doors it is simply a note that is not there."""

Title = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TITLE_CHARACTERS)
]
"""A title as a student renames an item: trimmed, non-empty, bounded."""


class FileReference(BaseModel):
    """One of the student's own files: which door it came in through, and its id.

    `kind` names the read that opens it — `GET /v1/library/items/{id}` for `library_item`,
    `GET /v1/attachments/{id}` for `attachment`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: library.FileKind
    id: uuid.UUID


class PassageResponse(BaseModel):
    """A pinned passage's own words and where they came from."""

    model_config = ConfigDict(frozen=True)

    text: str
    """The passage as it was saved."""
    page: int | None
    """The page of the source it starts on, as a citation of it names; null where the source
    has none."""
    source_title: str
    source_file: FileReference | None = None
    """The student's own file the passage came from, where it is one they can open now — a
    live, ready Library upload or attachment of theirs — so a client can offer to read it
    there, at `page`. Null for every other source, and once that file is removed."""


class ReferenceResponse(BaseModel):
    """An imported entry's bibliographic record."""

    model_config = ConfigDict(frozen=True)

    authors: tuple[str, ...]
    year: int | None
    venue: str | None
    doi: str | None
    url: str | None
    item_type: str | None
    """The reference manager's own type name (`journalArticle`, `book`, ...)."""
    fields: ReferenceFields
    """Every field of the record, in the shape `PUT /v1/library/items/{id}/reference` takes."""


class LibraryItemResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    kind: LibraryItemKind
    title: str
    tags: tuple[str, ...]
    note: str | None = None
    course_ids: tuple[uuid.UUID, ...] = ()
    """The catalogue courses the student filed the item under, in the order they were added."""
    created_at: datetime
    ingest_status: str | None = None
    error_reason: str | None = None
    bookmarked_document_id: uuid.UUID | None = None
    mime: str | None = None
    bytes: int | None = None
    page_count: int | None = None
    """The file's type, size and page count, for an upload; null for every other kind, and the
    page count also until it is known or for a file without pages."""
    passage: PassageResponse | None = None
    """For a `pinned_passage` only."""
    reference: ReferenceResponse | None = None
    """For a `reference_import` only."""
    has_references: bool = False
    """Whether `GET /v1/library/items/{id}/references` has a reference list to give."""
    existing: bool = False
    """On the four doors that save something — upload, bookmark, pin, passage — whether the
    answer is an item that was already in the Library rather than one this call created or put
    back. False on every other route."""
    upload: dict[str, str] | None = None
    url: str | None = None
    """A short-lived read URL for a `ready` upload's file, on `GET /v1/library/items/{id}` only;
    null everywhere else."""


def _response(
    item: LibraryItem,
    details: library.Details,
    *,
    upload: dict[str, str] | None = None,
    url: str | None = None,
    existing: bool = False,
) -> LibraryItemResponse:
    passage = details.passage
    reference = details.reference
    is_upload = item.kind is LibraryItemKind.UPLOAD
    return LibraryItemResponse(
        id=item.id,
        kind=item.kind,
        title=item.title,
        tags=tuple(item.tags),
        note=item.note,
        course_ids=tuple(item.course_ids),
        created_at=item.created_at,
        ingest_status=item.ingest_status.value if item.ingest_status is not None else None,
        error_reason=item.error_reason,
        bookmarked_document_id=item.bookmarked_document_id,
        mime=item.mime if is_upload else None,
        bytes=item.bytes if is_upload else None,
        page_count=item.page_count if is_upload else None,
        passage=None
        if passage is None
        else PassageResponse(
            text=passage.text,
            page=passage.page,
            source_title=passage.source_title,
            source_file=None
            if passage.source_file is None
            else FileReference(kind=passage.source_file.kind, id=passage.source_file.id),
        ),
        reference=None
        if reference is None
        else ReferenceResponse(
            authors=reference.authors,
            year=reference.year,
            venue=reference.venue,
            doi=reference.doi,
            url=reference.url,
            item_type=reference.item_type,
            fields=reference.fields,
        ),
        has_references=details.has_references,
        existing=existing,
        upload=upload,
        url=url,
    )


async def _detailed(session: AsyncSession, item: LibraryItem) -> library.Details:
    """One item's `Details`, read in the caller's transaction, with its `created_at` loaded.

    A row this transaction inserted has its database-assigned `created_at` expired by the flush;
    reading it here, inside the session, is what lets the response carry it once the session is
    gone."""
    if "created_at" in inspect(item).unloaded:
        await session.refresh(item, attribute_names=["created_at"])
    return (await library.details(session, (item,)))[item.id]


@router.get("/library/items", summary="Search the Library")
async def list_library_items(
    request: Request,
    response: Response,
    principal: PrincipalDep,
    query: Annotated[str | None, Query(max_length=MAX_QUERY_CHARACTERS)] = None,
    tag: Annotated[str | None, Query(max_length=MAX_TAG_CHARACTERS)] = None,
    kind: Annotated[list[LibraryItemKind] | None, Query()] = None,
    course_id: uuid.UUID | None = None,
    recordings: bool = False,
    limit: pagination.Limit = pagination.DEFAULT_PAGE_SIZE,
    cursor: pagination.CursorParameter = None,
) -> list[LibraryItemResponse]:
    """A page of the Library, newest first. The next page, if there is one, is announced on
    the `Link` and `X-Next-Cursor` headers (`services/pagination.py`).

    `query` finds items whose title, note or any tag contains it, ignoring case; `tag` keeps
    items carrying exactly that tag; `kind`, repeatable, keeps items of those kinds; `course_id`
    keeps items filed under that course, which is a course page's list; `recordings`
    keeps recorded lectures. All of them narrow together."""
    position = pagination.parse(cursor)
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        page = await library.list_items(
            session,
            principal.user_id,
            query=query,
            tag=tag,
            kinds=kind or (),
            course_id=course_id,
            recordings=recordings,
            limit=limit,
            cursor=position,
        )
        found = await library.details(session, page.items)
        session.expunge_all()
    pagination.announce(request, response, page.next)
    return [_response(item, found[item.id]) for item in page.items]


class RemovedItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    kind: LibraryItemKind
    title: str
    deleted_at: datetime


@router.get("/library/removed", summary="Library items that were removed and can be restored")
async def list_removed_items(request: Request, principal: PrincipalDep) -> list[RemovedItem]:
    """The last removed first, at most 100. `POST /library/items/{id}/restore` brings one back."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        return [
            RemovedItem(id=item.id, kind=item.kind, title=item.title, deleted_at=item.deleted_at)
            for item in await library.removed_items(session, principal.user_id)
            if item.deleted_at is not None
        ]


class TagCount(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    count: int
    """How many of the student's items carry it."""


class TagList(BaseModel):
    model_config = ConfigDict(frozen=True)

    tags: tuple[TagCount, ...]


@router.get("/library/tags", summary="The tags in the Library")
async def list_library_tags(request: Request, principal: PrincipalDep) -> TagList:
    """Every tag on the student's items, most used first and then by name — at most
    `library.MAX_LISTED_TAGS` — for a filter a student picks from rather than types (§16.1)."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        counted = await library.tag_counts(session, principal.user_id)
    return TagList(tags=tuple(TagCount(name=name, count=uses) for name, uses in counted))


class StorageUse(BaseModel):
    model_config = ConfigDict(frozen=True)

    allowance_bytes: int
    used_bytes: int
    """Counted as an upload is checked against the allowance: each distinct file once, across the
    Library and chat attachments (`accounts.storage`)."""


class ReferenceFileLimits(BaseModel):
    model_config = ConfigDict(frozen=True)

    max_bytes: int
    extensions: tuple[str, ...]


class LibraryCapabilities(BaseModel):
    """The bounds the Library's routes enforce, so a client refuses before it sends."""

    model_config = ConfigDict(frozen=True)

    max_tags: int
    max_tag_length: int
    max_note_length: int
    max_title_length: int
    max_query_length: int
    max_passage_length: int
    """The longest selection `POST /v1/library/items/passage` saves, after trimming."""
    endnote: ReferenceFileLimits
    storage: StorageUse


@router.get("/capabilities/library", summary="What the Library accepts")
async def read_library_capabilities(
    request: Request, principal: PrincipalDep
) -> LibraryCapabilities:
    """§16.1's limits, read from the very constants and settings the routes check, and how much
    of the student's storage allowance is in use."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        used, _ = await stored_bytes(session, principal.user_id)
    return LibraryCapabilities(
        max_tags=MAX_TAGS,
        max_tag_length=MAX_TAG_CHARACTERS,
        max_note_length=MAX_NOTE_CHARACTERS,
        max_title_length=MAX_TITLE_CHARACTERS,
        max_query_length=MAX_QUERY_CHARACTERS,
        max_passage_length=library.MAX_PASSAGE_CHARACTERS,
        endnote=ReferenceFileLimits(
            max_bytes=file_import.MAX_FILE_BYTES, extensions=file_import.EXTENSIONS
        ),
        storage=StorageUse(
            allowance_bytes=accounts_runtime_of(request).settings.storage_allowance_bytes,
            used_bytes=used,
        ),
    )


class UploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str = Field(min_length=1, max_length=255)
    mime: str = Field(min_length=1, max_length=255)
    bytes: int = Field(gt=0)
    sha256: str = Field(pattern=_DIGEST_PATTERN)
    tags: tuple[Tag, ...] = Field(default=(), max_length=MAX_TAGS)
    course_id: uuid.UUID | None = None
    """The catalogue course a new file is uploaded into — a course page's upload — or null. A file
    already in the Library is answered as it is (`existing`), its courses unchanged."""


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
        await catalogue.known_course(session, body.course_id, principal.user)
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
    admission = await accounts.credits.reserve(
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
                await release_reservation(
                    request, principal.entitlements.subscription, admission.reservation.id
                )
                return answered
            retrying = discovered if discovered is not None else retrying

            item = await session.get(LibraryItem, retrying) if retrying is not None else None
            if item is None:
                item = LibraryItem(
                    id=uuid.uuid4(),
                    user_id=principal.user_id,
                    kind=LibraryItemKind.UPLOAD,
                    title=body.filename.strip()[:MAX_TITLE_CHARACTERS] or "Untitled upload",
                    tags=list(body.tags),
                    course_ids=[] if body.course_id is None else [body.course_id],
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
            created = _response(item, await _detailed(session, item), upload=upload)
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


async def _answered(
    request: Request, item: LibraryItem, details: library.Details, *, existing: bool
) -> LibraryItemResponse:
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
    return _response(
        item,
        details,
        upload=None if stored else await _upload_for(request, item),
        existing=existing,
    )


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

    The answer says `existing: true` only for an entry that was already in the Library — not for
    one this call put back, which the student sees return, nor for a failed one it retries.

    `(None, None)` means there is no entry, and the caller creates one.
    """
    existing = await _existing_upload(session, principal.user_id, digest)
    if existing is None:
        return None, None
    was_live = existing.deleted_at is None
    if not was_live:
        existing = await library.restore_item(session, principal.user_id, existing.id)
    if existing.ingest_status is LibraryIngestStatus.FAILED:
        return None, existing.id
    details = await _detailed(session, existing)
    session.expunge_all()
    return await _answered(request, existing, details, existing=was_live), None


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
    await release_reservation(request, principal.entitlements.subscription, reservation_id)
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
    if runtime.queue is not None and runtime.queue_of is not None:
        try:
            await runtime.queue.enqueue_job(
                INGEST_LIBRARY_ITEM_JOB,
                str(item_id),
                str(reservation_id),
                _queue_name=runtime.queue_of(INGEST_LIBRARY_ITEM_JOB),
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
    await release_reservation(request, subscription, reservation_id)
    return False


@router.get("/library/items/{item_id}", summary="One Library item")
async def read_library_item(
    request: Request, principal: PrincipalDep, item_id: uuid.UUID
) -> LibraryItemResponse:
    """One live item, and — for an upload whose file is ready — a short-lived URL to read it by,
    exactly as `GET /v1/attachments/{id}` hands out one (§4.3). The ownership check is the read's
    own predicate, so the URL is signed only for the item's owner; another student's item, or a
    removed one, is `not_found`."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        item = await library.get_item(session, principal.user_id, item_id)
        details = await _detailed(session, item)
        session.expunge_all()

    url = None
    if (
        item.kind is LibraryItemKind.UPLOAD
        and item.ingest_status is LibraryIngestStatus.READY
        and item.storage_key is not None
        and runtime.storage.is_configured()
    ):
        url = await runtime.storage.presigned_read_url(item.storage_key)
    return _response(item, details, url=url)


class LibraryItemUpdate(BaseModel):
    """`PATCH /v1/library/items/{id}`: each field present is changed, each absent one kept.

    `note: null` (or `""`) clears the note; leaving `note` out leaves it as it is. `tags` and
    `title` cannot be null — there is nothing to clear a title to, and an empty tag list is how
    the tags are cleared."""

    model_config = ConfigDict(extra="forbid")

    tags: tuple[Tag, ...] | None = Field(default=None, max_length=MAX_TAGS)
    title: Title | None = None
    note: Note | None = None


@router.patch("/library/items/{item_id}", summary="Edit a Library item's title, tags or note")
async def update_library_item(
    request: Request, principal: PrincipalDep, item_id: uuid.UUID, body: LibraryItemUpdate
) -> LibraryItemResponse:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        item = await library.update(
            session,
            principal.user_id,
            item_id,
            tags=body.tags,
            title=body.title,
            note=body.note if "note" in body.model_fields_set else library.UNCHANGED,
        )
        details = await _detailed(session, item)
        session.expunge_all()
    return _response(item, details)


@router.put(
    "/library/items/{item_id}/courses/{course_id}", summary="File a Library item under a course"
)
async def add_library_item_to_course(
    request: Request, principal: PrincipalDep, item_id: uuid.UUID, course_id: uuid.UUID
) -> LibraryItemResponse:
    """Add the item to a course, beside any it is already in (§32.135). Repeating it changes
    nothing. A course the catalogue does not hold is a `422`, as in every other filing."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        await catalogue.known_course(session, course_id, principal.user)
        item = await library.add_course(session, principal.user_id, item_id, course_id)
        details = await _detailed(session, item)
        session.expunge_all()
    return _response(item, details)


@router.delete(
    "/library/items/{item_id}/courses/{course_id}", summary="Take a Library item out of a course"
)
async def take_library_item_out_of_course(
    request: Request, principal: PrincipalDep, item_id: uuid.UUID, course_id: uuid.UUID
) -> LibraryItemResponse:
    """Take the item out of one course. It stays in the Library and in its other courses, and
    repeating it changes nothing. Any account may, whatever its role now: a role changed since must
    not leave an item stuck where it was filed."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        item = await library.take_out_of_course(session, principal.user_id, item_id, course_id)
        details = await _detailed(session, item)
        session.expunge_all()
    return _response(item, details)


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


@router.post("/library/items/{item_id}/restore", summary="Put a removed Library item back")
async def restore_library_item(
    request: Request, principal: PrincipalDep, item_id: uuid.UUID
) -> LibraryItemResponse:
    """Undo a removal: the same item, with the same id, tags, note and citations, back in the
    Library, in retrieval and readable again (§16.1). Exactly what `DELETE` did is reversed — the
    item's `deleted_at`, and its own document's where it has one — so nothing is re-ingested or
    charged.

    Idempotent: an item that is not removed is answered as it is. Another student's item, an id
    that names nothing and an item an operator erased are all `not_found`."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        item = await library.restore_item(session, principal.user_id, item_id)
        details = await _detailed(session, item)
        session.expunge_all()
    return _response(item, details)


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
    request: Request, response: Response, principal: PrincipalDep, body: BookmarkRequest
) -> LibraryItemResponse:
    """Bookmark a source: `201` for a new item; `200` with the student's own item where the
    document is already bookmarked (`existing: true`) or was and has been removed (then put back,
    `existing: false`). An existing item's tags and note are kept, not replaced."""
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            saved = await library.create_bookmark(
                session,
                principal.user_id,
                document_id=body.document_id,
                tags=body.tags,
                note=body.note,
            )
            details = await _detailed(session, saved.item)
            session.expunge_all()
    except library.NotBookmarkableError as error:
        raise errors.not_found() from error
    return _saved(response, saved, details)


def _saved(
    response: Response, saved: library.Saved, details: library.Details
) -> LibraryItemResponse:
    """A bookmark, pin or passage's answer: `201` only where this call wrote the item."""
    if saved.outcome != "created":
        response.status_code = status.HTTP_200_OK
    return _response(saved.item, details, existing=saved.outcome == "existing")


class PinRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_citation_id: uuid.UUID
    tags: tuple[Tag, ...] = Field(default=(), max_length=MAX_TAGS)
    note: Note | None = None


class ReferenceLookupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    identifier: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2_000)
    ]
    """A DOI in any of the forms one is written in, or a web address."""


class ReferenceLookupResponse(BaseModel):
    """What was found, or why nothing was: one of the two is always null."""

    model_config = ConfigDict(frozen=True)

    reference: ReferenceFields | None
    failure: LookupFailure | None


@router.post("/references/lookup", summary="Look a reference up by its DOI or web address")
async def look_up_reference(
    request: Request, principal: PrincipalDep, body: ReferenceLookupRequest
) -> ReferenceLookupResponse:
    """What a DOI or a web address is, for the student to check. **Nothing is saved**: they add it
    with `POST /v1/library/items/reference`, corrected or not. Looking up is free, and a lookup
    that finds nothing is an answer with its reason, since the reference can still be typed in."""
    try:
        work = await runtime_of(request).works.find(body.identifier)
    except WorkLookupError as error:
        return ReferenceLookupResponse(reference=None, failure=error.reason)
    return ReferenceLookupResponse(reference=fields_from_work(work), failure=None)


@router.post(
    "/library/items/reference", status_code=status.HTTP_201_CREATED, summary="Add a reference"
)
async def create_reference(
    request: Request, response: Response, principal: PrincipalDep, body: ReferenceFields
) -> LibraryItemResponse:
    """Add a reference the student looked up or wrote: `201` for a new item; `200` with their own
    item where they already have that work (`existing: true`, unchanged) or had removed it (then
    put back). "Already" is the import's rule: the same DOI, or the same title and year."""
    runtime = runtime_of(request)
    entry = entry_of(body)
    preprints = (
        {body.doi: True}
        if body.doi is not None
        and (await runtime.preprints.resolve([f"doi:{body.doi}"])).get(f"doi:{body.doi}") is True
        else {}
    )

    async def write(session: AsyncSession, indexing: Indexing | None) -> library.Saved:
        await reference_service.one_import_at_a_time(session, principal.user_id)
        saved = await reference_service.save_entry(
            session,
            owner_user_id=principal.user_id,
            vendor=None,
            entry=entry,
            english_configuration=runtime.english_configuration,
            arabic_configuration=runtime.arabic_configuration,
            preprints=preprints,
        )
        if saved.item is None:
            raise errors.not_found()
        if saved.chunk is not None and indexing is not None:
            await indexing.embed(session, [saved.chunk])
        return library.Saved(item=saved.item, outcome=saved.outcome)

    return await _save_passage_with(request, response, principal, write)


@router.put("/library/items/{item_id}/reference", summary="Correct a reference's details")
async def update_reference(
    request: Request,
    response: Response,
    principal: PrincipalDep,
    item_id: uuid.UUID,
    body: ReferenceFields,
) -> LibraryItemResponse:
    """Replace a reference's fields with these; one left out is cleared. An imported reference
    keeps the correction when its library is synced again. `not_found` for an item that is not a
    reference."""
    runtime = runtime_of(request)

    async def write(session: AsyncSession, indexing: Indexing | None) -> library.Saved:
        item = await reference_service.edit_entry(
            session,
            owner_user_id=principal.user_id,
            item_id=item_id,
            entry=entry_of(body),
            english_configuration=runtime.english_configuration,
            arabic_configuration=runtime.arabic_configuration,
            indexing=indexing,
        )
        return library.Saved(item=item, outcome="restored")

    return await _save_passage_with(request, response, principal, write)


SaveWrite = Callable[[AsyncSession, Indexing | None], Awaitable[library.Saved]]
"""One passage door's write, given the session and the indexing action to embed through."""


async def _save_passage_with(
    request: Request, response: Response, principal: PrincipalDep, write: SaveWrite
) -> LibraryItemResponse:
    """Run a passage door's write, charged as every passage is (§16.1).

    Saving is free; the passage's embedding is the student's cost, charged through one indexing
    action (`eulen.workspace.indexing`). An account that may not consume credits (§6.2) still
    saves, and its passage is lexically rankable only. The session commits before the indexing
    action closes, so the student is charged only for a vector that was kept — and an answer
    with the item they already had wrote and embedded nothing, so charges nothing.
    """
    runtime = runtime_of(request)
    if not principal.entitlements.may_consume_credits:
        async with runtime.database.session() as session:
            saved = await write(session, None)
            details = await _detailed(session, saved.item)
            session.expunge_all()
        return _saved(response, saved, details)
    async with (
        runtime.indexer.charging(principal.entitlements.subscription) as indexing,
        runtime.database.session() as session,
    ):
        saved = await write(session, indexing)
        details = await _detailed(session, saved.item)
        session.expunge_all()
    return _saved(response, saved, details)


@router.post(
    "/library/items/pin", status_code=status.HTTP_201_CREATED, summary="Pin a cited passage"
)
async def create_pin(
    request: Request, response: Response, principal: PrincipalDep, body: PinRequest
) -> LibraryItemResponse:
    """Pin one cited passage into the Library (§16.1).

    Pinning is free; the passage's embedding is the student's cost, charged through one
    indexing action (`eulen.workspace.indexing`). An account that may not consume credits
    (§6.2) still pins, and its passage is lexically rankable only.

    `201` for a new pin. A passage the student has already pinned is answered `200` with that
    item (`existing: true`), or put back if they had removed it (`existing: false`); neither
    writes or embeds anything, so neither is charged.
    """
    runtime = runtime_of(request)

    async def write(session: AsyncSession, indexing: Indexing | None) -> library.Saved:
        return await library.pin_passage(
            session,
            principal.user_id,
            message_citation_id=body.message_citation_id,
            tags=body.tags,
            note=body.note,
            english_configuration=runtime.ingestor.english_configuration,
            arabic_configuration=runtime.ingestor.arabic_configuration,
            indexing=indexing,
        )

    try:
        return await _save_passage_with(request, response, principal, write)
    except library.CitationNotOwnedError as error:
        raise errors.not_found() from error


PassageText = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=library.MAX_PASSAGE_CHARACTERS
    ),
]
"""A selection as the reader sends it: trimmed, non-empty, at most a page of prose."""


class PassageRequest(BaseModel):
    """`POST /v1/library/items/passage`: words selected while reading one of the student's own
    files, and the page they were selected on."""

    model_config = ConfigDict(extra="forbid")

    file: FileReference
    page: int = Field(ge=1, le=MAX_PAGE)
    """The 1-based page the selection is on — where it starts, or where it ends if it runs on
    from the page before."""
    text: PassageText
    """The selected text, as the viewer's text layer gives it."""
    tags: tuple[Tag, ...] = Field(default=(), max_length=MAX_TAGS)
    note: Note | None = None


@router.post(
    "/library/items/passage",
    status_code=status.HTTP_201_CREATED,
    summary="Save a passage selected in the student's own file",
)
async def create_passage(
    request: Request, response: Response, principal: PrincipalDep, body: PassageRequest
) -> LibraryItemResponse:
    """Save words selected while reading the student's own file as a pinned passage (§16.1).

    The file is the student's own live, ready Library upload or attachment (`not_found`
    otherwise), `page` one of its pages where their number is known (`422 invalid_scope`,
    `details.code` `page_out_of_range`), and the text has to be in the file's own text on that
    page or the next or previous one — compared without regard to white space, line-end
    hyphens, ligatures or curly quotation marks — or nothing is saved (`422
    passage_not_in_file`). The passage kept is the file's own text where it matched.

    `201` for a new passage, charged exactly as a pin is. The same passage of the same file
    already saved answers `200` with that item (`existing: true`), or puts back the one the
    student removed (`existing: false`); neither writes or charges anything. The item's
    `passage.source_file` names the file, so it can be read there again.
    """
    runtime = runtime_of(request)

    async def write(session: AsyncSession, indexing: Indexing | None) -> library.Saved:
        return await library.save_passage(
            session,
            principal.user_id,
            kind=body.file.kind,
            file_id=body.file.id,
            page=body.page,
            text=body.text,
            tags=body.tags,
            note=body.note,
            english_configuration=runtime.ingestor.english_configuration,
            arabic_configuration=runtime.ingestor.arabic_configuration,
            indexing=indexing,
        )

    return await _save_passage_with(request, response, principal, write)


class CitedSourceResponse(BaseModel):
    """The student's own file a verified citation quotes, and where in it the passage is (§6.2).

    What lets a client open the file itself at the cited passage: `kind` and `id` name the read
    that signs its URL (`GET /v1/library/items/{id}` for `library_item`, `GET
    /v1/attachments/{id}` for `attachment`), and the rest is the citation's own placement, so a
    client holding only the citation's id can still find the sentence. No URL, no storage key:
    the file is reached through its own read, after that read's own ownership check (§4.3)."""

    model_config = ConfigDict(frozen=True)

    kind: library.FileKind
    id: uuid.UUID
    mime: str
    """The file's own type, so a client chooses how to show it without a second read."""
    page: int | None
    """The 1-based page the passage is on, or null where the file has no pages."""
    bbox: dict[str, float] | None
    """The passage's rectangle on `page`, as `CitationResponse.bbox` carries it: fractions of
    the visible, rotated page with a top-left origin. Null exactly where `page` is."""
    starts_at_seconds: int | None
    """When a recording reaches the passage; null for any other file, and for a recording whose
    transcript has no times."""
    quote: str
    char_start: int
    char_end: int
    """Where `quote` sits inside the passage, as `CitationResponse` carries them."""


@router.get("/citations/{citation_id}/source", summary="The student's own file a citation quotes")
async def read_cited_source(
    request: Request, principal: PrincipalDep, citation_id: uuid.UUID
) -> CitedSourceResponse:
    """§6.2's "exactly where the claim came from", in the student's own file.

    For a born-digital upload no page is rendered, so `GET /v1/citations/{id}/page` has nothing
    to serve, and the file the student holds is what the highlight is drawn over. `not_found`
    for every citation that is not of the viewer's own live, ready Library upload or attachment
    in an answer they can read — another participant's file in a shared answer included
    (`library.cited_source`)."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        found = await library.cited_source(
            session,
            principal.user_id,
            citation_id,
            entitled=principal.entitlements.capabilities.study_group_membership,
        )
    return CitedSourceResponse(
        kind=found.kind,
        id=found.id,
        mime=found.mime,
        page=found.page,
        bbox=found.bbox,
        starts_at_seconds=found.starts_at_seconds,
        quote=found.quote,
        char_start=found.char_start,
        char_end=found.char_end,
    )


class SpokenPassageResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    starts_at_seconds: int | None
    text: str


class TranscriptResponse(BaseModel):
    """What is said in a recording, in order. Empty where the file is not a recording."""

    model_config = ConfigDict(frozen=True)

    passages: list[SpokenPassageResponse]


@router.get("/library/items/{item_id}/transcript", summary="What is said in a recording")
async def read_transcript(
    request: Request, principal: PrincipalDep, item_id: uuid.UUID
) -> TranscriptResponse:
    """The transcript of one of the student's own recordings, so that a part of it can be read,
    and played from where it is said (§16.1)."""
    async with runtime_of(request).database.session() as session:
        spoken = await library.transcript(session, principal.user_id, item_id)
    return TranscriptResponse(
        passages=[
            SpokenPassageResponse(starts_at_seconds=part.starts_at_seconds, text=part.text)
            for part in spoken
        ]
    )


class PositionRequest(BaseModel):
    """`PUT .../position`: the page the student is on, and when they were on it."""

    model_config = ConfigDict(extra="forbid")

    page: int = Field(ge=1, le=MAX_PAGE)
    read_at: AwareDatetime
    """When the student was on `page`, by their device's clock, with its offset."""


class PositionResponse(BaseModel):
    """The page the student was last on in a file, and when — both null where none is stored."""

    model_config = ConfigDict(frozen=True)

    page: int | None
    read_at: datetime | None


def _position(found: reading.Position) -> PositionResponse:
    return PositionResponse(page=found.page, read_at=found.read_at)


async def _read_position(
    request: Request, principal: PrincipalDep, kind: library.FileKind, file_id: uuid.UUID
) -> PositionResponse:
    async with runtime_of(request).database.session() as session:
        return _position(await reading.position(session, principal.user_id, kind, file_id))


async def _write_position(
    request: Request,
    principal: PrincipalDep,
    kind: library.FileKind,
    file_id: uuid.UUID,
    body: PositionRequest,
) -> PositionResponse:
    runtime = runtime_of(request)
    now = datetime.now(UTC)
    async with runtime.database.session() as session:
        stored = await reading.record(
            session,
            principal.user_id,
            kind,
            file_id,
            page=body.page,
            read_at=body.read_at,
            now=now,
        )
    await _count_towards_streak(runtime, principal.user_id, now)
    return _position(stored)


async def _count_towards_streak(
    runtime: WorkspaceRuntime, user_id: uuid.UUID, read_at: datetime
) -> None:
    """Have the page counted as study on its day (§17.2, §32.142), off the request.

    By job name, and never an error, for the reasons a card review's count is neither
    (`cards_router`): the page is already kept, and the next one read that day counts them all."""
    if runtime.queue is None or runtime.queue_of is None:
        logger.warning("No job queue is reachable; the page is not counted towards the streak")
        return
    try:
        await runtime.queue.enqueue_job(
            RECORD_READING_JOB,
            str(user_id),
            read_at.isoformat(),
            _queue_name=runtime.queue_of(RECORD_READING_JOB),
        )
    except BROKER_UNAVAILABLE:
        logger.warning("The page could not be counted towards the streak", exc_info=True)


_POSITION_READ = """Where the student was last reading this file of theirs (§16.1): `page` and
`read_at`, both null where no place is stored. `not_found` for anything but the student's own
live, ready file."""

_POSITION_WRITE = """Store the page the student is on (§16.1). **Last read wins**: the place is
kept only if `read_at` is later than the one stored, so a device that syncs late does not move
the student back; a `read_at` more than two minutes ahead of the server is taken as now. The
answer is what is stored after the write — the client's own place if it won, the newer one if
not. `page` past the file's last page, where that is known, is `422 invalid_scope` with
`details.code` `page_out_of_range`; anything but the student's own live, ready file is
`not_found`."""


@router.get(
    "/library/items/{item_id}/position",
    summary="Where the student was reading a Library file",
    description=_POSITION_READ,
)
async def read_library_item_position(
    request: Request, principal: PrincipalDep, item_id: uuid.UUID
) -> PositionResponse:
    return await _read_position(request, principal, "library_item", item_id)


@router.put(
    "/library/items/{item_id}/position",
    summary="Save where the student is reading a Library file",
    description=_POSITION_WRITE,
)
async def write_library_item_position(
    request: Request, principal: PrincipalDep, item_id: uuid.UUID, body: PositionRequest
) -> PositionResponse:
    return await _write_position(request, principal, "library_item", item_id, body)


@router.get(
    "/attachments/{attachment_id}/position",
    summary="Where the student was reading an attachment",
    description=_POSITION_READ,
)
async def read_attachment_position(
    request: Request, principal: PrincipalDep, attachment_id: uuid.UUID
) -> PositionResponse:
    return await _read_position(request, principal, "attachment", attachment_id)


@router.put(
    "/attachments/{attachment_id}/position",
    summary="Save where the student is reading an attachment",
    description=_POSITION_WRITE,
)
async def write_attachment_position(
    request: Request, principal: PrincipalDep, attachment_id: uuid.UUID, body: PositionRequest
) -> PositionResponse:
    return await _write_position(request, principal, "attachment", attachment_id, body)


class ReadingPlaceResponse(BaseModel):
    """The file to continue reading, and the page the student was on in it."""

    model_config = ConfigDict(frozen=True)

    item_id: uuid.UUID
    title: str
    page: int
    page_count: int | None
    updated_at: datetime
    """When the student was on `page`: the position's `read_at`."""

    @classmethod
    def of(cls, place: reading.ReadingPlace) -> ReadingPlaceResponse:
        return cls(
            item_id=place.item_id,
            title=place.title,
            page=place.page,
            page_count=place.page_count,
            updated_at=place.read_at,
        )


class CoursePositionResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    position: ReadingPlaceResponse | None
    """Null where the student has no unfinished file open in the course."""


@router.get(
    "/courses/{course_id}/reading-position",
    summary="Where the student was reading in a course",
)
async def read_course_position(
    request: Request, principal: PrincipalDep, course_id: uuid.UUID
) -> CoursePositionResponse:
    """The student's own Library file, filed under the course, that they were reading most
    recently and have not finished (`reading.unfinished`, §32.134). `404` where
    `GET /v1/courses/{id}` answers one: an id the catalogue does not hold, or someone Courses are
    not for."""
    async with runtime_of(request).database.session() as session:
        if not catalogue.open_to(principal.user) or await session.get(Course, course_id) is None:
            raise errors.not_found()
        place = await reading.unfinished(session, principal.user_id, course_id=course_id)
    return CoursePositionResponse(
        position=None if place is None else ReadingPlaceResponse.of(place)
    )


__all__ = ["INGEST_LIBRARY_ITEM_JOB", "ReadingPlaceResponse", "router"]
