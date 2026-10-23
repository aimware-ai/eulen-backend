"""Webhook processing and the sweeper that guarantees it (§19.2, §24.1, §24.3, §24.4).

**Two paths reach the same job, and that redundancy is the design.** The webhook route
dispatches an event the moment it has persisted it, which is the fast path; a scheduled
sweeper claims anything still unprocessed, which is the path that makes the fast one
non-critical. §19.2's ordering — persist, acknowledge, *then* dispatch — is only safe
because something eventually collects what a dispatch dropped, and this is that
something.

**Idempotent, as §24.3 requires**, and keyed on the Stripe event id in three places at
once: the ARQ job id, the `processed_at` guard here, and the underlying handlers'
own idempotency. Running this twice on one event changes nothing the first run did not
already do.

**A failure is recorded on the row, not swallowed.** `attempts` and `last_error` are
what turn a poisoned event into something visible rather than into a plan change that
silently never happened (§24.3). The exception is re-raised so the worker's bounded
backoff gets its turn (`eulen/worker.py`'s `retrying`), and the sweeper picks the row up
again afterwards regardless.

**Which queue, and why.** The post-turn class (§24.1), whose contract is "seconds, must
not block the response" — the closest match by latency requirement to a payment that has
already been acknowledged and now has to reach a student's entitlements quickly. It is
explicitly not the scheduled class, which is for recurring work, nor the long-running
class, which would put a plan change behind a Deep Research run.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import select

from eulen.billing.models import StripeEvent
from eulen.billing.runtime import BillingRuntime
from eulen.billing.seats import SeatLifecycle
from eulen.data.engine import Database
from eulen.data.scheduling import DueWorkRepository
from eulen.security.jobs import CONTEXT_DATABASE

logger = logging.getLogger(__name__)

PROCESS_STRIPE_EVENT: Final = "process_stripe_event"
"""The per-event job's name, shared by the ARQ registry and the webhook's dispatch."""

SWEEP_STRIPE_EVENTS: Final = "sweep_stripe_events"
"""The recurring sweeper's name, shared by the ARQ registry, `due_work.kind`, and the
`reference` that makes the recurring row unique."""

CONTEXT_BILLING: Final = "billing"
"""Key under which the worker's startup hook parks the billing runtime."""

SWEEP_INSTITUTIONAL_SEATS: Final = "sweep_institutional_seats"
"""The seat sweep's name (§32.101) — the ARQ registry, `due_work.kind`, and the recurring
row's `reference`."""

CONTEXT_SEATS: Final = "seats"
"""Key under which the worker parks the seat sweep's collaborators (`SeatLifecycle`)."""

SEAT_SWEEP_INTERVAL: Final = timedelta(minutes=15)
"""How often seats are looked at.

A seat ends at an instant a contract names, and nothing about it needs a finer clock than a
quarter of an hour: a student on a seat that has just ended keeps their plan for at most that
long while Stripe answers, and for up to `seats.RETRY_WINDOW` while a consented fallback waits
on a Stripe that does not. The read is a partial-index scan of the accounts on a seat, paged
by key and bounded by `seats.SWEEP_BUDGET`, which is shorter than this interval."""

SWEEP_INTERVAL: Final = timedelta(minutes=5)
"""How often the sweeper runs.

Five minutes: short enough that a dropped dispatch delays a student's upgrade by minutes
rather than hours, long enough that the query — an indexed scan of unprocessed rows,
almost always empty — costs nothing worth counting.
"""

SWEEP_BATCH: Final = 100
"""Events one sweep processes.

A bound rather than a target. An unbounded sweep after an outage would hold one worker
for as long as the backlog takes and re-run the whole thing on any failure; a bounded one
drains at a steady rate across successive runs.
"""

MAX_ATTEMPTS: Final = 10
"""Attempts before the sweeper stops re-picking an event.

The row is never deleted and `last_error` keeps saying why, so a genuinely poisoned event
becomes a visible, queryable fact rather than an infinite loop against the database. Ten
is well past any transient failure and well short of a permanent one.
"""


