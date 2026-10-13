"""Expiring rendered exports, and ending the renders nothing finished (§16.4, §24.3, §24.4).

**Two jobs in one sweep, because they are the two ways an export row can be wrong.** A
rendered export has to become `expired` once its object is gone, or a client is handed a
URL that 404s and no way to tell that from a temporary failure. And a render that never
reached a terminal state — the worker died, the job exhausted its attempts, the process was
replaced mid-render — has to become `failed`, or a student watches `pending` forever. Both
read the same table, both run on the same schedule, and the same reasoning that puts
`lifecycle.sweep` and `sweep_stalled_ingestions` beside each other puts these two together.

**The row is expired, never deleted.** `ExportStatus.EXPIRED` is a state a client acts on:
the export list still shows what the student made, and the client asks for another render
rather than losing track of it. Deleting the row would answer "where did my export go" with
silence, which is the failure §24.3 names.

**The object is deleted here as well as by the bucket.** The lifecycle rule is what
guarantees the object eventually goes; deleting it when the row expires is what makes the
row's state agree with the storage's *now* rather than up to a day later. It is safe because
each export row names its own object (`eulen/data/objects.py`'s `named_key`) — there is no
second row that could still be drawing the same key.

**One scheduling mechanism** (§24.4, §32.8), as every other sweep here: a `due_work` row
with a `next_run_at`, claimed under a system-owned reference, rescheduled *before* the work
so a software failure cannot lose the schedule.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import select, update

from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.data.scheduling import DueWorkRepository
from eulen.workspace.models import Export, ExportStatus

logger = logging.getLogger(__name__)

SWEEP_EXPORTS: Final = "sweep_exports"
"""The `due_work.kind` this job runs under, and its own system-owned reference."""

CONTEXT_EXPORT_SWEEP: Final = "export_sweep"
"""Where `worker.py` puts this job's collaborators on the ARQ context."""

EXPORT_SWEEP_INTERVAL: Final = timedelta(hours=1)
"""How often an export is checked for expiry or a lost render.

An hour against a seven-day lifetime, so the state a client is told is never more than an
hour stale and one pass is trivial — the row it looks at has already been written."""

EXPIRED_SWEEP_LIMIT: Final = 500
"""The most rows one pass expires. Bounded for the reason `lifecycle.sweep` is: a pass over a
long-untouched table takes a predictable lock rather than one proportional to the backlog,
and what it does not reach stays due for the next run."""

RENDER_FAILED: Final = "This export did not finish rendering and can be asked for again."
"""The reason a render that never completed records (§24.3).

Deliberately general: what reached a student is that this export did not work and can be
asked for again, never the process or the storage layer that failed (§26.3)."""


@dataclass(frozen=True, slots=True)
class ExportSweep:
    """What the export sweep needs, assembled once per worker process."""

    database: Database
    storage: ObjectStorage

    horizon: timedelta
    """How long an export may sit non-terminal before it is declared dead — the hold's
    lease, so this sweep and the stranded-hold sweep agree about when a job is no longer
    alive (`knowledge/jobs.py`'s `IngestionSweep`, same number and same reason)."""


async def sweep_exports(ctx: dict[str, Any]) -> int:
    """Expire what is due and end what is stuck, returning how many rows changed.

    Idempotent in both halves: the expiry update names `ready`, so a row already expired is
    not matched; the stalled update names `pending` and `processing`, so a row that finished
    between the read and the write is not either.
    """
    sweep: ExportSweep = ctx[CONTEXT_EXPORT_SWEEP]
    now = datetime.now(UTC)
    async with sweep.database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            SWEEP_EXPORTS, now + EXPORT_SWEEP_INTERVAL, reference=SWEEP_EXPORTS
        )

    expired, keys = await _expire(sweep.database, now=now)
    stalled = await _end_stalled(sweep.database, now=now, horizon=sweep.horizon)

    for key in keys:
        try:
            await sweep.storage.delete(key)
        except Exception:
            logger.warning("An expired export's object could not be deleted", exc_info=True)

    if expired or stalled:
        logger.info(
            "Export sweep moved rows on",
            extra={"exports_expired": expired, "exports_failed": stalled},
        )
    return expired + stalled


