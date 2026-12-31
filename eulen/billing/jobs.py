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

**The sweeper's retries are durable and separately budgeted.** A transient processor
failure used to consume a ten-attempt budget shared with the worker's own fast retries, so
~25 minutes of Stripe being unreachable stopped the event being retried at all — silently,
while it still looked pending. `recovery_attempts`, `next_attempt_at` and `exhausted_at`
make that a real schedule with an alert at the end of it: failures are spaced by
`RECOVERY_DELAYS` up to `MAX_RECOVERY_ATTEMPTS`, and the last one raises an error rather
than a shrug. The row is never deleted, so an exhausted event is recoverable after the
cause is fixed.

**Which queue, and why.** The post-turn class (§24.1), whose contract is "seconds, must
not block the response" — the closest match by latency requirement to a payment that has
already been acknowledged and now has to reach a student's entitlements quickly. It is
explicitly not the scheduled class, which is for recurring work, nor the long-running
class, which would put a plan change behind a Deep Research run.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import select

from eulen.billing import departures
from eulen.billing.models import StripeEvent
from eulen.billing.runtime import BillingRuntime
from eulen.billing.seats import SeatLifecycle
from eulen.billing.service import subscription_event_account
from eulen.data.engine import Database
from eulen.data.scheduling import DueWorkRepository, ensure_system_schedule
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

SWEEP_DEPARTED_PLANS: Final = "sweep_departed_plans"
"""The departure sweep's name (BLK-4, `departures.sweep`) — the ARQ registry, `due_work.kind`,
and the recurring row's `reference`."""

DEPARTURE_SWEEP_INTERVAL: Final = timedelta(minutes=15)
"""How often deleted accounts' plans are looked at.

The deletion itself asks Stripe at once, so this only decides how long a Stripe outage at that
moment, or a checkout completed after it, can delay the ending — and a plan renews at most
monthly, so a quarter of an hour is far inside any renewal. The read is the deleted accounts
still on a plan of their own that Stripe has not confirmed will end: almost always none."""

DEPARTURE_SWEEP_BUDGET: Final = timedelta(minutes=10)
"""How long one departure sweep may run: shorter than its interval, so passes never overlap."""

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

RECOVERY_DELAYS: Final = (
    timedelta(minutes=5),
    timedelta(minutes=15),
    timedelta(hours=1),
    timedelta(hours=3),
    timedelta(hours=6),
)
"""The waits between the sweeper's durable retries of one event, in order.

Bounded in both directions, for `eulen.scheduler.retry_delay`'s reasons. The first wait is
the sweep interval, so a transient failure that has already cleared by the next pass costs
nothing. The rest widen: a processor that is failing because Stripe is unreachable, or
because a bug is being deployed past, comes back in minutes at best and hours at worst, and
retrying every five minutes for two days would be a busy loop wearing a schedule's clothes.
The ceiling is six hours so a recovered system does not leave a delivered-but-unapplied plan
change waiting most of a day for its next attempt.
"""

MAX_RECOVERY_ATTEMPTS: Final = 12
"""Durable retries before an event is marked exhausted.

Twelve attempts across `RECOVERY_DELAYS` span just over two days — long enough to outlast any
transient outage or a deploy window, short enough that a permanently poisoned event stops
consuming a sweep slot within a working week. **Exhaustion is alerted, never silent**
(`exhausted_at`, and the `logger.error` that sets it): the old budget was ten attempts, which
a single failing fast path consumed in about twenty-five minutes and then stopped retrying
without saying so.

`attempts` deliberately does not bound this. It counts failures on both paths, so budgeting
on it would let the fast path exhaust the retry allowance before the first recovery attempt
was ever made.
"""


def recovery_delay(recovery_attempts: int) -> timedelta:
    """How long to wait after the `recovery_attempts`-th recovery attempt failed.

    Saturates at the last entry rather than growing, so a row that failed more times than the
    table has entries — which is only reachable if `MAX_RECOVERY_ATTEMPTS` is raised without
    extending the table — still gets a finite wait instead of an ever-larger one.
    """
    index = min(max(recovery_attempts, 1), len(RECOVERY_DELAYS)) - 1
    return RECOVERY_DELAYS[index]


