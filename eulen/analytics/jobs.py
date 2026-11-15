"""§23 and §25's background work: the two outbox drains, health telemetry, usage rollups,
the cost-ledger reconciliation, and the account export.

Six jobs, and each one is on the queue its shape belongs to (§24.1):

| Job | Queue | Why |
|---|---|---|
| `deliver_outbound_events` | scheduled | A recurring drain; delivery is at-least-once (§23.3) |
| `deliver_memory_events` | scheduled | §11.6's memory event log, sent after the commit |
| `snapshot_health` | scheduled | §25.3's metrics, and §23.2's `system.health_snapshot` |
| `roll_usage_windows` | scheduled | §4.5's usage rollups, and §23.2's `usage.window_summary` |
| `reconcile_cost_ledger` | scheduled | §25.2's two halves, checked a day at a time |
| `run_account_export` | long-running | A complete account record is minutes, not seconds (§25.4) |

**Every one is idempotent, because §24.3 assumes at-least-once execution.** The drain
claims rows and reuses `event_id` verbatim, so a redelivery is Track A's idempotency
problem to solve and it is given the key to solve it with. The two rollup jobs mint their
outbox events with a **deterministic id derived from the window** — and, for a
continuation pass, from the cursor it started at — so a job that ran twice produces one
event rather than two, which is what `Outbox.record`'s optional `event_id` exists for.
The export returns an already-finished row untouched.

**Each recurring job schedules its own successor before doing any work**, following
`security/jobs.py`: the dispatcher deletes a due-work row once enqueued, so scheduling at
the end would lose the schedule on a failure that exhausted ARQ's retries.

**A roster larger than `USAGE_ROLLUP_BATCH` is covered by a chain of passes.** A pass
that finds more students than it covers schedules a successor whose reference carries the
last `user_id` it saw; the successor starts after that cursor, and the dispatcher hands
the reference to the job because the row itself does not survive the dispatch. A pass
that finds no more students is the end of the chain.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

from sqlalchemy import select

from eulen.accounts.credits import Budget, CreditService
from eulen.accounts.entitlements import effective_tier
from eulen.accounts.events import memory_outbox
from eulen.accounts.events.outbox import EventType, Outbox
from eulen.accounts.events.streams import AnalyticsStreams, UsageRollup
from eulen.accounts.metering import Pool, Window
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Subscription
from eulen.analytics import account_export, metrics, reconciliation
from eulen.analytics.models import AccountExport
from eulen.analytics.sender import DrainResult, OutboxSender
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.data.scheduling import DueWorkRepository, ensure_system_schedule
from eulen.inference.admission import AdmissionController
from eulen.services import notifications
from eulen.services.models import Notification, NotificationCategory
from eulen.services.notifications import Notifier

logger = logging.getLogger(__name__)

DELIVER_OUTBOUND_EVENTS: Final = "deliver_outbound_events"
DELIVER_MEMORY_EVENTS: Final = "deliver_memory_events"
SNAPSHOT_HEALTH: Final = "snapshot_health"
ROLL_USAGE_WINDOWS: Final = "roll_usage_windows"
RECONCILE_COST_LEDGER: Final = "reconcile_cost_ledger"
RUN_ACCOUNT_EXPORT: Final = "run_account_export"
"""The six job names, each the same string in the ARQ registry and in `due_work.kind`."""

CONTEXT_ANALYTICS: Final = "analytics"
"""Key under which the worker parks these jobs' collaborators."""

DRAIN_INTERVAL: Final = timedelta(seconds=30)
"""How often the outbox is drained when it is not backed up.

Half a minute, because §23.1 calls the Track A feed "low-volume" and there is no latency
requirement on it at all — Track A's own nightly reconciliation (§23.4) is the backstop,
so the drain is about being usually-prompt rather than about being fast.
"""

DRAIN_FOLLOW_UP: Final = timedelta(seconds=1)
"""How soon a full batch's successor becomes due.

A backlog drains at batch-per-second rather than batch-per-`DRAIN_INTERVAL`, which is what
keeps a burst — a plan-change storm, a resumed outage — from taking half an hour to clear.
"""

