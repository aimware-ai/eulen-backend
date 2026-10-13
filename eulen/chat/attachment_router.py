"""§26.2's attachment routes, and §7.6's capabilities registry (§4.3, §7.6, §7.7, §18.5,
§26.2, §26.3).

**Three routes, and the third is what makes the other two have no rejection state.**
`GET /v1/capabilities/attachments` serves the accepted-type registry filtered by which engines
this deployment actually has (§32.44), so a composer never offers a type the backend cannot
process and there is no "try uploading it anyway" state to design
(`EULEN_UX_BLUEPRINT.md` §6.4). The refusals below still exist — a client that ignored the
endpoint is a client that can be wrong — but they are not a state the product has to explain.

**The bytes never cross this process** (§4.3). `POST /v1/attachments` validates what it can
see, opens the row, reserves the credit, and returns a short-lived presigned `PUT`; the client
uploads straight to the bucket. Streaming a 200 MB lecture recording through a request handler
would occupy an API worker for the whole transfer and put a student's slowest link on the
busiest process in the product.

**What the API can check and what it cannot, stated once.** It can check that the *declared*
type is on the registry and that the *declared* size is inside the cap — both published, so a
client that read the capabilities endpoint cannot fail either. It cannot check the bytes,
because it never sees them; magic-byte re-validation and the digest check happen in the
ingestion job, on what actually landed, which is the only point at which either claim meets
the thing it describes (§7.6).

**Reserve before work, refund on failure** (§18.5, §29.2). The attachment-processing weight is
debited here, where the student is present and a `window_exhausted` refusal can name its
binding window and reset instant (§18.8); the ingestion job closes the reservation on success
and returns it in full on every failure path. A failed ingestion never leaves a student
charged.

**Content addressing means the second upload of a file is free** (§32.22). Where the object
already exists under its digest, no presigned URL is issued and the ingestion job is enqueued
immediately — the student uploads nothing and the corpus gains a second, separately-owned
document over one stored object.

**No internal mechanics are disclosed** (§26.3). The registry publishes MIME types,
extensions and caps; it publishes no engine name, no ingestion route and no vendor.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Annotated, Final

from fastapi import APIRouter, Header, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.credits import refusal_error
from eulen.accounts.dependencies import ConsumingPrincipalDep, PrincipalDep
from eulen.accounts.dependencies import runtime_of as accounts_runtime_of
from eulen.accounts.metering import Action
from eulen.accounts.storage import require_room
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.chat.runtime import runtime_of
from eulen.data.locks import lock_content_address
from eulen.data.objects import StoragePrefix, content_addressed_key
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.knowledge.ingestion.metering import one_page_hold
from eulen.knowledge.ingestion.registry import (
    AUDIO_MAX_BYTES,
    DOCUMENT_MAX_BYTES,
    AcceptedType,
    by_mime,
)
from eulen.knowledge.ingestion.upload import IngestErrorReason
from eulen.worker import queue_for
from eulen.workspace.reference_export import (
    ReferenceFormat,
    ReferenceList,
    render,
    stored_references,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["attachments"])

INGEST_ATTACHMENT_JOB: Final = "ingest_attachment"
"""The ARQ job name. One string in two places — here and the worker's registry — so it is a
constant rather than two literals that can drift apart."""

_DIGEST_PATTERN: Final = r"^[0-9a-f]{64}$"


class AcceptedTypeResponse(BaseModel):
    """One row of §7.6's registry, as a client needs it.

    **Three fields, and the omissions are the decision.** The ingestion route, the engine that
    serves it and the mitigations applied are internal mechanics §26.3 keeps out of every
    response — a client does not need to know that a scan goes to OCR to know it may upload
    one. What it needs is what to put in a file picker and what cap to enforce before the
    student has waited.
    """

    model_config = ConfigDict(frozen=True)

    mime: str
    extensions: tuple[str, ...]
    max_bytes: int


class AttachmentCapabilities(BaseModel):
    """`GET /v1/capabilities/attachments` (§26.2, §7.6)."""

    model_config = ConfigDict(frozen=True)

    accepted: tuple[AcceptedTypeResponse, ...]
    """Every type this deployment can actually process, and nothing else (§32.44).

    Filtered by engine availability rather than by the registry alone, which is what makes
    §7.6's first property true by construction: an unconfigured transcription model removes
    audio from this list, so no composer offers it and no student meets the refusal.
    """

    document_max_bytes: int = DOCUMENT_MAX_BYTES
    audio_max_bytes: int = AUDIO_MAX_BYTES
    """§7.6's two caps, published so they are disclosed rather than discovered on rejection.

    Per file only. There is **no per-conversation aggregate and no tier multiplier**
    **[DECIDED — founder, 2026-08-21]**: credit metering already bounds attachment volume more
    tightly than a storage cap would, and a second mechanism enforcing a looser bound is a
    number to defend for no additional protection.
    """


class AttachmentRequest(BaseModel):
    """`POST /v1/attachments` — what a client declares before uploading (§26.2)."""

    model_config = ConfigDict(extra="forbid")

    filename: str = Field(min_length=1, max_length=255)
    mime: str = Field(min_length=1, max_length=255)
    """The type the client believes it is uploading.

    **Declared, and never trusted** (§7.6). It is matched against the registry here so a
    client learns immediately that a type is not accepted, and re-derived from the bytes in
    the ingestion job — which is where a mismatch is refused.
    """

    bytes: int = Field(gt=0)
    sha256: str = Field(pattern=_DIGEST_PATTERN)
    """The lowercase hex SHA-256 of the content.

    Required because a presigned upload means the API never sees the bytes, and the object's
    key *is* its digest (§32.22). Recomputed by the ingestion job from what actually landed,
    so a client that lied about it produces a `digest_mismatch` rather than a corpus document
    whose address is false about its contents.
    """


class UploadInstruction(BaseModel):
    """Where and how to put the bytes (§4.3)."""

    model_config = ConfigDict(frozen=True)

    url: str
    method: str = "PUT"
    headers: dict[str, str]
    """What the signature was computed over. A `PUT` that omits them is refused by the
    bucket, which is what binds the stored object's type to the row that was created for
    it."""


class AttachmentResponse(BaseModel):
    """One attachment, as `POST /v1/attachments` and `GET /v1/attachments/{id}` return it."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    filename: str
    mime: str
    bytes: int
    ingest_status: IngestStatus
    page_count: int | None = None
    error_reason: str | None = None
    """Why ingestion failed, as a stable code. Null in every other state.

    A code rather than prose, so a client branches on it and the copy a student reads stays
    authored and bilingual (§22.1, §26.3).
    """

    upload: UploadInstruction | None = None
    """Where to send the bytes, or null.

    Null on `GET`, and null on `POST` when the object is already stored under this digest —
    which is content addressing paying for itself: the second student to upload a 200 MB
    lecture recording uploads nothing (§32.22).
    """

    url: str | None = None
    """A short-lived presigned read URL, issued only after the ownership check (§4.3).

    Present on `GET` for a ready attachment. Never on `POST`, where there is nothing stored to
    read yet.
    """


