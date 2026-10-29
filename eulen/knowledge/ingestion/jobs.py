"""The attachment ingestion job, on §24.1's long-running queue (§24.1, §24.2, §24.3, §32.28).

**One job here, and the book library has none.** `ingest_attachment` runs on the
**long-running** queue — minutes, a student waiting. Book-library ingestion is not a queue job:
it is the run-and-release `ingest` process (`eulen/knowledge/ingest.py`, §30.1), because it is
hours of work on a machine that is not always on, and a job on a shared queue would be limited
by that queue's time ceiling, would assemble its own copy of the ingestor, and would have no
caller. It once had a registration and none of the three; there is no second path to keep
honest now.

**Idempotent, as §24.3 requires** (*"Ingestion keys on the attachment's `sha256`"*). A retried
attachment job finds a `ready` row and returns. At-least-once execution is assumed, so safety
comes from the key rather than from the queue.

**The reservation is settled by the job, not by the request** — see `upload.UploadJob`.

**A student's slow upload is an explicit wait, not a retry.** The job is enqueued the moment the
presigned URL is issued, which is before the bytes exist. Rather than raise and spend one of its
attempts per look, it schedules itself again with a growing delay for as long as
`upload.UPLOAD_GRACE_SECONDS`: it holds no worker while it waits and has all its attempts left
for the failures that are failures.

**The last attempt recognises itself**, because ARQ exposes no failure hook. §24.3 requires that
*"a job that exhausts retries writes a durable failure record and, where a student is waiting on
it, surfaces an honest failure state — never silence"*. `ctx["job_try"]` against the worker's own
`max_tries` is what lets the final attempt take the terminal path instead of raising into
nothing. A job that is *cancelled* — its time ran out — cannot do that, and is closed by
`sweep.sweep_stalled_ingestions` instead.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from typing import Any, Final, Protocol

from eulen.data.engine import Database
from eulen.knowledge.ingestion.pipeline import Pipeline
from eulen.knowledge.ingestion.upload import UploadIngestor, UploadJob

logger = logging.getLogger(__name__)

CONTEXT_INGESTION: Final = "ingestion"
"""Key under which the worker parks this package's collaborators.

ARQ builds one `ctx` dict per process and there is no constructor to inject through, so the
worker and the job have to agree on a name; naming it here is that agreement — the same
pattern `knowledge/external/jobs.py` follows rather than reaching into another package's
context constants.
"""

INGESTION_JOB_TIMEOUT_SECONDS: Final = 3600
"""The longest one ingestion run may take (ARQ's `timeout` for these jobs).

An hour, against the worker-wide 900 seconds that suits a post-turn memory write: a scanned
upload is read a page at a time by a hosted service at 5–9 seconds per page, and a PDF at the
registry's size cap can hold hundreds of them. **Bounded by the hold's lease** — an upload may
wait `upload.UPLOAD_GRACE_SECONDS` for its bytes and then run this long, and the sum must stay
under `metering_concurrency_lease_seconds`, or the stranded-hold sweep would release the credits
of a job that is still working. `tests/eulen/knowledge/ingestion/test_jobs.py` asserts it
against the configured lease."""


class AttachmentIngestor(Protocol):
    """The two members this package reads off the ingestor `chat` hands it (§4.3 B7).

    `chat` owns the attachment row and issues the presigned URL, so it assembles the
    ingestion object and the worker passes it here (`worker.py`'s `IngestionJobs`). This
    package runs the pipeline and never needs the concrete class, so the shape is stated
    rather than imported: `knowledge` depends on what it uses, and `chat` remains free to
    change the rest of its ingestor without this module following.

    Structural, so the real `chat.ingestion.AttachmentIngestor` satisfies it with no
    registration and no adapter — and a test double with these two members does too.
    """

    @property
    def core(self) -> UploadIngestor:
        """The shared flow, over the attachment table (§24.1)."""
        ...

    @property
    def pipeline(self) -> Pipeline:
        """The ingestion pipeline, for the model warm-up this package's queue runs (§32.89)."""
        ...


@dataclass(frozen=True, slots=True)
class IngestionJobs:
    """Everything the job needs, assembled once per worker process."""

    database: Database
    attachments: AttachmentIngestor
    queue_name: str
    """The queue this job runs on, so it can schedule its own next look at the same one."""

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
    ctx: dict[str, Any],
    attachment_id: str,
    reservation_id: str,
    language: str,
    waited: int = 0,
) -> str:
    """§7.7's interactive path, for one upload (§24.1's long-running class).

    Returns the state the job ended in — `ready`, `failed` or `waiting` — which is what ARQ
    records as the job's result and what makes "ingested and empty" distinguishable from
    "ingested" in the worker's own log. `waited` is how many times this upload has already been
    looked for and not found.
    """
    jobs = _jobs(ctx)
    identifier = uuid.UUID(attachment_id)

    async def requeue(next_wait: int, delay: float) -> None:
        await ctx["redis"].enqueue_job(
            ingest_attachment.__name__,
            attachment_id,
            reservation_id,
            language,
            next_wait,
            _defer_by=delay,
            _queue_name=jobs.queue_name,
        )

    return await UploadJob(ingestor=jobs.attachments.core, database=jobs.database).run(
        identifier,
        uuid.UUID(reservation_id),
        language=language,
        waited=waited,
        final_attempt=int(ctx.get("job_try", 1)) >= jobs.max_tries,
        requeue=requeue,
    )


async def warm_up(ctx: dict[str, Any]) -> None:
    """Load the structural parser's models on a thread, before the first upload needs them
    (§32.89).

    Started by the process that serves this job and never awaited by it: a worker that waited
    would not take a job until the models were in, and one that failed on a Hugging Face outage
    would stop serving Deep Research and exports as well. A failure is logged, and the first
    document builds the parser itself exactly as it would have.
    """
    try:
        await asyncio.to_thread(_jobs(ctx).attachments.pipeline.warm_up)
    except Exception:
        logger.warning(
            "The structural parser could not be warmed; the first document will build it",
            exc_info=True,
        )
    else:
        logger.info("The structural parser is warm")


__all__ = [
    "CONTEXT_INGESTION",
    "INGESTION_JOB_TIMEOUT_SECONDS",
    "IngestionJobs",
    "ingest_attachment",
    "warm_up",
]
