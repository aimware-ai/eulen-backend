"""Retention for superseded corpus chunks, and the sweep for ingestions that never finished
(§10.3, §18.5, §24.1, §24.3, §24.4).

`knowledge/lifecycle.py` retires a chunk rather than deleting it, so a citation a released
answer already carries keeps resolving. That guarantee has a cost: every re-ingestion of a
changed document leaves its previous text behind, and nothing in the write path ever
removes it. This is what bounds that.

**What it deletes, and what it will not.** A superseded chunk that nothing names is kept by
nothing. One an answer or a Writer document cites, or a saved passage was taken from, is kept
for as long as that exists, whatever its age. That asymmetry is the whole point: retention
here is a consequence of the citation guarantee, never an exception to it.

**Why it is scheduled rather than done at supersession time.** A citation is written
*after* the turn that made it finishes streaming, so a document re-ingested during a turn
can have chunks that are superseded and not yet cited, and a sweep running in that instant
would delete the rows the turn is about to point at. The horizon is what makes that
impossible rather than unlikely, and it is only meaningful against a clock the write path
does not control.

**The second sweep ends the uploads nothing is working on.** A job that ran out of its time
limit, a worker that died, a queue that lost the job: each leaves an attachment or Library
item `pending` or `processing` with no one left to finish it, and a student watching a spinner
that will never resolve is the failure §24.3 forbids ("never silence"). A row in a non-terminal
ingestion state for longer than an action's lease (`metering_concurrency_lease_seconds`) cannot
be alive — the lease is by definition longer than anything this product runs — so it is ended
as `failed`/`interrupted`. The upload is intact; uploading it again starts a fresh ingestion.
The credits need no handling here: the metering sweep releases an action past the same
lease, charging nothing (`eulen/accounts/jobs.py`).

**The third job reads the DOIs of files stored without them** (§32.167): an upload from before
`corpus_documents.stated_dois`, or one a worker of the previous version wrote during a release. It
opens the stored file again in a process of its own and reads its text layer, and the text already
extracted of it for a page that is a scan. No engine reads it a second time, nobody is charged, no
outside service is asked, and the log says how many files and nothing of any.

**One scheduling mechanism** (§24.4, §32.8), the same as §32.40's retraction sweep: a
`due_work` row with a `next_run_at`, claimed with `FOR UPDATE SKIP LOCKED`, under a
system-owned reference. The job schedules its successor **before** it does any work, for
the reason `external/jobs.py` gives — the dispatcher deletes the row once it has been
enqueued, so scheduling last would lose the schedule entirely on a run that exhausted its
retries.

**Bounded per run, and convergent across runs.** One pass deletes at most
`corpus_retention_sweep_limit` chunks, so a first sweep over a long-neglected corpus takes
a predictable lock rather than one proportional to the whole backlog. What it does not
finish stays due, and the next run continues — the selection is by age, not by position,
so no cursor has to survive between runs.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Protocol

from botocore.exceptions import ClientError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, StoragePrefix, content_addressed_key
from eulen.data.scheduling import DueWorkRepository, ensure_system_schedule
from eulen.knowledge import lifecycle
from eulen.knowledge.ingestion import apart
from eulen.knowledge.ingestion.checkpoint import ORPHAN_DAYS
from eulen.knowledge.ingestion.parsers import DocumentParseError
from eulen.knowledge.models import CorpusChunk, CorpusDocument, DocumentKind
from eulen.knowledge.uploaded_papers import OPENING_PAGES, stated_dois

logger = logging.getLogger(__name__)

SWEEP_SUPERSEDED_CHUNKS: Final = "sweep_superseded_chunks"
"""The `due_work.kind` this job runs under, and its own system-owned reference."""

CONTEXT_CORPUS_RETENTION: Final = "corpus_retention"
"""Where `worker.py` puts this job's collaborators on the ARQ context."""

SWEEP_STALLED_INGESTIONS: Final = "sweep_stalled_ingestions"
"""The `due_work.kind` of the stalled-ingestion sweep, and its own system-owned reference."""