def _accepted(entry: AcceptedType) -> AcceptedTypeResponse:
    return AcceptedTypeResponse(
        mime=entry.mime, extensions=entry.extensions, max_bytes=entry.max_bytes
    )


def _response(
    attachment: Attachment,
    *,
    upload: UploadInstruction | None = None,
    url: str | None = None,
) -> AttachmentResponse:
    return AttachmentResponse(
        id=attachment.id,
        filename=attachment.filename,
        mime=attachment.mime,
        bytes=attachment.bytes,
        ingest_status=attachment.ingest_status,
        page_count=attachment.page_count,
        error_reason=attachment.error_reason,
        upload=upload,
        url=url,
    )


@router.get("/capabilities/attachments", summary="What may be uploaded")
async def read_attachment_capabilities(
    request: Request, principal: PrincipalDep
) -> AttachmentCapabilities:
    """§26.2's attachment registry (§7.6).

    Authenticated but not tier-gated: §7.6's caps are per file with **no tier multiplier**, so
    every account gets the same answer and a client can cache it for the session. It takes a
    principal at all because it is a `/v1` route and §5.3 is deny-by-default — an
    unauthenticated caller learns nothing about this deployment's engines.
    """
    runtime = runtime_of(request)
    return AttachmentCapabilities(
        accepted=tuple(_accepted(entry) for entry in runtime.ingestion.accepted_types())
    )


