"""Ingestion's two jobs, on §24.1's two different queues (§24.1, §24.2, §24.3, §32.28).

**Two queues rather than one, and that is §24.2 working.** `ingest_attachment` runs on the
**long-running** queue — minutes, a student waiting — and `ingest_book_library` on the
**batch** queue, which is served from the run-and-release `ingest` image (§30.1). A process
draining both would put a batch of textbooks ahead of an upload somebody is looking at, which
is precisely the starvation the queue split exists to prevent.

**Both are idempotent, as §24.3 requires** (*"Ingestion keys on the attachment's `sha256`"*).
A retried attachment job finds a `ready` row and returns; a retried batch run finds each
document's recorded content digest unchanged and skips it. At-least-once execution is assumed,
so safety comes from the key rather than from the queue.

**The reservation is settled by the job, not by the request.** `POST /v1/attachments` opens
the upload's hold where the student is present and a refusal can name its binding window
(§18.8); the work happens here, so this is where the hold is topped up before each billed step
and closes — charged exactly what was billed on success, returned in full on failure (§18.5,
§18.6, §29.2).

**The last attempt recognises itself**, because ARQ exposes no failure hook. §24.3 requires that
*"a job that exhausts retries writes a durable failure record and, where a student is waiting on
it, surfaces an honest failure state — never silence"* — and attachment ingestion is the first
job in this codebase where a student is waiting *and* credits are reserved, so a silent
abandonment would leave a row in `processing` forever with the reservation still open, breaching
§24.3 and §18.5 at once. `ctx["job_try"]` against the worker's own `max_tries` is what lets the
final attempt take the terminal path instead of raising into nothing.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any, Final

from eulen.accounts.ledger import Reservation, reservation_for
from eulen.accounts.subscriptions import Subscription
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.chat.ingestion import (
    AttachmentIngestor,
    IngestErrorReason,
    ObjectNotUploadedError,
)
from eulen.data.engine import Database
from eulen.knowledge.ingestion.batch import BookLibraryIngestor

logger = logging.getLogger(__name__)

CONTEXT_INGESTION: Final = "ingestion"
"""Key under which the worker parks this package's collaborators.

ARQ builds one `ctx` dict per process and there is no constructor to inject through, so the
worker and the job have to agree on a name; naming it here is that agreement — the same
pattern `knowledge/external/jobs.py` follows rather than reaching into another package's
context constants.
"""


@dataclass(frozen=True, slots=True)
class IngestionJobs:
    """Everything both jobs need, assembled once per worker process."""

    database: Database
    attachments: AttachmentIngestor
    library: BookLibraryIngestor
    max_tries: int = 5
    """The worker's retry ceiling, so the last attempt can recognise itself.

    Passed in rather than imported from `eulen/worker.py`: the worker imports these jobs, and
    reaching back for a constant would close that into a cycle.
    """


def _jobs(ctx: dict[str, Any]) -> IngestionJobs:
    jobs = ctx[CONTEXT_INGESTION]
    if not isinstance(jobs, IngestionJobs):  # pragma: no cover — wiring defect
        raise RuntimeError("The worker context carries no ingestion collaborators.")
    return jobs


async def ingest_attachment(
    ctx: dict[str, Any], attachment_id: str, reservation_id: str, language: str
) -> str:
    """§7.7's interactive path, for one upload (§24.1's long-running class).

    Returns the terminal status as a string, which is what ARQ records as the job's result and
    what makes "ingested and empty" distinguishable from "ingested" in the worker's own log.

    **Raises rather than recording a failure while the upload has not arrived**, so the
    worker's bounded backoff retries (`eulen/worker.py`'s `retrying`; ARQ alone retries no
    ordinary exception) — a student uploading a 200 MB recording over a slow
    link is the ordinary case, not an error. On the *last* attempt it stops raising and takes
    the terminal path instead, because raising there would abandon the row and the reservation
    in silence (§24.3, §18.5).
    """
    jobs = _jobs(ctx)
    identifier = uuid.UUID(attachment_id)
    held = await _held(jobs, identifier, reservation_id)
    try:
        result = await jobs.attachments.run(
            identifier,
            language=language,
            subscription=held[0] if held is not None else None,
            reservation=held[1] if held is not None else None,
        )
    except ObjectNotUploadedError:
        if int(ctx.get("job_try", 1)) < jobs.max_tries:
            raise
        await _abandon(jobs, identifier, reservation_id)
        return IngestStatus.FAILED.value
    except BaseException:
        # A defect or a cancelled worker: the run failed on Eulen's side, so the hold goes back
        # in full (§20.5) and the exception is the worker's to report.
        await _close_reservation(jobs, identifier, reservation_id, succeeded=False)
        raise

    await _close_reservation(
        jobs, identifier, reservation_id, succeeded=result.status is IngestStatus.READY
    )
    return result.status.value


async def _held(
    jobs: IngestionJobs, attachment_id: uuid.UUID, reservation_id: str
) -> tuple[Subscription, Reservation] | None:
    """The upload's open hold and its payer, or `None` where there is none to top up."""
    async with jobs.database.session() as session:
        attachment = await session.get(Attachment, attachment_id)
        if attachment is None:
            return None
        reservation = await reservation_for(session, uuid.UUID(reservation_id))
        if reservation is None:
            return None
        subscription = await resolve_subscription(session, attachment.owner_user_id)
    return subscription, reservation


