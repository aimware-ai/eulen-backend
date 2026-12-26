"""§26.2's export routes (§16.4): full parity, every tier, rendered asynchronously into
`exp/` and delivered by presigned URL.

**An export has a lifecycle, and the status says where it is in it.** `pending` and `processing`
end in `ready` or `failed`; a `ready` export is downloadable until `expires_at` and then `expired`
— by the clock, or earlier if its file is gone for any reason — and an `expired` or `failed` one
is asked for again with `POST /v1/exports/{id}/regenerate`. A row whose job was never dispatched,
or whose worker died, is recovered by the sweep (`workspace/jobs.sweep_exports`) instead of
waiting for ever.

**Why one failed, or was refused, is a code** (`exports.ExportErrorReason`): `error_reason` on a
`failed` export, and `details.reason` on a `422 invalid_scope`. The client words it in the
student's language; the English case behind it is logged, never returned (§22.1, §26.3).
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Request, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import update

from eulen.accounts import errors
from eulen.accounts.dependencies import (
    Principal,
    PrincipalBeforeConsentDep,
    PrincipalDep,
    enforce_workload_limit,
)
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.workspace import exports
from eulen.workspace.exports import ExportErrorReason
from eulen.workspace.models import Export, ExportFormat, ExportStatus, ExportSubjectKind
from eulen.workspace.runtime import runtime_of

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["export"])

RENDER_EXPORT_JOB = "render_export"


class ExportRequest(BaseModel):
    """What to export. `subject_kind: library_items` names its items by `subject_ids` — one to
    `exports.MAX_EXPORT_ITEMS`, rendered as one bibliography file in the order given, a repeated id
    once — and every other kind names its one subject by `subject_id`; the other field is absent.
    """

    model_config = ConfigDict(extra="forbid")

    subject_kind: ExportSubjectKind
    subject_id: uuid.UUID | None = None
    subject_ids: tuple[uuid.UUID, ...] | None = Field(
        default=None, min_length=1, max_length=exports.MAX_EXPORT_ITEMS
    )
    format: ExportFormat

    @model_validator(mode="after")
    def _one_way_of_naming_the_subject(self) -> ExportRequest:
        if self.subject_kind is ExportSubjectKind.LIBRARY_ITEMS:
            if self.subject_ids is None or self.subject_id is not None:
                raise ValueError("library_items is named by subject_ids, and only by them")
            self.subject_ids = tuple(dict.fromkeys(self.subject_ids))
        elif self.subject_id is None or self.subject_ids is not None:
            raise ValueError(f"{self.subject_kind.value} is named by subject_id, and only by it")
        return self


class ExportResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    status: ExportStatus
    error_reason: ExportErrorReason | None = None
    """Why a `failed` export failed, as a stable code; null in every other state."""
    url: str | None = None
    expires_at: datetime | None = None
    """When `url`'s file stops being downloadable; null until the export is ready."""


async def _response(request: Request, export: Export) -> ExportResponse:
    """The export as a client sees it. A `ready` export's `url` downloads the file — saved
    rather than opened in the tab, under its subject's title as it is now (`exports.title_of`)
    — because the object itself is named by the row's id."""
    runtime = runtime_of(request)
    url = None
    ready = export.status is ExportStatus.READY and export.storage_key is not None
    if ready and runtime.storage.is_configured():
        assert export.storage_key is not None
        async with runtime.database.session() as session:
            title = await exports.title_of(
                session,
                owner_id=export.user_id,
                subject_kind=export.subject_kind,
                subject_id=export.subject_id,
                subject_ids=export.subject_ids,
            )
        url = await runtime.storage.presigned_read_url(
            export.storage_key,
            content_disposition=exports.content_disposition(title, export.format),
        )
    return ExportResponse(
        id=export.id,
        status=export.status,
        error_reason=_reason_of(export),
        url=url,
        expires_at=export.expires_at if export.status is ExportStatus.READY else None,
    )


def _reason_of(export: Export) -> ExportErrorReason | None:
    """The stored code, as the enum. A value outside it can only be English a worker of the
    previous release wrote after migration 0071 converted the rest; it is answered as
    `render_failed`, true of any failed export, rather than as a `500` on reading one."""
    if export.error_reason is None:
        return None
    try:
        return ExportErrorReason(export.error_reason)
    except ValueError:
        logger.warning(
            "An export's error_reason is not a code; answered as render_failed",
            extra={"export_id": str(export.id)},
        )
        return ExportErrorReason.RENDER_FAILED