async def _process(
    runtime: BillingRuntime, database: Database, event_id: str, *, recovering: bool = False
) -> bool:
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

    **`recovering` is the sweeper saying so**, and it is what spends the durable budget: the
    failure is charged to `recovery_attempts` and the next attempt is scheduled by
    `recovery_delay`, or the event is marked `exhausted_at` and alerted. The fast path passes
    nothing, because ARQ already owns that retry budget — charging the same failure to both
    would spend the durable one inside a minute, which is the defect this replaced.
    """
    try:
        async with database.session() as session:
            event = await session.get(StripeEvent, event_id, with_for_update=True)
            if event is None:
                logger.warning(
                    "Payment event vanished before processing",
                    extra={"stripe_event_id": event_id},
                )
                return False
            if event.processed_at is not None:
                return False

            event_type = event.event_type
            named = subscription_event_account(event)
            await runtime.processor.apply(session, event)
            event.attempts += 1
            event.processed_at = datetime.now(UTC)
            event.last_error = None
    except Exception as error:
        now = datetime.now(UTC)
        exhausted = False
        async with database.session() as recording:
            # Locked, as the success path is: two failures of one event recorded at the
            # same moment would otherwise each read the same count and each write one
            # higher, and the attempt count this exists to keep would under-report.
            failed = await recording.get(StripeEvent, event_id, with_for_update=True)
            if failed is not None:
                failed.attempts += 1
                failed.last_error = f"{type(error).__name__}: {error}"
                if recovering:
                    failed.recovery_attempts += 1
                    if failed.recovery_attempts >= MAX_RECOVERY_ATTEMPTS:
                        failed.exhausted_at = now
                        exhausted = True
                    else:
                        failed.next_attempt_at = now + recovery_delay(failed.recovery_attempts)
        if exhausted:
            # Error level, which is what reaches Sentry: this is the one failure in the
            # whole path that no further retry will pick up on its own, so it has to be
            # something an operator is told about rather than something they may query for.
            logger.error(
                "Payment event exhausted its recovery budget; it will not be retried",
                extra={"stripe_event_id": event_id},
            )
        raise

    logger.info(
        "Payment event processed",
        extra={"stripe_event_id": event_id, "stripe_event_type": event_type},
    )
    if named is not None:
        # After the commit, never inside it: Stripe is not called holding the subscription
        # row's lock. Only a deleted account still on a plan Stripe has not confirmed it will
        # end is asked about (`departures.end_plan`); every other account is one read.
        try:
            await departures.end_plan(database, runtime.gateway, named, attempt=event_id)
        except Exception:
            logger.warning(
                "A deleted account's plan was not asked to end; the departure sweep retries",
                exc_info=True,
                extra={"stripe_event_id": event_id},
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
    now = datetime.now(UTC)

    async with database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            SWEEP_STRIPE_EVENTS,
            now + SWEEP_INTERVAL,
            reference=SWEEP_STRIPE_EVENTS,
        )

    async with database.session() as session:
        pending = (
            (
                await session.execute(
                    select(StripeEvent.stripe_event_id)
                    .where(StripeEvent.processed_at.is_(None))
                    # Exhausted events are kept, not deleted, so a sweep that ignored the
                    # mark would retry a poisoned event forever against a table nothing
                    # prunes. The mark is what makes the retry budget finite *and* the
                    # event still recoverable by hand.
                    .where(StripeEvent.exhausted_at.is_(None))
                    # Null means due. An event that has not failed a recovery attempt yet —
                    # a fresh row, or one whose worker failed before the sweeper reached it
                    # — is collected on this pass rather than waiting out a backoff it has
                    # not earned.
                    .where(
                        StripeEvent.next_attempt_at.is_(None) | (StripeEvent.next_attempt_at <= now)
                    )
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
            if await _process(runtime, database, event_id, recovering=True):
                processed += 1
        except Exception:
            # One poisoned event must not stop the sweep. It is recorded on its own row —
            # including its next attempt, or the exhaustion alert on its last — and the next
            # one is attempted; ARQ's retry is for the per-event job, and this loop's job is
            # to make progress on everything else.
            logger.exception(
                "Payment event processing failed during sweep",
                extra={"stripe_event_id": event_id},
            )

    if processed:
        logger.info("Swept unprocessed payment events", extra={"processed_count": processed})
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


async def sweep_departed_plans(ctx: dict[str, Any]) -> int:
    """End the plans deleted accounts still hold, and reschedule (BLK-4, `departures.sweep`).

    Schedules its successor before any work, for the reason `sweep_stripe_events` gives; every
    request it makes is idempotent, so a run cut short is finished by the next one.
    """
    runtime: BillingRuntime = ctx[CONTEXT_BILLING]
    database: Database = ctx[CONTEXT_DATABASE]
    now = datetime.now(UTC)
    async with database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            SWEEP_DEPARTED_PLANS,
            now + DEPARTURE_SWEEP_INTERVAL,
            reference=SWEEP_DEPARTED_PLANS,
        )
    deadline = time.monotonic() + DEPARTURE_SWEEP_BUDGET.total_seconds()
    ended = await departures.sweep(database, runtime.gateway, now, deadline)
    if ended:
        logger.info("Deleted accounts' plans set to end", extra={"ended_count": ended})
    return ended


async def ensure_billing_schedules(database: Database, now: datetime) -> None:
    """Make sure each billing sweep has a pending row (§24.4).

    Called by the dispatcher at startup: a bootstrap on a fresh deployment, and a
    self-heal for a row lost to a job that exhausted its retries. Due immediately, so a
    restart after an incident collects the backlog — and ends the seats that ran out while
    the process was down — rather than waiting an interval to start.
    """
    for kind in (SWEEP_STRIPE_EVENTS, SWEEP_INSTITUTIONAL_SEATS, SWEEP_DEPARTED_PLANS):
        await ensure_system_schedule(database, kind, now)