async def _process(runtime: BillingRuntime, database: Database, event_id: str) -> bool:
    """Apply one persisted event. Returns whether it was processed on this call.

    The whole unit of work is one transaction: the plan transition, its
    `entitlement_snapshots` row, its Track A outbox event and the `processed_at` stamp
    commit together. A `processed_at` written in a second transaction could commit after
    the change it describes had rolled back, which is a plan Eulen believes it applied
    and did not.

    `SELECT ... FOR UPDATE` on the row is what makes the fast path and the sweeper safe
    against each other: a dispatched job and a sweep that reached the same event at the
    same moment serialise on the row rather than both applying it.

    **The attempt count is written exactly once, on whichever path is taken.** On failure
    it is recorded in a *second* transaction, because the first one has rolled back and
    an attempt count that vanished with the failure it was counting would make a poisoned
    event look untouched on every inspection.
    """
    try:
        async with database.session() as session:
            event = await session.get(StripeEvent, event_id, with_for_update=True)
            if event is None:
                logger.warning(
                    "Stripe event vanished before processing",
                    extra={"stripe_event_id": event_id},
                )
                return False
            if event.processed_at is not None:
                return False

            event_type = event.event_type
            await runtime.processor.apply(session, event)
            event.attempts += 1
            event.processed_at = datetime.now(UTC)
            event.last_error = None
    except Exception as error:
        async with database.session() as recording:
            # Locked, as the success path is: two failures of one event recorded at the
            # same moment would otherwise each read the same count and each write one
            # higher, and the attempt count this exists to keep would under-report.
            failed = await recording.get(StripeEvent, event_id, with_for_update=True)
            if failed is not None:
                failed.attempts += 1
                failed.last_error = f"{type(error).__name__}: {error}"
        raise

    logger.info(
        "Stripe event processed",
        extra={"stripe_event_id": event_id, "stripe_event_type": event_type},
    )
    return True


async def process_stripe_event(ctx: dict[str, Any], event_id: str) -> bool:
    """Apply one webhook event (§19.2). Idempotent."""
    runtime: BillingRuntime = ctx[CONTEXT_BILLING]
    database: Database = ctx[CONTEXT_DATABASE]
    return await _process(runtime, database, event_id)


async def sweep_stripe_events(ctx: dict[str, Any]) -> int:
    """Process every event a dispatch missed, and schedule the next sweep (§24.4).

    **Schedules its successor before it does any work**, on the same reasoning §5.1's
    list refresh records: the dispatcher deletes a `due_work` row once it has enqueued
    it, so a job that scheduled its next run at the end would lose the schedule entirely
    on a failure that exhausted ARQ's retries. Scheduling first means the worst case is a
    skipped sweep, not a sweeper that never runs again.
    """
    runtime: BillingRuntime = ctx[CONTEXT_BILLING]
    database: Database = ctx[CONTEXT_DATABASE]

    async with database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            SWEEP_STRIPE_EVENTS,
            datetime.now(UTC) + SWEEP_INTERVAL,
            reference=SWEEP_STRIPE_EVENTS,
        )

    async with database.session() as session:
        pending = (
            (
                await session.execute(
                    select(StripeEvent.stripe_event_id)
                    .where(StripeEvent.processed_at.is_(None))
                    .where(StripeEvent.attempts < MAX_ATTEMPTS)
                    .order_by(StripeEvent.created_at)
                    .limit(SWEEP_BATCH)
                )
            )
            .scalars()
            .all()
        )

    processed = 0
    for event_id in pending:
        try:
            if await _process(runtime, database, event_id):
                processed += 1
        except Exception:
            # One poisoned event must not stop the sweep. It is recorded on its own row
            # and the next one is attempted; ARQ's retry is for the per-event job, and
            # this loop's job is to make progress on everything else.
            logger.exception(
                "Stripe event processing failed during sweep",
                extra={"stripe_event_id": event_id},
            )

    if processed:
        logger.info("Swept unprocessed Stripe events", extra={"processed_count": processed})
    return processed


async def sweep_institutional_seats(ctx: dict[str, Any]) -> str:
    """Notify, end and carry on the seats whose term is ending, and reschedule (§32.101).

    Schedules its successor before any work, for the reason `sweep_stripe_events` gives;
    every pass inside is idempotent, so a run cut short is finished by the next one.
    """
    lifecycle: SeatLifecycle = ctx[CONTEXT_SEATS]
    database: Database = ctx[CONTEXT_DATABASE]
    now = datetime.now(UTC)
    async with database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            SWEEP_INSTITUTIONAL_SEATS,
            now + SEAT_SWEEP_INTERVAL,
            reference=SWEEP_INSTITUTIONAL_SEATS,
        )
    report = await lifecycle.sweep(now)
    logger.info("Institutional seats swept", extra={"seat_sweep": str(report)})
    return str(report)


async def ensure_billing_schedules(database: Database, now: datetime) -> None:
    """Make sure each billing sweep has a pending row (§24.4).

    Called by the dispatcher at startup: a bootstrap on a fresh deployment, and a
    self-heal for a row lost to a job that exhausted its retries. Due immediately, so a
    restart after an incident collects the backlog — and ends the seats that ran out while
    the process was down — rather than waiting an interval to start.
    """
    for kind in (SWEEP_STRIPE_EVENTS, SWEEP_INSTITUTIONAL_SEATS):
        async with database.session() as session:
            inserted = await DueWorkRepository(session).ensure_scheduled(kind, now, reference=kind)
        if inserted:
            logger.info("System schedule created", extra={"due_work_kind": kind})