READ_STATED_DOIS: Final = "read_stated_dois"
"""The `due_work.kind` of the job that reads the DOIs of files stored without them, and its own
system-owned reference. It runs on `CorpusRetention`'s database and bucket."""

STATED_DOIS_INTERVAL: Final = timedelta(days=1)
"""How often files stored without their DOIs are looked for. Once the files of before the column are
read there are none, and a run is one query."""

STATED_DOIS_DELAY: Final = timedelta(hours=1)
"""How long after the release that brings the job it first runs. Services are deployed one by one: a
worker that is still the version before does not know the job, and its row would be lost."""

STATED_DOIS_SECONDS: Final = 600.0
"""How long into a run another file may be opened, two thirds of the job's limit
(`worker.JOB_TIMEOUT_SECONDS`). The rest of the files are the next run's."""

CONTEXT_INGESTION_SWEEP: Final = "ingestion_sweep"
"""Where `worker.py` puts the stalled-ingestion sweep's collaborators on the ARQ context."""

STALLED_SWEEP_INTERVAL: Final = timedelta(minutes=10)
"""How often stalled ingestions are looked for. A student's spinner outlives the lease by at
most this."""


@dataclass(frozen=True, slots=True)
class CorpusRetention:
    """Everything the sweep needs, assembled once per worker process."""

    database: Database

    storage: ObjectStorage
    """The bucket, because one of the three things this sweep reconciles lives there and not in
    Postgres: a page render stored by an ingestion that never came to name it
    (`lifecycle.sweep_orphaned_page_images`). The other two — superseded chunks and orphaned
    checkpoints — are rows."""

    interval: timedelta
    """How long until the next sweep. Configuration rather than a constant here, because
    it trades the size of one pass against how long retired text lingers, and both sides of
    that are deployment facts rather than properties of the algorithm."""

    older_than_days: int
    """The horizon. A chunk superseded more recently than this is never swept, however
    plainly uncited it looks — see this module's docstring on the turn that has not written
    its citation yet."""

    limit: int
    """The most chunks one pass may delete — and the most page renders, which is why the two
    share it rather than each carrying a number tuned to nobody's measurement."""


async def sweep_superseded_chunks(ctx: dict[str, Any]) -> int:
    """Delete superseded chunks past the horizon that nothing names (§10.3).

    Three sweeps under one schedule, because they are the same kind of question — what does the
    corpus no longer need — asked of the three places ingestion leaves something behind: the
    superseded chunks (`lifecycle.sweep`), the OCR checkpoint rows of a scope that never became
    a document (`lifecycle.sweep_orphan_checkpoints`), and the page renders no row names
    (`lifecycle.sweep_orphaned_page_images`).

    Returns how many chunks were removed, which is what ARQ records as the job's result and what
    makes "the sweep ran and found nothing" distinguishable from "the sweep ran" in the
    worker's own log.
    """
    retention: CorpusRetention = ctx[CONTEXT_CORPUS_RETENTION]

    async with retention.database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            SWEEP_SUPERSEDED_CHUNKS,
            datetime.now(UTC) + retention.interval,
            reference=SWEEP_SUPERSEDED_CHUNKS,
        )

    async with retention.database.session() as session:
        removed = await lifecycle.sweep(
            session,
            older_than_days=retention.older_than_days,
            limit=retention.limit,
        )

    async with retention.database.session() as session:
        orphaned = await lifecycle.sweep_orphan_checkpoints(session, older_than_days=ORPHAN_DAYS)
    if orphaned:
        logger.info(
            "Corpus retention sweep removed orphaned OCR checkpoints",
            extra={"ocr_checkpoint_rows": orphaned},
        )

    # Last, and deliberately: the object sweep is the only one that can fail on a third-party
    # service, and running it after the row sweeps means a bucket outage never costs the corpus
    # its chunk retention. A failure here fails the job, which ARQ retries — visible, and
    # repeated only until storage answers again.
    renders = await lifecycle.sweep_orphaned_page_images(
        retention.database,
        retention.storage,
        older_than_days=ORPHAN_DAYS,
        limit=retention.limit,
    )
    if renders:
        logger.info(
            "Corpus retention sweep released page renders no row names",
            extra={"page_renders": renders},
        )

    if removed == 0:
        logger.info("Corpus retention sweep found nothing to remove", extra={"chunks": 0})
    else:
        logger.info(
            "Corpus retention sweep removed superseded chunks",
            extra={"chunks": removed, "limit": retention.limit},
        )
    return removed