HEALTH_INTERVAL: Final = timedelta(minutes=15)
"""How often §25.3's metrics are computed and §23.2's health snapshot is emitted.

Frequent enough that a regression is noticed within a working session, infrequent enough
that the aggregate queries below are not themselves a load on the database they measure.
"""

USAGE_ROLLUP_INTERVAL: Final = timedelta(hours=1)
"""How often §4.5's usage rollups are streamed and §23.2's window summary emitted.

Hourly against a 5-hour and a 5-day window (§18.1): fine enough to see a window fill and
drain, coarse enough that a rollup is not a per-student query every minute.
"""

USAGE_ROLLUP_BATCH: Final = 500
"""Students one rollup pass covers before scheduling a successor.

The successor, not the batch, is what makes the rollup cover a roster of any size: a pass
reads one student more than this and schedules the next pass only if it finds one, so the
chain ends exactly where the roster does.
"""

USAGE_ROLLUP_FOLLOW_UP: Final = timedelta(seconds=1)
"""How soon a full rollup pass's successor becomes due.

The same second `DRAIN_FOLLOW_UP` uses: a chain whose next link is already known should
not wait an hour for it.
"""

RECONCILE_RETRY_INTERVAL: Final = timedelta(minutes=15)
"""How soon a day whose stream could not be read is tried again.

The reconciliation already waits `RECONCILIATION_DELAY` for the day's last appends to
land, so a stream read that still fails is a transport or availability problem rather
than a timing one — and the nightly row advances to the next day regardless, which is
why the retry has to exist at all. Fifteen minutes reconciles the day within the hour
once the stream reads again; while it does not, the cost is one read per interval.
"""


@dataclass(frozen=True, slots=True)
class AnalyticsJobs:
    """What §23 and §25's jobs need, built once per worker process."""

    database: Database
    storage: ObjectStorage
    streams: AnalyticsStreams
    sender: OutboxSender
    credits: CreditService
    account_rows: Sequence[account_export.AccountRows]
    """The blocks' shares of the account export (D6(a)): `agent`, `workspace` and `billing`
    hand their own tables in, because `analytics` may not read them
    (`eulen.worker.ACCOUNT_ROWS`)."""

    admission: AdmissionController | None = None
    """§25.3's queue metrics live in Redis. Optional because the five Postgres-derived
    metrics are worth computing in a deployment that cannot reach it, and because
    reporting a queue depth of zero from an unreachable Redis would be a fabricated
    number rather than a missing one."""

    notifier: Notifier | None = None
    """§17.4's deliverer, for the usage-window notice §18.8 requires **ahead of** the block.

    It lives on this job rather than on a retention one because the warning must be
    computed from the same numbers the rollup reports: two passes over the buckets an hour
    apart could tell a student they are fine and tell Track A they are nearly out, and the
    one that disagreed would be whichever ran second.

    Optional, because the rollup's other half — §4.5's stream and §23.2's summary — is
    worth producing in a process that has no notifier wired.
    """

    max_tries: int = 5
    """How many attempts a job gets before the queue abandons it (`eulen.worker.MAX_TRIES`).

    What an export needs to recognise its last attempt: a failure on any earlier one is
    retried, and only the last one may close the audit row as `failed` — writing that on
    the first attempt would make every retry a no-op, because `account_export.run` treats
    a `failed` row as closed.
    """


def _jobs(ctx: dict[str, Any]) -> AnalyticsJobs:
    jobs = ctx[CONTEXT_ANALYTICS]
    if not isinstance(jobs, AnalyticsJobs):  # pragma: no cover — wiring defect
        raise RuntimeError("The worker context carries no analytics collaborators.")
    return jobs


# --------------------------------------------------------------------- the outbox ---


