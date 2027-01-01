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
from typing import Annotated, Any, Final

from fastapi import APIRouter, Query, Request, Response, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import catalogue, errors
from eulen.accounts.dependencies import (
    ConsumingPrincipalDep,
    IdempotencyKey,
    PrincipalDep,
    admit_for_worker,
    enforce_workload_limit,
)
from eulen.accounts.dependencies import runtime_of as accounts_runtime_of
from eulen.accounts.metering import Action
from eulen.accounts.models import Course
from eulen.accounts.storage import require_room, stored_bytes
from eulen.chat.attachment_references import REFERENCES_ANSWER, ReferenceFormat, ReferenceList
from eulen.data.locks import lock_content_address
from eulen.data.objects import StoragePrefix, content_addressed_key
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.knowledge.external.works import LookupFailure, WorkLookupError
from eulen.knowledge.ingestion.registry import by_mime
from eulen.knowledge.ingestion.staging import read_for, reading_for
from eulen.knowledge.ingestion.upload import FileName, IngestErrorReason, awaited_upload
from eulen.services import pagination
from eulen.workspace import library, reading
from eulen.workspace.models import LibraryIngestStatus, LibraryItem, LibraryItemKind
from eulen.workspace.reference_export import render, stored_references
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
"""The highest page of a file a request may name. Where a file's page count is known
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
    source_retracted: bool = False
    """Whether the paper the item is, is headed by or was taken from is known at this read to have
    been retracted (§32.166, §32.167). It is said of the paper: an uploaded file can be the
    student's own work on it. False says nothing about it: most uploaded files name no paper, so a
    client shows nothing, and never that the item was checked."""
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
        source_retracted=details.source_retracted,
        existing=existing,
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
    Library and chat attachments, and not what was removed (`accounts.storage`)."""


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
        files = await stored_bytes(session, principal.user_id)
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
            used_bytes=sum(files.values()),
        ),
    )


class UploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: FileName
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
    idempotency_key: IdempotencyKey = None,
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
    allowance = accounts.settings.storage_allowance_bytes
    async with runtime.database.session() as session:
        await catalogue.known_course(session, body.course_id, principal.user)
        answer = await _answered(session, principal.user_id, digest, allowance=allowance)
    if answer is not None:
        return await _awaiting(request, answer)

    async with runtime.database.session() as session:
        await require_room(
            session, principal.user_id, digest=digest, size=body.bytes, allowance=allowance
        )

    async with admit_for_worker(
        request, principal.entitlements.subscription, action=Action.ATTACHMENT_PROCESSING
    ) as admitted:
        async with runtime.database.session() as session:
            # Asked again: a request for the same bytes may have committed since the read above,
            # and the answer then is its entry, not a second reading of a file the student has.
            answer = await _answered(session, principal.user_id, digest, allowance=allowance)
            unread = answer is None
            if answer is None:
                item = await _existing_upload(session, principal.user_id, digest)
                if item is None:
                    item = LibraryItem(
                        id=uuid.uuid4(),
                        user_id=principal.user_id,
                        kind=LibraryItemKind.UPLOAD,
                        title=body.filename[:MAX_TITLE_CHARACTERS],
                        tags=list(body.tags),
                        course_ids=[] if body.course_id is None else [body.course_id],
                        mime=entry.mime,
                        bytes=body.bytes,
                        sha256=digest,
                        storage_key=content_addressed_key(StoragePrefix.ATTACHMENT, digest),
                        ingest_status=LibraryIngestStatus.PENDING,
                        ingest_engine=reading_for(admitted.reservation_id),
                    )
                    session.add(item)
                else:
                    item.mime = entry.mime
                    item.bytes = body.bytes
                    item.ingest_status = LibraryIngestStatus.PENDING
                    item.ingest_status_changed_at = datetime.now(UTC)
                    item.error_reason = None
                    # The reading that failed is charged nothing (§18.5), and its worker may have
                    # died before it closed the action. Closed here, that job can come back without
                    # being charged beside this one, and it no longer counts as an upload running.
                    earlier = read_for(item.ingest_engine)
                    if earlier is not None:
                        await accounts.credits.release_by_id(
                            session,
                            principal.entitlements.subscription,
                            reservation_id=earlier,
                            at=datetime.now(UTC),
                            unaccounted=True,
                        )
                    item.ingest_engine = reading_for(admitted.reservation_id)
                await session.flush()
                answer = _response(item, await _detailed(session, item))
        if unread:
            admitted.taken = await _enqueue(
                request, item_id=answer.id, reservation_id=admitted.reservation_id
            )
            if not admitted.taken:
                # Failed rather than pending, with nothing to upload to: the response says what
                # the row now says.
                return answer.model_copy(
                    update={
                        "ingest_status": LibraryIngestStatus.FAILED.value,
                        "error_reason": IngestErrorReason.NOT_DISPATCHED,
                    }
                )
    return await _awaiting(request, answer)


