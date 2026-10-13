"""§26.2's export routes (§16.4): full parity, every tier, rendered asynchronously into
`exp/` and delivered by presigned URL.
"""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Request, status
from pydantic import BaseModel, ConfigDict

from eulen.accounts import errors
from eulen.accounts.dependencies import PrincipalDep, enforce_workload_limit
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.worker import queue_for
from eulen.workspace import exports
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


async def _response(request: Request, export: Export) -> ExportResponse:
    runtime = runtime_of(request)
    url = None
    ready = export.status is ExportStatus.READY and export.storage_key is not None
    if ready and runtime.storage.is_configured():
        assert export.storage_key is not None
        url = await runtime.storage.presigned_read_url(export.storage_key)
    return ExportResponse(
        id=export.id, status=export.status, error_reason=export.error_reason, url=url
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
    await enforce_workload_limit(
        request, principal, action="export", setting="export_rate_limit_per_hour"
    )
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

    if runtime.queue is None:
        logger.warning("No job queue is reachable; the export stays pending")
    else:
        try:
            await runtime.queue.enqueue_job(
                RENDER_EXPORT_JOB, str(export_id), _queue_name=queue_for(RENDER_EXPORT_JOB).value
            )
        except BROKER_UNAVAILABLE:
            logger.warning("Export render could not be enqueued", exc_info=True)

    return await _response(request, export)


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


__all__ = ["RENDER_EXPORT_JOB", "router"]
