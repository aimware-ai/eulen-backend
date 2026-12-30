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
outbox events with a **deterministic id** — a health event from its window and component, a
usage summary from its student, window and period — so a job that ran twice produces each
event once, which is what `Outbox.record`'s optional `event_id` exists for. The export
returns an already-finished row untouched.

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
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts.credits import Budget, CreditService
from eulen.accounts.entitlements import capacities_for, effective_tier
from eulen.accounts.events import memory_outbox
from eulen.accounts.events.outbox import EventType, OutboundEvent, Outbox
from eulen.accounts.events.streams import AnalyticsStreams, UsageRollup
from eulen.accounts.metering import (
    WINDOW_SECONDS,
    Attribution,
    CreditLedgerEntry,
    LedgerLine,
    LedgerStatus,
    Pool,
    Window,
)
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Subscription
from eulen.analytics import account_export, metrics, reconciliation
from eulen.analytics.models import AccountExport
from eulen.analytics.sender import DrainResult, OutboxSender
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.data.redis import KeyRole, RedisConnection, namespaced_key
from eulen.data.scheduling import DueWorkRepository, ensure_system_schedule
from eulen.inference.admission import AdmissionController
from eulen.observability.health import DependencyRegistry, DependencyState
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
"""How often §4.5's usage rollups are streamed, and settled periods summarised for Track A.

Hourly against a 5-hour and a 5-day window (§18.1): fine enough to see a window fill and
drain, coarse enough that a rollup is not a per-student query every minute. A period's
summary (`_summarise_period`) is written by the first pass after it settles.
"""

PERIOD_SETTLE_MARGIN: Final = timedelta(minutes=15)
"""How long past the action lease a period waits before it is summarised (`_settled_period`):
three of `sweep_holds`' five-minute passes, the last of which releases any action the lease
let lapse."""

PASS_MARKER: Final = "usage-rollup-pass"
"""The cache-role segment a rollup pass's stream marker sits under (`_first_run`)."""

PASS_MARKER_TTL: Final = USAGE_ROLLUP_INTERVAL * 2
"""How long a pass's marker lasts: well past any retry or redelivery of that pass, which ends
within its job timeout, and the key — a due row's id — is never reused."""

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

    redis: RedisConnection
    """Where a usage rollup pass marks that it has streamed (`_first_run`), so a retry of the
    pass does not stream its rows twice."""

    dependencies: DependencyRegistry | None = None
    """What readiness probes, built over this process's own clients, for §23.2's
    `system.health_snapshot` (`_dependency_components`). Optional, because the snapshot's
    signals are worth sending from a process that registered none."""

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

    **One event per component, in the published shape** `{component, status, detail}`: the
    dependencies readiness probes (`_dependency_components`) and the three thresholded signals
    (`metrics.Snapshot.components`). A component nothing measured this window sends nothing,
    rather than `ok`.

    **Each event's id is derived from the window and its component**, so a retried job
    produces one event per component rather than two — `Outbox.record`'s own note about a
    caller supplying an id when the event has a natural idempotency key.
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
    components = (*await _dependency_components(jobs.dependencies), *snapshot.components())

    window = _window_key(now, HEALTH_INTERVAL)
    async with jobs.database.session() as session:
        outbox = Outbox(session)
        for component in components:
            await outbox.record(
                EventType.SYSTEM_HEALTH_SNAPSHOT,
                now,
                component.as_data(),
                event_id=f"health:{window}:{component.component}",
            )
    return f"{len(breaches)}"