async def deliver_outbound_events(ctx: dict[str, Any]) -> str:
    """Drain §23.3's outbox once (§23.2, §32.63).

    Schedules its successor first — immediately where this batch filled up, on the
    ordinary interval otherwise — then claims and delivers.

    **An unconfigured Track A drains nothing and that is correct.** Rows rest as `pending`
    until the shared secret is exchanged out of band (§29.3), which is the state Phase 3
    deliberately left them in: an event written before its sender exists is delivered once
    the sender does.
    """
    jobs = _jobs(ctx)
    now = datetime.now(UTC)

    async with jobs.database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            DELIVER_OUTBOUND_EVENTS, now + DRAIN_INTERVAL, reference=DELIVER_OUTBOUND_EVENTS
        )

    async with jobs.database.session() as session:
        result: DrainResult = await jobs.sender.drain(session, now)

    if result.claimed >= jobs.sender.batch:
        # A batch that filled up means a backlog. Schedule an immediate successor under a
        # window-specific reference so it coexists with the recurring row rather than
        # colliding with it on `(kind, reference)`.
        async with jobs.database.session() as session:
            await DueWorkRepository(session).ensure_scheduled(
                DELIVER_OUTBOUND_EVENTS,
                now + DRAIN_FOLLOW_UP,
                reference=f"{DELIVER_OUTBOUND_EVENTS}:{now.isoformat()}",
            )

    logger.info(
        "Outbox drained",
        extra={
            "claimed": result.claimed,
            "delivered": result.delivered,
            "delivery_failed": result.failed,
            "retrying": result.retrying,
        },
    )
    return f"{result.delivered}/{result.claimed}"


async def deliver_memory_events(ctx: dict[str, Any]) -> str:
    """Send §11.6's memory events that committed since the last drain (`memory_outbox`).

    Shaped as `deliver_outbound_events` is, for the same reasons: its successor is scheduled
    first, and a full batch is followed at once rather than after the interval. A sink that
    refuses a batch leaves it for the backoff; that is the drain working, not failing, so this
    job raises only where the database does.
    """
    jobs = _jobs(ctx)
    now = datetime.now(UTC)

    async with jobs.database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            DELIVER_MEMORY_EVENTS, now + DRAIN_INTERVAL, reference=DELIVER_MEMORY_EVENTS
        )

    async with jobs.database.session() as session:
        result = await memory_outbox.drain(session, jobs.streams.memory, now)

    if result.claimed >= memory_outbox.BATCH:
        async with jobs.database.session() as session:
            await DueWorkRepository(session).ensure_scheduled(
                DELIVER_MEMORY_EVENTS,
                now + DRAIN_FOLLOW_UP,
                reference=f"{DELIVER_MEMORY_EVENTS}:{now.isoformat()}",
            )

    logger.info(
        "Memory events drained",
        extra={
            "claimed": result.claimed,
            "delivered": result.delivered,
            "dropped": result.dropped,
            "retrying": result.retrying,
            "abandoned": result.abandoned,
        },
    )
    return f"{result.delivered}/{result.claimed}"


# ---------------------------------------------------------------- health snapshot ---


async def snapshot_health(ctx: dict[str, Any]) -> str:
    """Compute §25.3's metrics, alert on a breach, and tell Track A (§23.2).

    The two halves are one job on purpose. §25.3's metrics and §23.2's
    `system.health_snapshot` are the same measurement seen from inside and from outside,
    and computing them separately would let Aimware's own alerting and Track A's reporting
    disagree about the same fifteen minutes.

    **The outbox event carries a deterministic id derived from the window**, so a retried
    job produces one event rather than two — `Outbox.record`'s own note about a caller
    supplying an id when the event has a natural idempotency key.
    """
    jobs = _jobs(ctx)
    now = datetime.now(UTC)

    async with jobs.database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            SNAPSHOT_HEALTH, now + HEALTH_INTERVAL, reference=SNAPSHOT_HEALTH
        )

    async with jobs.database.session() as session:
        snapshot = await metrics.collect(session, jobs.admission, now=now)
    breaches = metrics.report(snapshot)

    window = _window_key(now, HEALTH_INTERVAL)
    async with jobs.database.session() as session:
        await Outbox(session).record(
            EventType.SYSTEM_HEALTH_SNAPSHOT,
            now,
            snapshot.as_json(),
            event_id=f"health:{window}",
        )
    return f"{len(breaches)}"