class StalledAttachments(Protocol):
    """The one write this package makes to `chat`'s attachment table (§4.3 B7).

    `chat` owns the row, so the sweep ends it in `chat`'s own words and this module states the
    shape rather than importing the table: `chat.ingestion.AttachmentStore` satisfies it
    structurally, and the worker hands that store to `IngestionSweep`. It takes this module's
    session so both halves of the sweep commit together, exactly as they did when the statement
    lived here.
    """

    async def end_stalled(self, session: AsyncSession, *, cutoff: datetime, now: datetime) -> int:
        """End every attachment non-terminal since before `cutoff`; return how many."""
        ...


class StalledLibraryItems(Protocol):
    """The one write this package makes to `workspace`'s Library table (§4.3 B5, D3(a)).

    `StalledAttachments`' twin: `workspace` owns `library_items`, so the sweep ends its rows in
    `workspace`'s own words — `workspace.ingestion.LibraryStore` satisfies this structurally and
    the worker hands it to `IngestionSweep` — with this module's session, so both halves of the
    sweep still commit together.
    """

    async def end_stalled(self, session: AsyncSession, *, cutoff: datetime, now: datetime) -> int:
        """End every Library item non-terminal since before `cutoff`; return how many."""
        ...


@dataclass(frozen=True, slots=True)
class IngestionSweep:
    """What the stalled-ingestion sweep needs."""

    database: Database

    horizon: timedelta
    """How long an ingestion may sit non-terminal before it is declared dead — an action's
    lease, so the two sweeps agree about when a job is no longer alive."""

    attachments: StalledAttachments
    """`chat`'s half of the sweep, which ends the attachment rows (§4.3 B7)."""

    library: StalledLibraryItems
    """`workspace`'s half of the sweep, which ends the Library items (§4.3 B5)."""


async def sweep_stalled_ingestions(ctx: dict[str, Any]) -> int:
    """End every upload that has been `pending` or `processing` past the horizon (§24.3).

    Returns how many rows were ended. Idempotent: a row already terminal is not matched, and one
    that became `ready` between the read and the write is not either, because the update names
    the states it applies to.
    """
    sweep: IngestionSweep = ctx[CONTEXT_INGESTION_SWEEP]
    now = datetime.now(UTC)
    async with sweep.database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            SWEEP_STALLED_INGESTIONS,
            now + STALLED_SWEEP_INTERVAL,
            reference=SWEEP_STALLED_INGESTIONS,
        )

    cutoff = now - sweep.horizon
    async with sweep.database.session() as session:
        attachments = await sweep.attachments.end_stalled(session, cutoff=cutoff, now=now)
        items = await sweep.library.end_stalled(session, cutoff=cutoff, now=now)
    ended = attachments + items
    if ended:
        logger.warning(
            "Stalled ingestions were ended",
            extra={
                "ingestions_ended": ended,
                "ingestion_horizon_seconds": int(sweep.horizon.total_seconds()),
            },
        )
    return ended