def _not_exportable(error: exports.NotExportableError) -> errors.ApiError:
    """`422 invalid_scope` with the code as `details.reason`; the English case is logged."""
    logger.info(
        "Export refused",
        extra={"error_reason": ExportErrorReason.NOT_EXPORTABLE.value, "detail": error.detail},
    )
    return errors.invalid_scope(ExportErrorReason.NOT_EXPORTABLE.value)


async def _dispatch(request: Request, export_id: uuid.UUID) -> bool:
    """Hand an export to a worker, and say whether that happened.

    A `False` is not a failure of the request: the row exists and is `pending`, and the recovery
    sweep dispatches it once a broker is reachable (`workspace/jobs.sweep_exports`) — which is
    why this answers `202` either way rather than an error the student can do nothing about.
    """
    runtime = runtime_of(request)
    if runtime.queue is None or runtime.queue_of is None:
        logger.warning("No job queue is reachable; the export stays pending for the sweep")
        return False
    try:
        await runtime.queue.enqueue_job(
            RENDER_EXPORT_JOB, str(export_id), _queue_name=runtime.queue_of(RENDER_EXPORT_JOB)
        )
    except BROKER_UNAVAILABLE:
        logger.warning("Export render could not be enqueued; the sweep will", exc_info=True)
        return False
    return True


@router.post("/exports", status_code=status.HTTP_202_ACCEPTED, summary="Render an export")
async def create_export(
    request: Request, principal: PrincipalBeforeConsentDep, body: ExportRequest
) -> ExportResponse:
    """Accept an export §16.4 offers, of a subject that is the student's own.

    Checked here, before a row exists, rather than only in the render job: a request that
    can never be rendered — a format §16.4 does not offer for that subject, a chat answer,
    another student's document — is refused now (`not_exportable`, or `404` for a subject
    that is not the student's), not accepted and then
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
                subject_ids=body.subject_ids,
                export_format=body.format,
            )
        except exports.SubjectNotFoundError as error:
            raise errors.not_found() from error
        except exports.NotExportableError as error:
            raise _not_exportable(error) from error
        export = Export(
            id=uuid.uuid4(),
            user_id=principal.user_id,
            subject_kind=body.subject_kind,
            subject_id=body.subject_id,
            subject_ids=list(body.subject_ids) if body.subject_ids is not None else None,
            format=body.format,
            status=ExportStatus.PENDING,
        )
        session.add(export)
        await session.flush()
        export_id = export.id
        session.expunge_all()

    await _dispatch(request, export_id)
    return await _response(request, export)


async def _settled(request: Request, principal: Principal, export_id: uuid.UUID) -> Export:
    """The student's export as it stands. A `ready` one whose retention has run out, or whose file
    is gone, is `expired` — and recorded as such — rather than handed a link to nothing.

    The store is asked with no transaction open: one that is slow to answer holds no database
    connection while it is waited for."""
    runtime = runtime_of(request)
    now = datetime.now(UTC)
    async with runtime.database.session() as session:
        export = await session.get(Export, export_id)
        if export is None or export.user_id != principal.user_id:
            raise errors.not_found()
    as_read = export.status_changed_at
    if await exports.settle(export, runtime.storage, now):
        async with runtime.database.session() as session:
            # Only the row that was read: one asked for again meanwhile is a new file's.
            await session.execute(
                update(Export)
                .where(Export.id == export_id, Export.status_changed_at == as_read)
                .values(status=export.status, status_changed_at=now)
            )
    return export


@router.get("/exports/{export_id}", summary="Check an export's status")
async def read_export(
    request: Request, principal: PrincipalDep, export_id: uuid.UUID
) -> ExportResponse:
    return await _response(request, await _settled(request, principal, export_id))


@router.post(
    "/exports/{export_id}/regenerate",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Render an expired or failed export again",
)
async def regenerate_export(
    request: Request, principal: PrincipalBeforeConsentDep, export_id: uuid.UUID
) -> ExportResponse:
    """Render the same export again, under the same id.

    Only an `expired` or `failed` export is reset; asking for one that is still in flight or
    still downloadable returns it as it is. The subject is checked afresh: if it has been
    deleted, or is no longer the student's to export, this is a `404` and not a render.
    """
    await _settled(request, principal, export_id)
    try:
        async with runtime_of(request).database.session() as session:
            export, reset = await exports.regenerate(
                session, owner_id=principal.user_id, export_id=export_id, now=datetime.now(UTC)
            )
    except exports.SubjectNotFoundError as error:
        raise errors.not_found() from error
    except exports.NotExportableError as error:
        raise _not_exportable(error) from error
    if reset:
        await _dispatch(request, export_id)
    return await _response(request, export)


__all__ = ["RENDER_EXPORT_JOB", "router"]