async def reconcile_cost_ledger(
    ctx: dict[str, Any],
    _due_work_id: str | None = None,
    *,
    _due_work_reference: str | None = None,
) -> str:
    """Reconcile yesterday's cost ledger against its stream (§25.2), then schedule tomorrow's.

    The day is the one that ended at least `RECONCILIATION_DELAY` ago, so a run the
    dispatcher starts late still checks the day it was scheduled for.

    **A day whose stream could not be read is retried rather than skipped.** The
    successor row advances to the next day whatever this run found, so an unreconciled
    day would otherwise never be looked at again — and noticing a stream that lost an
    append is the entire purpose of the job. The retry is a second row whose **reference
    carries the day**, so it can run after midnight has moved "yesterday" on and still
    reconcile the day it was scheduled for rather than whichever day is most recent when
    it finally runs.

    `_due_work_id` is accepted and not read: `scheduler.Dispatcher._dispatch` always
    passes it, and the row's identity is not something this job needs.
    """
    jobs = _jobs(ctx)
    now = datetime.now(UTC)
    async with jobs.database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            RECONCILE_COST_LEDGER,
            reconciliation.next_run(now),
            reference=RECONCILE_COST_LEDGER,
        )
    day = _reconcile_day(_due_work_reference, now)
    async with jobs.database.session() as session:
        result = await reconciliation.reconcile(session, jobs.credits.stream, day)
    if result.stream is None:
        async with jobs.database.session() as session:
            await DueWorkRepository(session).ensure_scheduled(
                RECONCILE_COST_LEDGER,
                now + RECONCILE_RETRY_INTERVAL,
                reference=f"{RECONCILE_COST_LEDGER}:{day.isoformat()}",
            )
        return f"{day.isoformat()} unreconciled"
    return f"{day.isoformat()} {'reconciled' if result.reconciled else 'disagrees'}"


def _reconcile_day(reference: str | None, now: datetime) -> date:
    """The day this run reconciles.

    The recurring row names no day, so it reconciles the day that ended at least
    `reconciliation.RECONCILIATION_DELAY` ago. A retry row names its day in its reference,
    because it exists for a day the stream could not be read for and may run well after
    that day stopped being yesterday.

    A reference this cannot read — one written by anything other than the retry below —
    falls back to the recurring row's day rather than guessing, the same way
    `_cursor_from_reference` falls back to the start of the roster. Reconciling is
    read-only, so a run of the wrong day costs a read rather than a wrong number.
    """
    prefix = f"{RECONCILE_COST_LEDGER}:"
    if reference is not None and reference.startswith(prefix):
        try:
            return date.fromisoformat(reference[len(prefix) :])
        except ValueError:
            pass
    return (now - reconciliation.RECONCILIATION_DELAY).date() - timedelta(days=1)


def _window_key(now: datetime, interval: timedelta) -> str:
    """A stable name for the window `now` falls in.

    Floored to the interval so two runs inside one window agree on the name — which is
    what makes the derived `event_id` an idempotency key rather than a timestamp with
    extra steps.
    """
    seconds = int(interval.total_seconds())
    floored = int(now.timestamp()) // seconds * seconds
    return datetime.fromtimestamp(floored, tz=UTC).isoformat()


# ----------------------------------------------------------------- usage rollups ---


def _successor_reference(after: uuid.UUID) -> str:
    """The reference a rollup successor carries its cursor in.

    The dispatcher enqueues a due row's reference with its job (`scheduler._dispatch`)
    because the row itself is deleted at that moment, so this string is the only place one
    pass can hand the next its starting point.
    """
    return f"{ROLL_USAGE_WINDOWS}:{after}"