async def _answered(
    session: AsyncSession, user_id: uuid.UUID, digest: str, *, allowance: int
) -> LibraryItemResponse | None:
    """The answer this student's entry for these bytes already is, or `None` where the file is to
    be read: there is no entry, or its last reading failed (§16.1).

    - a **removed** entry is restored, where its file still fits in `allowance`, and then answered:
      identical bytes are how a student undoes a removal, and nothing is charged for it — the
      chunks, vectors and page renders are all still there and the entry never left `ready`;
    - a **failed** one is not answered but retried, because returning a dead row makes every
      transient failure permanent (`POST /v1/attachments` makes the same call);
    - anything else is answered exactly as a repeat `POST` of the same file would be.

    The answer says `existing: true` only for an entry that was already in the Library — not for
    one this call put back, which the student sees return, nor for a failed one it retries.

    Serialised on the content address (`data/locks.py`): a `None` is followed by a write, so two
    requests for one file must not both read it before either writes.
    """
    await lock_content_address(session, str(user_id), digest)
    item = await _existing_upload(session, user_id, digest)
    if item is None:
        return None
    was_live = item.deleted_at is None
    if not was_live:
        item = await library.restore_item(session, user_id, item.id, allowance=allowance)
    if item.ingest_status is LibraryIngestStatus.FAILED:
        return None
    return _response(item, await _detailed(session, item), existing=was_live)


async def _awaiting(request: Request, answer: LibraryItemResponse) -> LibraryItemResponse:
    """`answer`, with where to send the file if its bytes are still to come."""
    if answer.ingest_status == LibraryIngestStatus.READY.value or answer.mime is None:
        return answer
    url = await awaited_upload(
        runtime_of(request).storage, answer.id, mime=answer.mime, size=answer.bytes or 0
    )
    if url is None:
        return answer
    upload = {"url": url, "method": "PUT", "content_type": answer.mime}
    return answer.model_copy(update={"upload": upload})


async def _existing_upload(
    session: AsyncSession, user_id: uuid.UUID, digest: str
) -> LibraryItem | None:
    """This student's item for these exact bytes, live or removed, locked so that a removal
    under way is seen for what it came to.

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


async def _enqueue(request: Request, *, item_id: uuid.UUID, reservation_id: uuid.UUID) -> bool:
    """Hand the upload to a worker with the reservation it has to close, and say whether one has it.

    **An upload no worker receives is failed, not left `pending`.** Nothing sweeps a pending
    Library item back into the queue, so the student would watch it wait for nothing. The row
    records `not_dispatched`, unless the file has been sent again since and waits for that request's
    job, and its action is closed with the request (`admit_for_worker`) — which itself still
    succeeds: the item's own state is what says what happened (§7.7's visible state).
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
        item = await session.get(LibraryItem, item_id, with_for_update={"key_share": True})
        if (
            item is not None
            and item.ingest_status is LibraryIngestStatus.PENDING
            and read_for(item.ingest_engine) in (None, reservation_id)
        ):
            item.ingest_status = LibraryIngestStatus.FAILED
            item.error_reason = IngestErrorReason.NOT_DISPATCHED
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

    `storage_full` where it is a file and there is no longer room for it: a removed one takes up
    none (`accounts.storage`).

    Idempotent: an item that is not removed is answered as it is. Another student's item, an id
    that names nothing and an item an operator erased are all `not_found`."""
    runtime = runtime_of(request)
    allowance = accounts_runtime_of(request).settings.storage_allowance_bytes
    async with runtime.database.session() as session:
        item = await library.restore_item(session, principal.user_id, item_id, allowance=allowance)
        details = await _detailed(session, item)
        session.expunge_all()
    return _response(item, details)


@router.get(
    "/library/items/{item_id}/references",
    summary="A scholarly PDF's reference list",
    response_model=None,
    responses=REFERENCES_ANSWER,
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


ALREADY_IN_THE_LIBRARY: Final[dict[int | str, dict[str, Any]]] = {
    200: {"model": LibraryItemResponse, "description": "The student's own item, already there."}
}
"""The other answer of the routes `_saved` answers for, which declare `201`."""


class BookmarkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: uuid.UUID
    tags: tuple[Tag, ...] = Field(default=(), max_length=MAX_TAGS)
    note: Note | None = None


@router.post(
    "/library/items/bookmark",
    status_code=status.HTTP_201_CREATED,
    summary="Bookmark a source",
    responses=ALREADY_IN_THE_LIBRARY,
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


async def _registered_preprint(request: Request, doi: str | None) -> dict[str, bool]:
    """The registrant's word that this DOI is a preprint, where it says so (§22.4)."""
    if doi is None:
        return {}
    answered = await runtime_of(request).preprints.resolve([f"doi:{doi}"])
    return {doi: True} if answered.get(f"doi:{doi}") is True else {}