async def _dependency_components(
    dependencies: DependencyRegistry | None,
) -> tuple[metrics.ComponentHealth, ...]:
    """Each dependency readiness reports on, as §23.2's component, by the name readiness
    gives it (`postgres`, `redis`, `object_storage`, `inference`).

    Probed here, by this process, exactly as `/health/ready` probes them (§25.5). A store this
    process cannot serve without that fails is `down`; an advisory service that fails — the
    model provider — is `degraded`, because §25.5 makes its outage a degraded feature rather
    than an unservable instance. A dependency that is not configured, or has no probe, is
    left out: readiness never claims it `ok`, and neither does this.
    """
    if dependencies is None:
        return ()
    found: list[metrics.ComponentHealth] = []
    for name, state in (await dependencies.evaluate()).items():
        if state is DependencyState.OK:
            found.append(metrics.ComponentHealth(name, metrics.HealthStatus.OK, None))
        elif state is DependencyState.FAILING:
            status = (
                metrics.HealthStatus.DOWN
                if dependencies.is_required(name)
                else metrics.HealthStatus.DEGRADED
            )
            found.append(metrics.ComponentHealth(name, status, "its readiness probe failed"))
    return tuple(found)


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
    roster never was. The due row's id (`_due_work_id`) names the pass itself: a retry or a
    redelivery of it carries the same one, and is what the stream's marker is kept under
    (`_first_run`).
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

    if not subscriptions:
        return "0"

    # **Track A's summaries and the student's notices first, the stream last.** The first two
    # are idempotent by construction — each summary is keyed on its student, window and
    # period, each notice on its place in its pool's descent — so a pass that is retried, or
    # dispatched twice, repeats neither. The stream has no key at all, so it is appended once
    # per dispatched pass (`_first_run`) and after everything that could still fail, which is
    # what keeps a retry from re-streaming rows the first attempt already sent. A run no
    # dispatcher started — one called by hand — names no pass, and streams.
    for kind in Window:
        await _summarise_period(jobs, subscriptions, kind, now)
    await _disclose_windows(jobs, budgets, window=window, at=now)
    if _due_work_id is None or await _first_run(jobs.redis, _due_work_id):
        await jobs.streams.usage.append(*rows)
    else:
        logger.info("Usage rollup pass already streamed", extra={"due_work_id": _due_work_id})
    return f"{len(subscriptions)}"


def _settled_period(
    now: datetime, kind: Window, settings: AppSettings
) -> tuple[datetime, datetime]:
    """The latest period of `kind` whose charges are final, as `(start, end)`.

    Periods are a window's length, aligned on the Unix epoch, so every pass — and every
    process — names the same ones. **Final** means every action that can have charged within
    it has settled or been released: a student line can still be written, or moved to Eulen by
    a failed action's release (`ledger.release`), until its action closes, and none outlives
    `metering_concurrency_lease_seconds` by more than one of `sweep_holds`' five-minute passes.
    `PERIOD_SETTLE_MARGIN` covers that pass with room to spare, so a summary is written once,
    with its final numbers, rather than early with numbers that later change.
    """
    length = WINDOW_SECONDS[kind]
    settled = now - timedelta(seconds=settings.metering_concurrency_lease_seconds)
    end = int((settled - PERIOD_SETTLE_MARGIN).timestamp()) // length * length
    return datetime.fromtimestamp(end - length, tz=UTC), datetime.fromtimestamp(end, tz=UTC)


def _period_event_id(kind: Window, end: datetime, user_id: uuid.UUID) -> str:
    """One student's summary of one period: the same id however many passes produce it."""
    return f"usage:{kind.value}:{end.isoformat()}:{user_id}"


async def _charged_between(
    session: AsyncSession, user_ids: Sequence[uuid.UUID], *, start: datetime, end: datetime
) -> dict[uuid.UUID, tuple[Decimal, Decimal]]:
    """What each of `user_ids` was charged in `[start, end)`, as `(windows, purchased)`.

    Read from the student's own ledger lines, because a line is one charge at one instant
    (`occurred_at`) and so falls in exactly one period, where an action can charge across a
    boundary — its post-turn work lands after it settles (`CreditService.charge_post_turn`). Only
    lines of settled actions: a released action's lines became Eulen's (`ledger.release`), and
    a student line is exactly a credit the student was charged. **Windows** are the general
    pool's two windows, the budget `credits_limit` names; the web-search quota is a separate
    budget the contract has no field for (§18.2). **Purchased** credits are one balance
    whichever pool drew them (§18.7). A student charged nothing is absent.
    """
    windows = and_(
        CreditLedgerEntry.pool == Pool.GENERAL, CreditLedgerEntry.from_overage.is_(False)
    )
    purchased = CreditLedgerEntry.from_overage.is_(True)
    found = await session.execute(
        select(
            LedgerLine.user_id,
            func.coalesce(func.sum(LedgerLine.credits).filter(windows), 0),
            func.coalesce(func.sum(LedgerLine.credits).filter(purchased), 0),
        )
        .join(CreditLedgerEntry, CreditLedgerEntry.reservation_id == LedgerLine.reservation_id)
        .where(
            LedgerLine.user_id.in_(user_ids),
            LedgerLine.attribution == Attribution.STUDENT,
            LedgerLine.occurred_at >= start,
            LedgerLine.occurred_at < end,
            CreditLedgerEntry.status == LedgerStatus.SETTLED,
        )
        .group_by(LedgerLine.user_id)
    )
    return {
        user_id: (Decimal(used), Decimal(bought))
        for user_id, used, bought in found.all()
        if used or bought
    }