def _cursor_from_reference(reference: str | None) -> uuid.UUID | None:
    """The cursor this pass was enqueued with, or `None` for the hourly row.

    A reference this cannot read — one written by anything other than
    `_successor_reference` — starts from the beginning of the roster rather than
    guessing; a pass is idempotent per window, so a restart costs a repeated read, not a
    duplicated event.
    """
    prefix = f"{ROLL_USAGE_WINDOWS}:"
    if reference is None or not reference.startswith(prefix):
        return None
    try:
        return uuid.UUID(reference[len(prefix) :])
    except ValueError:
        return None


def _summary_event_id(window: str, after: uuid.UUID | None) -> str:
    """The event id of one rollup pass.

    The window alone names the first pass; a continuation adds the cursor it started from,
    because several passes share a window once the roster outgrew one batch and their
    events must be distinct — while a retry of one pass still re-uses its own id.
    """
    return f"usage:{window}" if after is None else f"usage:{window}:{after}"


async def roll_usage_windows(
    ctx: dict[str, Any],
    _due_work_id: str | None = None,
    *,
    _due_work_reference: str | None = None,
) -> str:
    """Stream §4.5's usage rollups and emit §23.2's `usage.window_summary`.

    **Both pools per student** (§18.2). The general pool and the separate web-search quota
    are two independent budgets, and a rollup that summed them would report a student as
    comfortable while they are blocked on one of them — the exact conflation §18.2's UI
    rule exists to prevent, arriving in the analytics layer instead.

    **Nothing about money leaves here.** §23.2 keeps revenue out of Track A's vocabulary
    because Stripe is its own feed and the sole source of truth for it; this event carries
    remaining and capacity per pool, and the tier as a label.

    **A roster larger than `USAGE_ROLLUP_BATCH` is covered by a chain of passes.** The
    dispatcher hands this run the reference its due row carried (`_due_work_reference`),
    which a successor's row holds the previous pass's last `user_id` in; the pass reads the
    students after that cursor and schedules the next link with the last id it saw. Without
    the chain, the same first batch would be rolled up every hour while the rest of the
    roster never was. The id is the one injected argument not read: it is there because the
    dispatcher always passes it.
    """
    jobs = _jobs(ctx)
    now = datetime.now(UTC)
    window = _window_key(now, USAGE_ROLLUP_INTERVAL)
    after = _cursor_from_reference(_due_work_reference)

    async with jobs.database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            ROLL_USAGE_WINDOWS, now + USAGE_ROLLUP_INTERVAL, reference=ROLL_USAGE_WINDOWS
        )

    async with jobs.database.session() as session:
        statement = (
            select(Subscription)
            .join(User, User.id == Subscription.user_id)
            .where(User.deleted_at.is_(None))
            .order_by(Subscription.user_id)
            # One row more than the batch: finding it is what tells this pass the roster
            # continues, so the chain ends with the last student rather than one pass later.
            .limit(USAGE_ROLLUP_BATCH + 1)
        )
        if after is not None:
            statement = statement.where(Subscription.user_id > after)
        selected = list((await session.execute(statement)).scalars().all())
        subscriptions = selected[:USAGE_ROLLUP_BATCH]

        # Scheduled before the work it continues — the same rule as the hourly row above,
        # for the same reason: scheduling at the end would lose the chain on a failure that
        # exhausted ARQ's retries. The cursor comes from the batch just read, which is the
        # earliest moment it exists.
        if len(selected) > USAGE_ROLLUP_BATCH:
            await DueWorkRepository(session).ensure_scheduled(
                ROLL_USAGE_WINDOWS,
                now + USAGE_ROLLUP_FOLLOW_UP,
                reference=_successor_reference(subscriptions[-1].user_id),
            )

        rows: list[UsageRollup] = []
        summaries: list[dict[str, Any]] = []
        budgets: list[tuple[uuid.UUID, Budget]] = []
        for subscription in subscriptions:
            usage = await jobs.credits.usage(session, subscription, now)
            tier = effective_tier(subscription).value
            for pool in (Pool.GENERAL, Pool.WEB_SEARCH):
                budget = usage.budget(pool)
                rows.append(
                    UsageRollup(
                        occurred_at=now,
                        user_id=str(subscription.user_id),
                        tier=tier,
                        pool=pool.value,
                        remaining_5h=budget.remaining_5h,
                        remaining_5d=budget.remaining_5d,
                        capacity_5h=budget.capacity_5h,
                        capacity_5d=budget.capacity_5d,
                    )
                )
                budgets.append((subscription.user_id, budget))
            summaries.append(
                {
                    "user_id": str(subscription.user_id),
                    "tier": tier,
                    "general_remaining_5h": str(usage.general.remaining_5h),
                    "general_remaining_5d": str(usage.general.remaining_5d),
                    "web_search_remaining_5h": str(usage.web_search.remaining_5h),
                    "web_search_remaining_5d": str(usage.web_search.remaining_5d),
                }
            )

    if not summaries:
        return "0"

    # **The durable event is written first, and it gates the two best-effort halves.**
    # The event is the only one of the three that cannot be replayed: it is committed to
    # Postgres under a window-derived id, so recording it twice is impossible by
    # construction, whereas the stream append has no dedupe key. Putting the stream first —
    # which this did — meant a retry re-streamed every row before colliding on the event
    # and failing the whole job, so the rollup was both duplicated and never recorded. The
    # notices need no gate of their own (each names its descent, `_disclose_windows`), so a
    # pass that died between the event and its notices loses nothing: the next pass, an hour
    # later, finds the same windows in the same state and tells them then.
    event_id = _summary_event_id(window, after)
    async with jobs.database.session() as session:
        published = (
            await Outbox(session).record(
                EventType.USAGE_WINDOW_SUMMARY,
                now,
                {"window": window, "accounts": summaries},
                event_id=event_id,
            )
            is not None
        )
    if not published:
        # This pass's event already exists: the same window was rolled up by an earlier
        # run and this is a retry of it, or a re-dispatch after a dispatcher restart.
        # Whatever that run managed to do afterwards is what the stream and the notices
        # hold; replaying them would duplicate rows and repeat a notice.
        logger.info("Usage window already published", extra={"event_id": event_id})
        return f"{len(summaries)}"

    await jobs.streams.usage.append(*rows)
    await _disclose_windows(jobs, budgets, window=window, at=now)
    return f"{len(summaries)}"