@router.post(
    "/library/items/reference",
    status_code=status.HTTP_201_CREATED,
    summary="Add a reference",
    responses=ALREADY_IN_THE_LIBRARY,
)
async def create_reference(
    request: Request, response: Response, principal: PrincipalDep, body: ReferenceFields
) -> LibraryItemResponse:
    """Add a reference the student looked up or wrote: `201` for a new item; `200` with their own
    item where they already have that work (`existing: true`, unchanged) or had removed it (then
    put back). "Already" is the import's rule: the same DOI, or the same title and year."""
    runtime = runtime_of(request)
    entry = entry_of(body)
    preprints = await _registered_preprint(request, body.doi)

    async def write(session: AsyncSession) -> library.Saved:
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
    preprints = await _registered_preprint(request, body.doi)

    async def write(session: AsyncSession) -> library.Saved:
        item = await reference_service.edit_entry(
            session,
            owner_user_id=principal.user_id,
            item_id=item_id,
            entry=entry_of(body),
            english_configuration=runtime.english_configuration,
            arabic_configuration=runtime.arabic_configuration,
            preprints=preprints,
        )
        return library.Saved(item=item, outcome="restored")

    return await _save_passage_with(request, response, principal, write)


SaveWrite = Callable[[AsyncSession], Awaitable[library.Saved]]
"""One passage door's write, in the session it is given."""


async def _save_passage_with(
    request: Request, response: Response, principal: PrincipalDep, write: SaveWrite
) -> LibraryItemResponse:
    """Run a passage door's write, charged as every passage is (§16.1).

    Saving is free; the passage's embedding is the student's cost, charged through one indexing
    action (`eulen.workspace.indexing`) once the write has committed. An account that may not
    consume credits (§6.2) still saves, and its passage is lexically rankable only. An answer
    with the item they already had embeds and charges nothing, unless it never got its vector.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        saved = await write(session)
        details = await _detailed(session, saved.item)
        session.expunge_all()
    if principal.entitlements.may_consume_credits:
        await runtime.indexer.index(principal.entitlements.subscription, [saved.item.id])
    return _saved(response, saved, details)


@router.post(
    "/library/items/pin",
    status_code=status.HTTP_201_CREATED,
    summary="Pin a cited passage",
    responses=ALREADY_IN_THE_LIBRARY,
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
    writes anything, and neither is charged unless the passage still lacks its embedding.
    """
    runtime = runtime_of(request)

    async def write(session: AsyncSession) -> library.Saved:
        return await library.pin_passage(
            session,
            principal.user_id,
            message_citation_id=body.message_citation_id,
            tags=body.tags,
            note=body.note,
            english_configuration=runtime.ingestor.english_configuration,
            arabic_configuration=runtime.ingestor.arabic_configuration,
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
    responses=ALREADY_IN_THE_LIBRARY,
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
    student removed (`existing: false`); neither writes anything, and neither is charged unless
    the passage still lacks its embedding. The item's `passage.source_file` names the file, so it
    can be read there again.
    """
    runtime = runtime_of(request)

    async def write(session: AsyncSession) -> library.Saved:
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
    read_at: AwareDatetime = Field(ge=datetime(1970, 1, 1, tzinfo=UTC))
    """When the student was on `page`, by their device's clock, with its offset. No clock starts
    earlier, and a time near year one with an offset has no UTC form to store."""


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