async def _summarise_period(
    jobs: AnalyticsJobs, subscriptions: Sequence[Subscription], kind: Window, now: datetime
) -> int:
    """§23.2's `usage.window_summary` for one window: one event per student charged in the
    latest settled period of it (`_settled_period`), in the published shape. Returns how
    many it recorded.

    **The period is the window's length, and each summary covers its own**, because Track A
    sums `credits_used` across every summary of a window, by window and by day: periods that
    tile time make that sum the credits actually used, where an hourly look at a rolling
    window would count each credit five times over on the 5-hour window and 120 times on the
    5-day one. `credits_limit` is the window's capacity on the student's plan when the summary
    is written. A student charged nothing in the period has no summary: it would change no
    figure Track A reports but the count, and at Track A's default throttle (300 a minute)
    one event per student per period would outrun a large roster.

    **Each summary is written once.** Its id names the student, the window and the period,
    so a pass that runs twice records nothing new, and every later pass inside the same
    period finds it already there, by one read for the whole batch.
    """
    settings = jobs.credits.settings
    start, end = _settled_period(now, kind, settings)
    by_user = {subscription.user_id: subscription for subscription in subscriptions}
    async with jobs.database.session() as session:
        charged = await _charged_between(session, tuple(by_user), start=start, end=end)
        if not charged:
            return 0
        ids = {user_id: _period_event_id(kind, end, user_id) for user_id in charged}
        recorded = set(
            (
                await session.execute(
                    select(OutboundEvent.event_id).where(
                        OutboundEvent.event_id.in_(tuple(ids.values()))
                    )
                )
            )
            .scalars()
            .all()
        )
        outbox = Outbox(session)
        written = 0
        for user_id, (used, bought) in charged.items():
            if ids[user_id] in recorded:
                continue
            capacity = capacities_for(settings, effective_tier(by_user[user_id]), Pool.GENERAL)
            await outbox.record(
                EventType.USAGE_WINDOW_SUMMARY,
                end,
                {
                    "user_id": str(user_id),
                    "window": kind.value,
                    # JSON numbers, as the contract types them.
                    "credits_used": float(used),
                    "credits_limit": float(capacity.capacity(kind)),
                    "overage_credits_used": float(bought),
                },
                event_id=ids[user_id],
            )
            written += 1
    return written


async def _first_run(redis: RedisConnection, due_work_id: str) -> bool:
    """Whether this is the first run of the rollup pass dispatched as `due_work_id`, claiming
    it if so.

    The stream's guard (`roll_usage_windows`): one marker per dispatched pass, set only where
    absent and kept for `PASS_MARKER_TTL`, so the run that sets it streams and a retry or
    redelivery of the same pass — which carries the same due row id — does not. Claimed before
    the append rather than after, so a run that dies in between loses its rows instead of a
    later run sending them twice: the failure mode a best-effort sink already has
    (`TinybirdStream.append`).
    """
    claimed = await redis.client.set(
        namespaced_key(KeyRole.CACHE, PASS_MARKER, due_work_id),
        "1",
        nx=True,
        ex=int(PASS_MARKER_TTL.total_seconds()),
    )
    return bool(claimed)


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