def _low_windows(budget: Budget) -> list[str]:
    """The windows of one pool close enough to empty to say so (§18.8), by their §18.1 names.

    Either window, because §18.8's block names the **binding** one: a student comfortable on
    the 5-day window and nearly out on the 5-hour one is about to be stopped, and saying
    otherwise would be true and useless."""
    return [
        window.value
        for window, remaining, capacity in (
            (Window.FIVE_HOURS, budget.remaining_5h, budget.capacity_5h),
            (Window.FIVE_DAYS, budget.remaining_5d, budget.capacity_5d),
        )
        if notifications.approaching(remaining, capacity)
    ]


def _refilled(budget: Budget, windows: Sequence[str]) -> bool:
    """Whether every window a warning named is full again.

    Full is the honest reading of "refilled": a bucket's refill stops at its capacity
    (`accounts/buckets.py`), so a window reads exactly its capacity once it has refilled and
    never before. A window with no capacity is one this plan no longer has, and a window that
    is not there has not refilled — the warning stays open until it is, rather than telling a
    student something that refilled which they cannot spend."""
    state = {
        Window.FIVE_HOURS.value: (budget.remaining_5h, budget.capacity_5h),
        Window.FIVE_DAYS.value: (budget.remaining_5d, budget.capacity_5d),
    }
    return all(
        capacity > 0 and remaining >= capacity
        for remaining, capacity in (state[window] for window in windows)
    )


