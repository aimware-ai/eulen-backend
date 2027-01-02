"""§26.2's attachment routes, and §7.6's capabilities registry (§4.3, §7.6, §7.7, §18.5,
§26.2, §26.3).

**Three routes, and the third is what makes the other two have no rejection state.**
`GET /v1/capabilities/attachments` serves the accepted-type registry filtered by which engines
this deployment actually has (§32.44), so a composer never offers a type the backend cannot
process and there is no "try uploading it anyway" state to design
(`EULEN_UX_BLUEPRINT.md` §6.4). The refusals below still exist — a client that ignored the
endpoint is a client that can be wrong — but they are not a state the product has to explain.

**The bytes never cross this process** (§4.3). `POST /v1/attachments` validates what it can
see, admits the upload, opens the row, and returns a short-lived presigned `PUT`; the client
uploads straight to the bucket. Streaming a 200 MB lecture recording through a request handler
would occupy an API worker for the whole transfer and put a student's slowest link on the
busiest process in the product.

**What the API can check and what it cannot, stated once.** It can check that the *declared*
type is on the registry and that the *declared* size is inside the cap — both published, so a
client that read the capabilities endpoint cannot fail either. It cannot check the bytes,
because it never sees them; magic-byte re-validation and the digest check happen in the
ingestion job, on what actually landed, which is the only point at which either claim meets
the thing it describes (§7.6).

**Admitted before work, charged nothing on failure** (§18.5, §29.2). The upload is admitted
here, where the student is present and a `window_exhausted` refusal can name its
binding window and reset instant (§18.8); the ingestion job charges what the reading cost on
success and nothing on every failure path. A failed ingestion never leaves a student
charged.

**A file the student already has is answered, not read again** (§32.22): a repeat `POST` of the
same bytes returns the row the first one made, and asks for them again only where they never
arrived. A file only *somebody else* has uploaded is sent like any other. Their copies are stored
as one object, but an answer that said so would tell anyone holding a digest that the file is
here — and then read it to them.

**No internal mechanics are disclosed** (§26.3). The registry publishes MIME types,
extensions and caps; it publishes no engine name, no ingestion route and no vendor.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Annotated, Final

from fastapi import APIRouter, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.dependencies import (
    ConsumingPrincipalDep,
    IdempotencyKey,
    Principal,
    PrincipalDep,
    admit_for_worker,
)
from eulen.accounts.dependencies import runtime_of as accounts_runtime_of
from eulen.accounts.metering import Action
from eulen.accounts.storage import require_room
from eulen.chat.attachment_context import MAXIMUM_ATTACHMENTS_PER_MESSAGE
from eulen.chat.attachment_references import (
    REFERENCES_ANSWER,
    ReferenceFormat,
    ReferenceList,
    attachment_references,
)
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.chat.runtime import runtime_of
from eulen.data.locks import lock_content_address
from eulen.data.objects import StoragePrefix, content_addressed_key
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.knowledge.ingestion.registry import (
    AUDIO_MAX_BYTES,
    DOCUMENT_MAX_BYTES,
    AcceptedType,
    by_mime,
)
from eulen.knowledge.ingestion.staging import read_for, reading_for
from eulen.knowledge.ingestion.upload import FileName, IngestErrorReason, awaited_upload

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

    max_per_message: int = MAXIMUM_ATTACHMENTS_PER_MESSAGE
    """How many files one message may carry (§7.7) — published, as the caps are, so a composer
    stops at the bound instead of discovering it as a refused send."""


class AttachmentRequest(BaseModel):
    """`POST /v1/attachments` — what a client declares before uploading (§26.2)."""

    model_config = ConfigDict(extra="forbid")

    filename: FileName
    mime: str = Field(min_length=1, max_length=255)
    """The type the client believes it is uploading.

    **Declared, and never trusted** (§7.6). It is matched against the registry here so a
    client learns immediately that a type is not accepted, and re-derived from the bytes in
    the ingestion job — which is where a mismatch is refused.
    """

    bytes: int = Field(gt=0)
    sha256: str = Field(pattern=_DIGEST_PATTERN)
    """The lowercase hex SHA-256 of the content.

    Required because a presigned upload means the API never sees the bytes, and the stored
    object's key *is* its digest (§32.22). Recomputed by the ingestion job from what actually
    landed, so a client that lied about it produces a `digest_mismatch` rather than a corpus
    document whose address is false about its contents.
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

    Null on `GET`, and null on `POST` when there is nothing left to send: this student's own copy
    has arrived, or has already been read.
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


def _response(attachment: Attachment, *, url: str | None = None) -> AttachmentResponse:
    return AttachmentResponse(
        id=attachment.id,
        filename=attachment.filename,
        mime=attachment.mime,
        bytes=attachment.bytes,
        ingest_status=attachment.ingest_status,
        page_count=attachment.page_count,
        error_reason=attachment.error_reason,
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
        accepted=tuple(_accepted(entry) for entry in runtime.require_ingestion().accepted_types())
    )