async def _expire(database: Database, *, now: datetime) -> tuple[int, list[str]]:
    """Move every ready export past its expiry to `expired`, and give back the object keys.

    **The write is guarded on the state the read saw**, for the reason
    `sweep_stalled_ingestions` gives: a row that changed between the two must not be
    overwritten. Here the change is a *regenerate* — a student asking for an export again
    while the sweep is running — and expiring the row it just re-queued would answer their
    request with `expired` and, worse, make `render_export` skip the render it had queued
    (`ExportStatus.EXPIRED` is a terminal state a job refuses to move on from).

    Read back before letting go of the keys, so an object is only forgotten by a row this
    sweep actually expired. The order is oldest-first, so a backlog past the limit drains
    deterministically across runs rather than by whatever order the planner chose.
    """
    async with database.session() as session:
        due = await session.execute(
            select(Export.id)
            .where(
                Export.status == ExportStatus.READY,
                Export.expires_at.is_not(None),
                Export.expires_at < now,
            )
            .order_by(Export.expires_at)
            .limit(EXPIRED_SWEEP_LIMIT)
        )
        ids = tuple(due.scalars())
        if not ids:
            return 0, []

        await session.execute(
            update(Export)
            .where(Export.id.in_(ids), Export.status == ExportStatus.READY)
            .values(status=ExportStatus.EXPIRED, status_changed_at=now)
        )
        settled = await session.execute(
            select(Export.id, Export.storage_key).where(
                Export.id.in_(ids),
                Export.status == ExportStatus.EXPIRED,
                Export.storage_key.is_not(None),
            )
        )
        rows = settled.all()
        if rows:
            # The key goes with the state, so nothing a later render writes can be mistaken for
            # the object this row just stopped offering.
            await session.execute(
                update(Export)
                .where(Export.id.in_(tuple(row.id for row in rows)))
                .values(storage_key=None)
            )
    return len(rows), [row.storage_key for row in rows]


async def _end_stalled(database: Database, *, now: datetime, horizon: timedelta) -> int:
    """End every export that never reached a terminal state past the horizon (§24.3)."""
    async with database.session() as session:
        ended = await session.execute(
            update(Export)
            .where(
                Export.status.in_((ExportStatus.PENDING, ExportStatus.PROCESSING)),
                Export.status_changed_at < now - horizon,
            )
            .values(
                status=ExportStatus.FAILED,
                status_changed_at=now,
                error_reason=RENDER_FAILED,
            )
        )
    return int(getattr(ended, "rowcount", 0) or 0)


async def ensure_export_schedule(database: Database, now: datetime) -> None:
    """Make sure the export sweep has a pending row (§24.4).

    Due at one interval rather than immediately: nothing is wrong while it has not run, and
    a fresh deployment has no exports at all, so a sweep at boot would be a table scan that
    could not find anything. Losing the schedule costs only that an expired export lingers
    as `ready` a little longer — and the route still refuses it a URL, because the object is
    what the route checks against, not the row.
    """
    async with database.session() as session:
        inserted = await DueWorkRepository(session).ensure_scheduled(
            SWEEP_EXPORTS, now + EXPORT_SWEEP_INTERVAL, reference=SWEEP_EXPORTS
        )
    if inserted:
        logger.info("System schedule created", extra={"due_work_kind": SWEEP_EXPORTS})


__all__ = [
    "CONTEXT_EXPORT_SWEEP",
    "EXPIRED_SWEEP_LIMIT",
    "EXPORT_SWEEP_INTERVAL",
    "RENDER_FAILED",
    "SWEEP_EXPORTS",
    "ExportSweep",
    "ensure_export_schedule",
    "sweep_exports",
]
