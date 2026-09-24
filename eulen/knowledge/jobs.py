"""Retention for superseded corpus chunks (§10.3, §24.1, §24.4).

`knowledge/lifecycle.py` retires a chunk rather than deleting it, so a citation a released
answer already carries keeps resolving. That guarantee has a cost: every re-ingestion of a
changed document leaves its previous text behind, and nothing in the write path ever
removes it. This is what bounds that.

**What it deletes, and what it will not.** A superseded chunk that no `message_citations`
row references is kept by nothing — the only reason to retain it was the citation, and
there is none. A superseded chunk that *is* cited is kept for as long as the citation
exists, whatever its age. That asymmetry is the whole point: retention here is a
consequence of the citation guarantee, never an exception to it.

**Why it is scheduled rather than done at supersession time.** A citation is written
*after* the turn that made it finishes streaming, so a document re-ingested during a turn
can have chunks that are superseded and not yet cited, and a sweep running in that instant
would delete the rows the turn is about to point at. The horizon is what makes that
impossible rather than unlikely, and it is only meaningful against a clock the write path
does not control.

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

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from eulen.data.engine import Database
from eulen.data.scheduling import DueWorkRepository
from eulen.knowledge import lifecycle

logger = logging.getLogger(__name__)

SWEEP_SUPERSEDED_CHUNKS: Final = "sweep_superseded_chunks"
"""The `due_work.kind` this job runs under, and its own system-owned reference."""

CONTEXT_CORPUS_RETENTION: Final = "corpus_retention"
"""Where `worker.py` puts this job's collaborators on the ARQ context."""


@dataclass(frozen=True, slots=True)
class CorpusRetention:
    """Everything the sweep needs, assembled once per worker process."""

    database: Database

    interval: timedelta
    """How long until the next sweep. Configuration rather than a constant here, because
    it trades the size of one pass against how long retired text lingers, and both sides of
    that are deployment facts rather than properties of the algorithm."""

    older_than_days: int
    """The horizon. A chunk superseded more recently than this is never swept, however
    plainly uncited it looks — see this module's docstring on the turn that has not written
    its citation yet."""

    limit: int
    """The most chunks one pass may delete."""


async def sweep_superseded_chunks(ctx: dict[str, Any]) -> int:
    """Delete superseded chunks past the horizon that nothing cites (§10.3).

    Returns how many were removed, which is what ARQ records as the job's result and what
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

    if removed == 0:
        logger.info("Corpus retention sweep found nothing to remove", extra={"chunks": 0})
    else:
        logger.info(
            "Corpus retention sweep removed superseded chunks",
            extra={"chunks": removed, "limit": retention.limit},
        )
    return removed


async def ensure_corpus_schedules(database: Database, now: datetime) -> None:
    """Make sure the retention sweep has a pending row (§24.4).

    **Due at one interval rather than immediately**, unlike §32.40's sweep. Nothing is
    wrong while this has not run: an unswept corpus is merely larger than it needs to be,
    and every guarantee — the citation resolves, the superseded text is unreachable from
    retrieval — already holds without it. A fresh deployment has nothing superseded at all,
    so a sweep at boot would be a table scan that could not find anything.
    """
    async with database.session() as session:
        inserted = await DueWorkRepository(session).ensure_scheduled(
            SWEEP_SUPERSEDED_CHUNKS,
            now + timedelta(days=1),
            reference=SWEEP_SUPERSEDED_CHUNKS,
        )
    if inserted:
        logger.info("System schedule created", extra={"due_work_kind": SWEEP_SUPERSEDED_CHUNKS})


__all__ = [
    "CONTEXT_CORPUS_RETENTION",
    "SWEEP_SUPERSEDED_CHUNKS",
    "CorpusRetention",
    "ensure_corpus_schedules",
    "sweep_superseded_chunks",
]