@router.post(
    "/attachments", status_code=status.HTTP_201_CREATED, summary="Open an upload (presigned)"
)
async def create_attachment(
    request: Request,
    principal: ConsumingPrincipalDep,
    body: AttachmentRequest,
    idempotency_key: IdempotencyKey = None,
) -> AttachmentResponse:
    """§26.2's presigned upload (§4.3, §7.6, §18.5).

    **`Idempotency-Key` is honoured by content address rather than by a stored key**, and that
    is stronger than a key would be: the digest already identifies the upload, so a retried
    `POST` from a client that lost the response finds this student's existing row for these
    exact bytes and returns it — with no second row, no second reservation, and no second
    ingestion. §26.3 asks for idempotency on every mutating, cost-incurring endpoint; here the
    request body already carries a natural one.
    """
    return await open_upload(request, principal, body)


async def open_upload(
    request: Request,
    principal: Principal,
    body: AttachmentRequest,
    *,
    kit_key_id: uuid.UUID | None = None,
) -> AttachmentResponse:
    """`create_attachment`, for whichever surface the file came through: the Eulen Kit names the key
    that brought it, and the file is then that key's own (`Attachment.kit_key_id`)."""
    runtime = runtime_of(request)
    accounts = accounts_runtime_of(request)

    entry = by_mime(body.mime)
    offered = {accepted.mime for accepted in runtime.require_ingestion().accepted_types()}
    if entry is None or entry.mime not in offered:
        raise errors.attachment_rejected()
    if body.bytes > entry.max_bytes:
        raise errors.attachment_too_large(entry.max_bytes)

    digest = body.sha256.casefold()
    async with runtime.database.session() as session:
        answer = await _answered(session, principal.user_id, digest, kit_key_id)
    if answer is not None:
        return await _awaiting(request, answer)

    async with runtime.database.session() as session:
        await require_room(
            session,
            principal.user_id,
            digest=digest,
            size=body.bytes,
            allowance=accounts.settings.storage_allowance_bytes,
        )

    try:
        return await _open_reading(request, principal, body, entry, digest, kit_key_id)
    except errors.ApiError:
        # A picture shown without its text needs no reading to be sent and shown again.
        async with runtime.database.session() as session:
            attachment = await _existing(session, principal.user_id, digest, kit_key_id)
            if attachment is None or not attachment.shown_unread:
                raise
            return _response(attachment)


async def _open_reading(
    request: Request,
    principal: Principal,
    body: AttachmentRequest,
    entry: AcceptedType,
    digest: str,
    kit_key_id: uuid.UUID | None,
) -> AttachmentResponse:
    """Admit the reading of one upload and hand it to a worker (§18.5)."""
    runtime = runtime_of(request)
    async with admit_for_worker(
        request, principal.entitlements.subscription, action=Action.ATTACHMENT_PROCESSING
    ) as admitted:
        async with runtime.database.session() as session:
            # Asked again: a request for the same bytes may have committed since the read above,
            # and the answer then is its row, not a second reading of a file the student has.
            answer = await _answered(session, principal.user_id, digest, kit_key_id)
            unread = answer is None
            if answer is None:
                attachment = await _existing(session, principal.user_id, digest, kit_key_id)
                if attachment is None:
                    attachment = Attachment(
                        id=uuid.uuid4(),
                        owner_user_id=principal.user_id,
                        kit_key_id=kit_key_id,
                        filename=body.filename,
                        storage_key=content_addressed_key(StoragePrefix.ATTACHMENT, digest),
                        mime=entry.mime,
                        bytes=body.bytes,
                        sha256=digest,
                        ingest_status=IngestStatus.PENDING,
                        ingest_engine=reading_for(admitted.reservation_id),
                    )
                    session.add(attachment)
                elif attachment.shown_unread:
                    attachment.read_again(admitted.reservation_id)
                else:
                    attachment.mime = entry.mime
                    attachment.bytes = body.bytes
                    attachment.ingest_status = IngestStatus.PENDING
                    attachment.ingest_status_changed_at = datetime.now(UTC)
                    attachment.error_reason = None
                    # The reading that failed is charged nothing (§18.5), and its worker may have
                    # died before it closed the action. Closed here, that job can come back without
                    # being charged beside this one, and it no longer counts as an upload running.
                    earlier = read_for(attachment.ingest_engine)
                    if earlier is not None:
                        await accounts_runtime_of(request).credits.release_by_id(
                            session,
                            principal.entitlements.subscription,
                            reservation_id=earlier,
                            at=datetime.now(UTC),
                            unaccounted=True,
                        )
                    attachment.ingest_engine = reading_for(admitted.reservation_id)
                await session.flush()
                answer = _response(attachment)
        if unread:
            admitted.taken = await _enqueue(
                request,
                attachment_id=answer.id,
                reservation_id=admitted.reservation_id,
                language=principal.user.preferred_language.value,
            )
            if not admitted.taken and answer.ingest_status is not IngestStatus.READY:
                # Failed rather than pending, with nothing to upload to: the response says what
                # the row now says.
                return answer.model_copy(
                    update={
                        "ingest_status": IngestStatus.FAILED,
                        "error_reason": IngestErrorReason.NOT_DISPATCHED,
                    }
                )
    return await _awaiting(request, answer)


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
        if attachment is None or not attachment.in_app_of(principal.user_id):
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
    responses=REFERENCES_ANSWER,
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
    references = attachment_references()
    async with runtime.database.session() as session:
        attachment = await session.get(Attachment, attachment_id)
        if attachment is None or not attachment.in_app_of(principal.user_id):
            raise errors.not_found()
        entries = await references.stored(session, attachment_id)
    if not entries:
        raise errors.not_found()
    return references.render(attachment_id, entries, format)