async def _latest_notices(
    database: Database, user_ids: Iterable[uuid.UUID]
) -> dict[tuple[uuid.UUID, str], Notification]:
    """The most recent usage-window notice for each of `user_ids`' pools, by `(user, pool)`.

    One statement for the whole batch: `DISTINCT ON` the pair, newest first. A pool with no
    notice is absent from the answer."""
    pool = Notification.payload["pool"].astext
    async with database.session() as session:
        found = await session.execute(
            select(Notification)
            .where(
                Notification.user_id.in_(tuple(user_ids)),
                Notification.category == NotificationCategory.USAGE_WINDOW,
            )
            .order_by(Notification.user_id, pool, Notification.created_at.desc())
            .distinct(Notification.user_id, pool)
        )
        return {(row.user_id, row.payload["pool"]): row for row in found.scalars().all()}


async def _disclose_windows(
    jobs: AnalyticsJobs,
    budgets: Sequence[tuple[uuid.UUID, Budget]],
    *,
    window: str,
    at: datetime,
) -> None:
    """§17.4's usage-window category, both of its facts: a pool running low, and that pool
    refilled — the first delivered before the wall rather than after it (§18.8).

    **Once per descent, per pool.** A window that has run low stays low for hours — a 5-day
    window refills a fifth of itself a day — and an hourly reminder of the same fact is
    precisely the re-engagement noise §17.4's "rare and factual by default" forecloses. So a
    warning opens a descent, the descent is closed by the notice that the windows it named
    are full again (which is what the warning promised: "I'll tell you exactly when it
    refills"), and only a closed descent can be warned of again. A student who runs low a
    second time before refilling has already been told, in this descent, that they are near
    the end.

    **The state is the notices themselves**, the latest per pool (`_latest_notices`): a
    warning with no refill after it is an open descent. Each notice names its place in that
    sequence as its occurrence — a warning, the refill before it; a refill, the warning it
    closes — so `(user_id, category, occurrence)` refuses a second copy of either from a
    retried or overlapping pass, rather than a key that repeats every hour.

    A student who switched the category off is recorded nothing (`Notifier.record_for`), so
    no descent opens on their behalf and nothing is sent; switched back on, they are told the
    state their windows are in then. A deployment with no notifier does the rollup and skips
    every notice, which is honest: the summary and the stream are still produced, and nothing
    claims a student was told.
    """
    if jobs.notifier is None:
        return
    latest = await _latest_notices(jobs.database, {user_id for user_id, _ in budgets})
    for user_id, budget in budgets:
        pool = budget.pool.value
        previous = latest.get((user_id, pool))
        payload: dict[str, Any]
        if previous is None or previous.payload.get("reset"):
            low = _low_windows(budget)
            if not low:
                continue
            payload = {"pool": pool, "window": window, "reset": False, "windows": low}
            after = "first" if previous is None else str(previous.id)
            occurrence = f"{pool}:approaching:{after}"
        else:
            # A warning recorded before warnings named their windows names neither, and either
            # may have been the one.
            named = previous.payload.get("windows") or [w.value for w in Window]
            if not _refilled(budget, named):
                continue
            payload = {"pool": pool, "window": window, "reset": True, "windows": named}
            occurrence = f"{pool}:refilled:{previous.id}"
        await jobs.notifier.raise_for(
            user_id,
            category=NotificationCategory.USAGE_WINDOW,
            payload=payload,
            at=at,
            occurrence=occurrence,
        )


# --------------------------------------------------------------- account export ---