async def read_stated_dois(ctx: dict[str, Any]) -> int:
    """Read the DOIs that uploads stored without them print (§32.167), and return of how many files.

    A file that cannot be read says none. One the bucket or the reader did not answer for is left
    for the next run, and costs the others nothing.
    """
    retention: CorpusRetention = ctx[CONTEXT_CORPUS_RETENTION]
    async with retention.database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            READ_STATED_DOIS,
            datetime.now(UTC) + STATED_DOIS_INTERVAL,
            reference=READ_STATED_DOIS,
        )
        found = await session.execute(
            select(CorpusDocument.id, CorpusDocument.content_sha256).where(
                CorpusDocument.kind == DocumentKind.USER_UPLOAD,
                CorpusDocument.stated_dois.is_(None),
                # A kept passage and a reference are the student's own too, and have no file.
                CorpusDocument.content_sha256.is_not(None),
            )
        )
        waiting = [(document_id, digest) for document_id, digest in found.tuples() if digest]
    started = time.monotonic()
    read = 0
    for document_id, digest in waiting:
        if time.monotonic() - started > STATED_DOIS_SECONDS:
            break
        try:
            await _read_stated_dois(retention, document_id, digest)
        except Exception as error:
            # Its type alone: what a reader says of a file can quote it.
            logger.warning(
                "A stored file could not be read for the DOIs it states; the next run tries again",
                extra={"reason": type(error).__name__},
            )
        else:
            read += 1
    if waiting:
        logger.info(
            "Stored files were read for the DOIs they state",
            extra={"files_read": read, "files_waiting": len(waiting) - read},
        )
    return read


async def _read_stated_dois(
    retention: CorpusRetention, document_id: uuid.UUID, digest: str
) -> None:
    try:
        data = await retention.storage.get(content_addressed_key(StoragePrefix.ATTACHMENT, digest))
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
            raise
        data = b""
    texts: list[str] = []
    is_pdf = b"%PDF-" in data[:1024]
    if is_pdf:
        with suppress(DocumentParseError):
            texts += await asyncio.to_thread(apart.text_layer, data, pages=OPENING_PAGES)
    async with retention.database.session() as session:
        if is_pdf:
            texts += await session.scalars(
                select(CorpusChunk.text)
                .where(
                    CorpusChunk.document_id == document_id,
                    CorpusChunk.superseded_at.is_(None),
                    CorpusChunk.page <= OPENING_PAGES,
                )
                .order_by(CorpusChunk.order_index)
            )
        await session.execute(
            update(CorpusDocument)
            # Unless it was sent again meanwhile, and so read.
            .where(CorpusDocument.id == document_id, CorpusDocument.stated_dois.is_(None))
            .values(stated_dois=stated_dois(texts))
        )


async def ensure_corpus_schedules(database: Database, now: datetime) -> None:
    """Make sure the three jobs have a pending row (§24.4).

    **The sweeps are due at one interval rather than immediately**, unlike §32.40's. Nothing is
    wrong while the retention sweep has not run: an unswept corpus is merely larger than it
    needs to be, and every guarantee — the citation resolves, the superseded text is
    unreachable from retrieval — already holds without it. A fresh deployment has nothing
    superseded at all, so a sweep at boot would be a table scan that could not find anything.

    The DOIs of files already stored are read within the hour (`STATED_DOIS_DELAY`): until they are,
    a student's retracted paper says nothing.
    """
    await ensure_system_schedule(database, SWEEP_SUPERSEDED_CHUNKS, now + timedelta(days=1))
    await ensure_system_schedule(database, SWEEP_STALLED_INGESTIONS, now + STALLED_SWEEP_INTERVAL)
    await ensure_system_schedule(database, READ_STATED_DOIS, now + STATED_DOIS_DELAY)


__all__ = [
    "CONTEXT_CORPUS_RETENTION",
    "CONTEXT_INGESTION_SWEEP",
    "READ_STATED_DOIS",
    "STALLED_SWEEP_INTERVAL",
    "STATED_DOIS_DELAY",
    "SWEEP_STALLED_INGESTIONS",
    "SWEEP_SUPERSEDED_CHUNKS",
    "CorpusRetention",
    "IngestionSweep",
    "StalledAttachments",
    "ensure_corpus_schedules",
    "read_stated_dois",
    "sweep_stalled_ingestions",
    "sweep_superseded_chunks",
]