async def _answered(
    session: AsyncSession, user_id: uuid.UUID, digest: str, kit_key_id: uuid.UUID | None
) -> AttachmentResponse | None:
    """The answer this student's row for these bytes already is, or `None` where the file is to be
    read: there is no row, its last reading failed, or it is a picture shown without its text that
    nothing is reading again (§7.7, §32.22).

    **A failed upload is retried by uploading it again, not returned.** Returning the dead row would
    make every failure permanent: a transient one (`not_dispatched` after a broker blip,
    `insufficient_credits` while the cost ceiling had no room, `interrupted`, `upload_not_received`
    on a slow link) would leave a student unable to ever ingest those exact bytes, and the file is
    the one thing they cannot change. The row, and so the document id it aliases, is reused: one
    upload, one document.

    Serialised on the content address (`data/locks.py`): a `None` is followed by a write, so two
    requests for one file must not both read it before either writes.
    """
    await lock_content_address(session, str(user_id), digest)
    existing = await _existing(session, user_id, digest, kit_key_id)
    if existing is None or existing.ingest_status is IngestStatus.FAILED:
        return None
    if existing.shown_unread and not existing.being_read_again:
        return None
    return _response(existing)


async def _awaiting(request: Request, answer: AttachmentResponse) -> AttachmentResponse:
    """`answer`, with where to send the file if its bytes are still to come."""
    if answer.ingest_status is IngestStatus.READY:
        return answer
    url = await awaited_upload(
        runtime_of(request).storage, answer.id, mime=answer.mime, size=answer.bytes
    )
    if url is None:
        return answer
    upload = UploadInstruction(url=url, headers={"Content-Type": answer.mime})
    return answer.model_copy(update={"upload": upload})


async def _existing(
    session: AsyncSession, user_id: uuid.UUID, digest: str, kit_key_id: uuid.UUID | None
) -> Attachment | None:
    """This student's own row for these exact bytes, if there is one (§32.22), locked so that a job
    ending or taking it is seen for what it came to. In the app, or among the files of the one Eulen
    Kit key named: whoever holds a key is not told what the student has uploaded elsewhere."""
    found = await session.execute(
        select(Attachment)
        .where(
            Attachment.owner_user_id == user_id,
            Attachment.sha256 == digest,
            Attachment.kit_key_id.is_not_distinct_from(kit_key_id),
        )
        .order_by(Attachment.created_at.desc())
        .limit(1)
        .with_for_update(key_share=True)
    )
    return found.scalars().first()


async def _enqueue(
    request: Request,
    *,
    attachment_id: uuid.UUID,
    reservation_id: uuid.UUID,
    language: str,
) -> bool:
    """Hand the ingestion to §24.1's long-running queue, and say whether it arrived.

    An unreachable broker does not fail the request — the student is told what happened by
    the attachment's own state, `GET /v1/attachments/{id}`, which is the visible state §7.7
    requires. **But it does not leave the row `pending` either.** Nothing sweeps a pending
    attachment back into the queue, so "pending" would mean an upload that never ingests. It is
    failed as `not_dispatched`, unless it has been sent again since and waits for that request's
    job, and its action is closed with the request (`admit_for_worker`).
    """
    runtime = runtime_of(request)
    if runtime.queue is not None and runtime.queue_of is not None:
        try:
            await runtime.queue.enqueue_job(
                INGEST_ATTACHMENT_JOB,
                str(attachment_id),
                str(reservation_id),
                language,
                _queue_name=runtime.queue_of(INGEST_ATTACHMENT_JOB),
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
        attachment = await session.get(
            Attachment, attachment_id, with_for_update={"key_share": True}
        )
        if attachment is None:
            return False
        if attachment.ingest_status is not IngestStatus.PENDING:
            attachment.stop_reading_again(reservation_id)
        elif read_for(attachment.ingest_engine) in (None, reservation_id):
            attachment.ingest_status = IngestStatus.FAILED
            attachment.error_reason = IngestErrorReason.NOT_DISPATCHED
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
