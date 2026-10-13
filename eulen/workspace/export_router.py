"""§26.2's export routes (§16.4): full parity, every tier, rendered asynchronously into
`exp/` and delivered by presigned URL.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Request, status
from pydantic import BaseModel, ConfigDict

from eulen.accounts import errors
from eulen.accounts.dependencies import PrincipalDep
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.worker import queue_for
from eulen.workspace import exports
from eulen.workspace.jobs import EXPORT_NOT_DISPATCHED
from eulen.workspace.models import Export, ExportFormat, ExportStatus, ExportSubjectKind
from eulen.workspace.runtime import runtime_of

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["export"])

RENDER_EXPORT_JOB = "render_export"


class ExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject_kind: ExportSubjectKind
    subject_id: uuid.UUID
    format: ExportFormat


class ExportResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    status: ExportStatus
    error_reason: str | None = None
    url: str | None = None
    expires_at: datetime | None = None
    """When the object stops being downloadable (§4.3, §16.4). Null while none exists.

    Published so a client can say "expires in three days" rather than discovering it by
    being handed a URL that 404s, which is the disclosed-limits principle applied to a
    short-lived artifact rather than to a usage window."""


def _expired(export: Export, now: datetime) -> bool:
    """Whether this export's object is past its retention, or was never labelled.

    Read from `expires_at` rather than from the bucket, and the direction is deliberate: the
    bucket's lifecycle is evaluated at a day boundary, so an object may outlive the rule by
    up to a day. Treating the row's expiry as the authority therefore stops offering a URL
    *before* the object could have gone, never after.
    """
    if export.status is not ExportStatus.READY:
        return False
    return export.expires_at is None or export.expires_at <= now


async def _response(request: Request, export: Export) -> ExportResponse:
    """One export, with the state a client acts on rather than only the state on the row.

    **A ready export past its retention is reported `expired` even before the sweep has
    touched the row.** The sweep is what keeps the stored state honest; this is what makes
    the answer honest in the up-to-an-hour between the object ageing out and the sweep
    noticing, and a client that saw `ready` there would be handed a URL that may 404 (§26.3).
    """
    runtime = runtime_of(request)
    now = datetime.now(UTC)
    expired = _expired(export, now)
    url = None
    if (
        export.status is ExportStatus.READY
        and not expired
        and export.storage_key is not None
        and runtime.storage.is_configured()
    ):
        url = await runtime.storage.presigned_read_url(export.storage_key)
    return ExportResponse(
        id=export.id,
        status=ExportStatus.EXPIRED if expired else export.status,
        error_reason=export.error_reason,
        url=url,
        expires_at=export.expires_at,
    )


@router.post("/exports", status_code=status.HTTP_202_ACCEPTED, summary="Render an export")
async def create_export(
    request: Request, principal: PrincipalDep, body: ExportRequest
) -> ExportResponse:
    """Accept an export §16.4 offers, of a subject that is the student's own.

    Checked here, before a row exists, rather than only in the render job: a request that
    can never be rendered — a format §16.4 does not offer for that subject, a chat answer,
    another student's document — is refused with its reason now, not accepted and then
    failed on a worker a minute later. The job checks again when it renders, because the
    subject can be deleted in between.
    """
    runtime = runtime_of(request)
    # Refused before a row exists, and answered as the unreachable service it is: an export
    # accepted with no worker behind it is a row that never leaves `pending`, and a client
    # that retries it deserves a failure it can act on rather than a spinner (§24.3).
    if runtime.queue is None:
        logger.warning("No job queue is reachable; the export was refused")
        raise errors.provider_unavailable()

    async with runtime.database.session() as session:
        try:
            await exports.check(
                session,
                owner_id=principal.user_id,
                subject_kind=body.subject_kind,
                subject_id=body.subject_id,
                export_format=body.format,
            )
        except exports.SubjectNotFoundError as error:
            raise errors.not_found() from error
        except exports.NotExportableError as error:
            raise errors.invalid_scope(error.reason) from error
        export = Export(
            id=uuid.uuid4(),
            user_id=principal.user_id,
            subject_kind=body.subject_kind,
            subject_id=body.subject_id,
            format=body.format,
            status=ExportStatus.PENDING,
        )
        session.add(export)
        await session.flush()
        export_id = export.id
        session.expunge_all()

    await _enqueue(request, export_id)
    return await _response(request, export)


async def _enqueue(request: Request, export_id: uuid.UUID) -> None:
    """Hand one export to a worker, and record the row's own failure if it cannot be.

    An enqueue that fails after the row exists is `failed` with a reason rather than
    `pending` forever: the row is what a client polls, so the row is where the fact belongs.
    The request itself still fails — `provider_unavailable`, the same answer the refusal
    above gives — because the caller asked for a render and did not get one.
    """
    runtime = runtime_of(request)
    try:
        assert runtime.queue is not None  # every caller checks before reaching here
        await runtime.queue.enqueue_job(
            RENDER_EXPORT_JOB, str(export_id), _queue_name=queue_for(RENDER_EXPORT_JOB).value
        )
    except BROKER_UNAVAILABLE as error:
        logger.warning("Export render could not be enqueued", exc_info=True)
        async with runtime.database.session() as session:
            export = await session.get(Export, export_id)
            if export is not None and export.status is ExportStatus.PENDING:
                export.status = ExportStatus.FAILED
                export.status_changed_at = datetime.now(UTC)
                export.error_reason = EXPORT_NOT_DISPATCHED
        raise errors.provider_unavailable() from error


@router.get("/exports/{export_id}", summary="Check an export's status")
async def read_export(
    request: Request, principal: PrincipalDep, export_id: uuid.UUID
) -> ExportResponse:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        export = await session.get(Export, export_id)
        if export is None or export.user_id != principal.user_id:
            raise errors.not_found()
        session.expunge_all()
    return await _response(request, export)


@router.post(
    "/exports/{export_id}/regenerate",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Render an export again",
)
async def regenerate_export(
    request: Request, principal: PrincipalDep, export_id: uuid.UUID
) -> ExportResponse:
    """Render an export again — what a client asks for once one has `expired` (§16.4).

    **The subject is re-checked, not remembered.** An export names a document, a Library
    item, a card set or a message, and any of those may have been deleted or stopped being
    exportable since the first render. Re-running `exports.check` is the same refusal the
    first request got, for the same reasons, so a regeneration of something that no longer
    exists is `not_found` rather than a render that fails on a worker.

    **A render already in flight is returned, not started twice.** A client that polled a
    `pending` export and asked again gets the state it already has; queuing a second render
    of the same bytes would only write the object twice.

    An `expired` row is put back to `pending` with its storage and completion cleared, so the
    next render is the only thing that can make it downloadable again.
    """
    runtime = runtime_of(request)
    if runtime.queue is None:
        logger.warning("No job queue is reachable; the regeneration was refused")
        raise errors.provider_unavailable()

    async with runtime.database.session() as session:
        export = await session.get(Export, export_id)
        if export is None or export.user_id != principal.user_id:
            raise errors.not_found()
        if export.status in (ExportStatus.PENDING, ExportStatus.PROCESSING):
            session.expunge_all()
            return await _response(request, export)
        try:
            await exports.check(
                session,
                owner_id=principal.user_id,
                subject_kind=export.subject_kind,
                subject_id=export.subject_id,
                export_format=export.format,
            )
        except exports.SubjectNotFoundError as error:
            raise errors.not_found() from error
        except exports.NotExportableError as error:
            raise errors.invalid_scope(error.reason) from error
        export.status = ExportStatus.PENDING
        export.status_changed_at = datetime.now(UTC)
        export.error_reason = None
        export.storage_key = None
        export.completed_at = None
        export.expires_at = None
        await session.flush()
        session.expunge_all()

    await _enqueue(request, export_id)
    return await _response(request, export)


__all__ = ["RENDER_EXPORT_JOB", "router"]