@router.post(
    "/attachments", status_code=status.HTTP_201_CREATED, summary="Open an upload (presigned)"
)
async def create_attachment(
    request: Request,
    principal: ConsumingPrincipalDep,
    body: AttachmentRequest,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> AttachmentResponse:
    """§26.2's presigned upload (§4.3, §7.6, §18.5).

    **`Idempotency-Key` is honoured by content address rather than by a stored key**, and that
    is stronger than a key would be: the digest already identifies the upload, so a retried
    `POST` from a client that lost the response finds this student's existing row for these
    exact bytes and returns it — with no second row, no second reservation, and no second
    ingestion. §26.3 asks for idempotency on every mutating, cost-incurring endpoint; here the
    request body already carries a natural one.
    """
    runtime = runtime_of(request)
    accounts = accounts_runtime_of(request)

    entry = by_mime(body.mime)
    offered = {accepted.mime for accepted in runtime.ingestion.accepted_types()}
    if entry is None or entry.mime not in offered:
        raise errors.attachment_rejected()
    if body.bytes > entry.max_bytes:
        raise errors.attachment_too_large(entry.max_bytes)

    digest = body.sha256.casefold()
    retrying: uuid.UUID | None = None
    async with runtime.database.session() as session:
        # Serialised on the content address (`data/locks.py`): the dedupe below is a read followed
        # by a write, so two requests for one file must not both read "no" before either writes.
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

    # One page's bound: the bytes do not exist yet, and the job tops the hold up to the
    # file's own bound before anything is billed (`eulen/knowledge/ingestion/metering.py`).
    now = datetime.now(UTC)
    async with accounts.database.session() as session:
        admission = await accounts.credits.reserve(
            session,
            principal.entitlements.subscription,
            action=Action.ATTACHMENT_PROCESSING,
            now=now,
            hold=one_page_hold(accounts.credits, runtime.ingestion.pipeline.ocr_engine_name, now),
        )
    if admission.reservation is None:
        # §18.8's hard block, carrying its binding window and exact reset instant. Nothing has
        # been stored and nothing has been charged.
        raise refusal_error(admission)

    key = content_addressed_key(StoragePrefix.ATTACHMENT, digest)
    already_stored = await runtime.storage.exists(key) if runtime.storage.is_configured() else False

    try:
        async with runtime.database.session() as session:
            # **Serialised on the content address before deciding to insert.** The read above and
            # this write are separate transactions, so a request for the same bytes may have
            # committed in between — and the answer then is that request's row, not a second
            # ingestion of a file the student already has.
            await lock_content_address(session, str(principal.user_id), digest)
            # Re-applied under the lock, through the *same* function the read above used: between
            # that read and here the request this one is racing may have committed, and the answer
            # is then its row — or its id to retry, where that is what its state means. A second
            # copy of that rule is how the retry stopped working.
            answered, discovered = await _settle_existing(request, session, principal, digest)
            if answered is not None:
                await _return_reservation(request, principal, admission.reservation.id)
                return answered
            retrying = discovered if discovered is not None else retrying

            attachment = await session.get(Attachment, retrying) if retrying is not None else None
            if attachment is None:
                attachment = Attachment(
                    id=uuid.uuid4(),
                    owner_user_id=principal.user_id,
                    filename=body.filename.strip(),
                    storage_key=key,
                    mime=entry.mime,
                    bytes=body.bytes,
                    sha256=digest,
                    ingest_status=IngestStatus.PENDING,
                )
                session.add(attachment)
            else:
                attachment.mime = entry.mime
                attachment.ingest_status = IngestStatus.PENDING
                attachment.ingest_status_changed_at = datetime.now(UTC)
                attachment.error_reason = None
            await session.flush()
            created = _response(
                attachment,
                upload=None if already_stored else await _upload_for(request, attachment),
            )
    except IntegrityError:
        # The unique index is the invariant, and this is its one legitimate refusal: a writer that
        # did not take the lock above inserted the row first. The reservation is returned in full
        # (nothing was ingested) and the answer is the row that won.
        settled = await _after_duplicate(request, principal, digest, admission.reservation.id)
        if settled is None:
            raise  # a constraint violation with no competing row: a real defect, not this race
        return settled

    dispatched = await _enqueue(
        request,
        attachment_id=created.id,
        reservation_id=admission.reservation.id,
        language=principal.user.preferred_language.value,
        principal=principal,
    )
    if dispatched:
        return created
    # Failed rather than pending, with nothing to upload to: the response says what the row
    # now says.
    return created.model_copy(
        update={
            "ingest_status": IngestStatus.FAILED,
            "error_reason": IngestErrorReason.NOT_DISPATCHED,
            "upload": None,
        }
    )


@router.get("/attachments/{attachment_id}", summary="One attachment")
async def read_attachment(
    request: Request, principal: PrincipalDep, attachment_id: uuid.UUID
) -> AttachmentResponse:
    """§26.2's attachment read, with the ownership check a presigned URL depends on (§4.3).

    **The check is here and the signing is in `data/objects.py`**, deliberately: the storage
    layer signs whatever key it is given and knows nothing about who is asking, so the tenant
    filter lives where the identity is — which is where §32.21 puts every tenant filter.

    A row belonging to another student is `not_found`, the same code an absent one gets, so a
    prober learns nothing from which they received (§21.2).
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        attachment = await session.get(Attachment, attachment_id)
        if attachment is None or attachment.owner_user_id != principal.user_id:
            raise errors.not_found()
        session.expunge_all()

    url = None
    if attachment.ingest_status is IngestStatus.READY and runtime.storage.is_configured():
        url = await runtime.storage.presigned_read_url(attachment.storage_key)
    return _response(attachment, url=url)


@router.get(
    "/attachments/{attachment_id}/references",
    summary="A scholarly PDF's reference list",
    response_model=None,
)
async def read_attachment_references(
    request: Request,
    principal: PrincipalDep,
    attachment_id: uuid.UUID,
    format: Annotated[ReferenceFormat, Query()] = ReferenceFormat.JSON,  # noqa: A002
) -> Response | ReferenceList:
    """The bibliography Grobid read out of an uploaded paper, as JSON, BibTeX or RIS (§16.4).

    `not_found` — the same code an absent or another student's attachment gets — where there is
    none to give: the file is not a paper, the reference service could not read it, or this
    deployment runs none. A client offers the export only where it is there (§21.2).
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        attachment = await session.get(Attachment, attachment_id)
        if attachment is None or attachment.owner_user_id != principal.user_id:
            raise errors.not_found()
        entries = await stored_references(session, attachment_id)
    if not entries:
        raise errors.not_found()
    return render(attachment_id, entries, format)


async def _settle_existing(
    request: Request, session: AsyncSession, principal: ConsumingPrincipalDep, digest: str
) -> tuple[AttachmentResponse | None, uuid.UUID | None]:
    """What this student's existing row for these bytes means for *this* request (§32.22).

    Reads the row under the caller's lock and applies the one policy both reads need — which is why
    it is a function rather than a block. The read before the reservation and the re-read under the
    lock have to reach the same conclusion, and a second copy of this rule is how the retry below
    stops working.

    **A failed upload is retried by uploading it again, not returned.** Returning the dead row would
    make every failure permanent: a transient one (`not_dispatched` after a broker blip,
    `insufficient_credits` before a window refilled, `interrupted`, `upload_not_received` on a slow
    link) would leave a student unable to ever ingest those exact bytes, and the file is the one
    thing they cannot change. The row, and so the document id it aliases, is reused: one upload, one
    document.

    Anything else is answered exactly as a repeat `POST` of the same file would be, with an upload
    URL only where the object is still missing — a re-`POST` after a completed upload is a client
    that lost the response, not one that needs to send the bytes again. `(None, None)` means there
    is no row and the caller creates one.
    """
    existing = await _existing(session, principal.user_id, digest)
    if existing is None:
        return None, None
    if existing.ingest_status is IngestStatus.FAILED:
        return None, existing.id
    session.expunge_all()
    runtime = runtime_of(request)
    stored = (
        await runtime.storage.exists(existing.storage_key)
        if runtime.storage.is_configured()
        else False
    )
    return _response(
        existing, upload=None if stored else await _upload_for(request, existing)
    ), None


async def _return_reservation(
    request: Request, principal: ConsumingPrincipalDep, reservation_id: uuid.UUID
) -> None:
    """Give back a hold nothing was ingested against (§18.5).

    The mirror of `_enqueue`'s failure path: a request that ends without dispatching a job has read
    no bytes and written no vectors, so the reservation goes back in full rather than expiring as a
    charge for work nobody did. A student who double-taps a send must not pay for two ingestions of
    one file — and must not pay for the one that never happened either.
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
) -> AttachmentResponse | None:
    """What a request that lost the race for its own content address answers with (§32.22).

    The reservation is returned first and unconditionally: nothing was ingested either way. Then the
    row that won is read back through the same policy a repeat `POST` gets — the same id, and an
    upload URL only where the bytes are still missing. Where they have not landed, that URL is the
    right answer: the row that won has a job of its own waiting on that exact object, so a client
    sending them now is completing the upload already in flight rather than starting a second one.

    `None` where no competing row exists, which is not this race at all but a genuine constraint
    violation; the caller re-raises rather than disguising a defect as a success.
    """
    await _return_reservation(request, principal, reservation_id)
    async with runtime_of(request).database.session() as session:
        answered, _ = await _settle_existing(request, session, principal, digest)
    return answered


async def _upload_for(request: Request, attachment: Attachment) -> UploadInstruction | None:
    runtime = runtime_of(request)
    if not runtime.storage.is_configured():
        # No bucket, no upload URL. The row still exists and the ingestion job will report an
        # upload that never arrived, which is the honest failure for a deployment that has not
        # provisioned storage rather than a 500 at the moment of asking.
        return None
    url = await runtime.storage.presigned_write_url(
        attachment.storage_key, content_type=attachment.mime, content_length=attachment.bytes
    )
    return UploadInstruction(url=url, headers={"Content-Type": attachment.mime})


async def _existing(session: AsyncSession, user_id: uuid.UUID, digest: str) -> Attachment | None:
    """This student's own row for these exact bytes, if there is one (§32.22)."""
    found = await session.execute(
        select(Attachment)
        .where(Attachment.owner_user_id == user_id, Attachment.sha256 == digest)
        .order_by(Attachment.created_at.desc())
        .limit(1)
    )
    return found.scalars().first()


async def _enqueue(
    request: Request,
    *,
    attachment_id: uuid.UUID,
    reservation_id: uuid.UUID,
    language: str,
    principal: ConsumingPrincipalDep,
) -> bool:
    """Hand the ingestion to §24.1's long-running queue, and say whether it arrived.

    An unreachable broker does not fail the request — the student is told what happened by
    the attachment's own state, `GET /v1/attachments/{id}`, which is the visible state §7.7
    requires. **But it does not leave the row `pending` either.** Nothing sweeps a pending
    attachment back into the queue and the row holds a reservation, so "pending" would mean
    an upload that never ingests with the credits spent (§18.5). It is failed as
    `not_dispatched` and the reservation returned in full.
    """
    runtime = runtime_of(request)
    if runtime.queue is not None:
        try:
            await runtime.queue.enqueue_job(
                INGEST_ATTACHMENT_JOB,
                str(attachment_id),
                str(reservation_id),
                language,
                _queue_name=queue_for(INGEST_ATTACHMENT_JOB).value,
            )
            return True
        except BROKER_UNAVAILABLE:
            logger.warning(
                "The attachment ingestion could not be enqueued",
                exc_info=True,
                extra={"attachment_id": str(attachment_id)},
            )
    else:
        logger.warning(
            "No job queue is reachable; the attachment cannot be ingested",
            extra={"attachment_id": str(attachment_id)},
        )
    async with runtime.database.session() as session:
        attachment = await session.get(Attachment, attachment_id)
        if attachment is not None and attachment.ingest_status is IngestStatus.PENDING:
            attachment.ingest_status = IngestStatus.FAILED
            attachment.error_reason = IngestErrorReason.NOT_DISPATCHED
    accounts = accounts_runtime_of(request)
    async with accounts.database.session() as session:
        await accounts.credits.release_by_id(
            session,
            principal.entitlements.subscription,
            reservation_id=reservation_id,
            at=datetime.now(UTC),
        )
    return False


__all__ = [
    "INGEST_ATTACHMENT_JOB",
    "AcceptedTypeResponse",
    "AttachmentCapabilities",
    "AttachmentRequest",
    "AttachmentResponse",
    "UploadInstruction",
    "router",
]