async def _abandon(jobs: IngestionJobs, attachment_id: uuid.UUID, reservation_id: str) -> None:
    """The terminal state for an upload that never arrived (§7.7, §18.5, §24.3).

    Two obligations, and both are non-optional: a durable failure record the student can see,
    and a reservation returned in full. A row left in `processing` with the credits spent would
    breach both at once.
    """
    async with jobs.database.session() as session:
        attachment = await session.get(Attachment, attachment_id)
        if attachment is not None and attachment.ingest_status is not IngestStatus.READY:
            attachment.ingest_status = IngestStatus.FAILED
            attachment.error_reason = IngestErrorReason.UPLOAD_NOT_RECEIVED
    await _close_reservation(jobs, attachment_id, reservation_id, succeeded=False)
    logger.warning(
        "Attachment ingestion abandoned after its retries",
        extra={"attachment_id": str(attachment_id)},
    )


async def _close_reservation(
    jobs: IngestionJobs,
    attachment_id: uuid.UUID,
    reservation_id: str,
    *,
    succeeded: bool,
) -> None:
    """Charge or release the upload's hold (§18.5, §18.6, §29.2).

    Idempotent through the ledger, which ignores an action that is not open — so a retried
    failure handler cannot refund twice, which matters more here than anywhere else in the
    metering path.
    """
    held = await _held(jobs, attachment_id, reservation_id)
    if held is None:
        # The hold is already closed, or the upload endpoint could not open one. Both are
        # states the ledger would ignore anyway; returning here keeps the log honest about
        # which happened.
        logger.info(
            "No open reservation to close for this ingestion",
            extra={"attachment_id": str(attachment_id)},
        )
        return
    subscription, reservation = held
    await jobs.attachments.metering.close(subscription, reservation, succeeded=succeeded)


async def ingest_book_library(ctx: dict[str, Any]) -> str:
    """§10.3's batch path, over whatever the scanning operation has produced.

    **Unmetered, because there is no student.** Book-library ingestion is §18.9 Group C —
    platform-borne compute, the largest single item on that register — and it draws no
    reservation and no bucket.

    Returns a compact summary rather than the whole report: ARQ keeps a job result in Redis
    for an hour and Redis is never the system of record (§4.4). The full per-document detail
    is in this run's log.
    """
    jobs = _jobs(ctx)
    report = await jobs.library.run()
    return (
        f"ingested={report.ingested} skipped={report.skipped} "
        f"failed={report.failed} chunks={report.chunks} ocr_pages={report.ocr_pages}"
    )


__all__ = [
    "CONTEXT_INGESTION",
    "IngestionJobs",
    "ingest_attachment",
    "ingest_book_library",
]