async def run_account_export(ctx: dict[str, Any], export_id: str) -> str:
    """Assemble §25.4's archive for one account.

    **The audit row already exists** — the endpoint committed it before dispatching this
    job — so nothing here can produce an unaudited export. What this adds is the archive,
    the soft-deleted flag, and a terminal state.

    A failure writes a durable reason on the row rather than raising into silence (§24.3),
    because an audit row stuck at `running` forever is indistinguishable from an export
    still in flight.

    **That reason is written in its own transaction, and only on the last attempt.** The
    session this job runs in rolls back when the failure is re-raised — the re-raise is
    what asks the queue for another attempt — so a `fail()` flushed into it would be
    rolled back with everything else and leave the row at `requested` with no reason at
    all. Writing after the rollback, from a fresh session, also avoids waiting on the row
    lock the failed transaction is still holding. It waits for the final attempt because
    `account_export.run` treats a `failed` row as closed: recording the failure earlier
    would turn a transient fault into a permanently failed export.
    """
    jobs = _jobs(ctx)
    identifier = uuid.UUID(export_id)
    at = datetime.now(UTC)

    try:
        async with jobs.database.session() as session:
            row = await session.get(AccountExport, identifier)
            if row is None:
                return "missing"
            try:
                completed = await account_export.run(
                    session, jobs.storage, row, at=at, rows=jobs.account_rows
                )
            except account_export.SubjectNotFoundError:
                await account_export.fail(session, row, reason="subject_not_found", at=at)
                return "subject_not_found"
            status = completed.status.value
    except Exception as error:
        if _is_final_attempt(ctx, jobs):
            await _record_export_failure(jobs, identifier, type(error).__name__, at=at)
        raise
    return status


def _is_final_attempt(ctx: dict[str, Any], jobs: AnalyticsJobs) -> bool:
    """Whether the queue will make no further attempt at this job (`ctx["job_try"]`)."""
    return int(ctx.get("job_try", 1)) >= jobs.max_tries


async def _record_export_failure(
    jobs: AnalyticsJobs, identifier: uuid.UUID, reason: str, *, at: datetime
) -> None:
    """Close the audit row as `failed` in a transaction of its own (§24.3).

    A second transaction, because the caller re-raises so the queue can retry: the
    session that failed has already rolled back, and anything written there is gone.

    Never raises. The reason is a diagnostic and losing it is bad; replacing the failure
    the caller is about to re-raise with a different one would be worse, because that
    exception is what the queue's retry decision and the log are both about.
    """
    try:
        async with jobs.database.session() as session:
            row = await session.get(AccountExport, identifier)
            if row is None:  # pragma: no cover — the row was read a moment ago
                return
            await account_export.fail(session, row, reason=reason, at=at)
    except Exception:
        logger.exception(
            "Account export failure could not be recorded",
            extra={"account_export_id": str(identifier)},
        )
        return
    logger.error(
        "Account export failed",
        extra={"account_export_id": str(identifier), "error_reason": reason},
    )


# ------------------------------------------------------------------- schedules ---


async def ensure_analytics_schedules(database: Database, now: datetime) -> None:
    """Make sure §23 and §25's recurring rows exist (§24.4).

    Called by the dispatcher at startup — a bootstrap and a self-heal, exactly as
    `ensure_system_schedules` is. All four are due immediately: an outbox with pending
    rows should drain on the first poll after a deploy rather than half a minute later,
    and a fresh deployment's first health snapshot is the one that proves the pipeline
    works at all. §25.2's reconciliation is due at the next reconcilable day instead: until
    a day has ended there is nothing to compare.
    """
    for kind in (
        DELIVER_OUTBOUND_EVENTS,
        DELIVER_MEMORY_EVENTS,
        SNAPSHOT_HEALTH,
        ROLL_USAGE_WINDOWS,
    ):
        await ensure_system_schedule(database, kind, now)
    await ensure_system_schedule(database, RECONCILE_COST_LEDGER, reconciliation.next_run(now))


__all__ = [
    "CONTEXT_ANALYTICS",
    "DELIVER_MEMORY_EVENTS",
    "DELIVER_OUTBOUND_EVENTS",
    "DRAIN_FOLLOW_UP",
    "DRAIN_INTERVAL",
    "HEALTH_INTERVAL",
    "RECONCILE_COST_LEDGER",
    "ROLL_USAGE_WINDOWS",
    "RUN_ACCOUNT_EXPORT",
    "SNAPSHOT_HEALTH",
    "USAGE_ROLLUP_BATCH",
    "USAGE_ROLLUP_INTERVAL",
    "AnalyticsJobs",
    "deliver_memory_events",
    "deliver_outbound_events",
    "ensure_analytics_schedules",
    "reconcile_cost_ledger",
    "roll_usage_windows",
    "run_account_export",
    "snapshot_health",
]
