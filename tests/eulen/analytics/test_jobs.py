"""§23 and §25's scheduled work: self-scheduling, idempotent, and honest when unconfigured.

Every job here is on a queue whose class §24.1 names, and every one holds the two
properties §24.3 requires of all of them:

- **It schedules its own successor before doing any work.** The dispatcher deletes a
  due-work row once it has been enqueued, so a job that scheduled its next run at the end
  would lose the schedule entirely on a failure that exhausted ARQ's retries.
- **It is idempotent.** The two rollup jobs mint their outbox events with an id derived
  from the window — and, for a continuation pass, from the cursor it started at — so a
  job that ran twice produces one event rather than two, which is what `Outbox.record`'s
  optional `event_id` exists for.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta, tzinfo
from decimal import Decimal
from typing import Any, Final, Self

import httpx2
import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.entitlements import capacities_for
from eulen.accounts.events.outbox import EventType, OutboundEvent, Outbox
from eulen.accounts.events.streams import AnalyticsStreams, TinybirdStream
from eulen.accounts.events.tinybird import CostLedgerStream
from eulen.accounts.metering import (
    ACTION_POOL,
    AbsorbedCause,
    Action,
    Attribution,
    CreditBucket,
    CreditLedgerEntry,
    LedgerLine,
    LedgerStatus,
    LineKind,
    Pool,
    Window,
)
from eulen.accounts.models import User
from eulen.accounts.subscriptions import (
    BillingInterval,
    Subscription,
    SubscriptionStatus,
    Tier,
)
from eulen.analytics import jobs as analytics_jobs
from eulen.analytics.models import AccountExport, AccountExportStatus
from eulen.analytics.sender import OutboxSender
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, ObjectStorageNotConfiguredError
from eulen.data.redis import KeyRole, RedisConnection, namespaced_key
from eulen.data.scheduling import DueWork
from eulen.observability.health import Dependency, DependencyRegistry
from eulen.services.models import Notification, NotificationCategory
from eulen.services.notifications import Notifier
from eulen.worker import ACCOUNT_ROWS
from tests.eulen.services.written import CLIENT_ORIGIN, UNSUBSCRIBE, WritingMailer, written

TRACK_A_SECRET = "track-a-shared-secret-for-the-suite"
WEBHOOK = "https://track-a.example/webhooks/eulen/"

pytestmark = pytest.mark.usefixtures("emails_are_written")


def accepting() -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.MockTransport(lambda _request: httpx2.Response(200, json={}))
    )


def unconfigured_streams(client: httpx2.AsyncClient) -> AnalyticsStreams:
    """Three sinks with no endpoint — a skipped sink, never a failure (§32.44)."""
    return AnalyticsStreams(
        memory=TinybirdStream(client, api_url=None, token=None, datasource="memory"),
        retrieval=TinybirdStream(client, api_url=None, token=None, datasource="retrieval"),
        usage=TinybirdStream(client, api_url=None, token=None, datasource="usage"),
    )


class CapturingUsage(TinybirdStream):
    """A usage sink that records each batch the rollup would append and sends nothing.

    `unconfigured_streams` cannot tell "appended nothing" from "appended and skipped",
    which is exactly the difference a duplicated rollup turns on.
    """

    def __init__(self, client: httpx2.AsyncClient) -> None:
        super().__init__(client, api_url=None, token=None, datasource="usage")
        self.batches: list[tuple[Any, ...]] = []

    async def append(self, *rows: Any) -> bool:
        self.batches.append(rows)
        return True


def collaborators(
    database: Database, settings: Any, *, configured: bool = True
) -> analytics_jobs.AnalyticsJobs:
    client = accepting()
    return analytics_jobs.AnalyticsJobs(
        database=database,
        storage=ObjectStorage(settings),
        streams=unconfigured_streams(client),
        sender=OutboxSender(
            client,
            webhook_url=WEBHOOK if configured else None,
            secret=TRACK_A_SECRET if configured else None,
        ),
        credits=CreditService(
            settings,
            BucketEngine(RedisConnection(settings)),
            CostLedgerStream(client, api_url=None, token=None, datasource="unused"),
            database=database,
            overage_purchasable=False,
        ),
        account_rows=ACCOUNT_ROWS,
        redis=RedisConnection(settings),
        admission=None,
    )


def context(jobs: analytics_jobs.AnalyticsJobs) -> dict[str, Any]:
    return {analytics_jobs.CONTEXT_ANALYTICS: jobs}


async def scheduled(session: AsyncSession, kind: str) -> list[DueWork]:
    found = await session.execute(select(DueWork).where(DueWork.kind == kind))
    return list(found.scalars().all())


# --------------------------------------------------------------- the outbox drain ---


async def test_the_drain_schedules_its_successor_before_it_sends(
    database: Database, session: AsyncSession, database_settings: Any
) -> None:
    """The ordering §24.3 makes load-bearing: a job that scheduled at the end would lose
    the schedule on a failure that exhausted its retries."""
    await Outbox(session).record(
        EventType.USER_REGISTERED, datetime.now(UTC), {"user_id": str(uuid.uuid4())}
    )
    await session.commit()

    await analytics_jobs.deliver_outbound_events(
        context(collaborators(database, database_settings))
    )

    async with database.session() as reread:
        assert len(await scheduled(reread, analytics_jobs.DELIVER_OUTBOUND_EVENTS)) == 1


async def test_an_unconfigured_track_a_still_reschedules_and_sends_nothing(
    database: Database, session: AsyncSession, database_settings: Any
) -> None:
    """Rows rest as `pending` until the secret is exchanged out of band (§29.3), and the
    drain keeps its own schedule alive in the meantime."""
    await Outbox(session).record(
        EventType.USER_REGISTERED, datetime.now(UTC), {"user_id": str(uuid.uuid4())}
    )
    await session.commit()

    result = await analytics_jobs.deliver_outbound_events(
        context(collaborators(database, database_settings, configured=False))
    )

    assert result == "0/0"
    async with database.session() as reread:
        rows = list((await reread.execute(select(OutboundEvent))).scalars().all())
        assert [row.attempts for row in rows] == [0]


# ------------------------------------------------------------- the health snapshot ---


async def _answers() -> None:
    return None


async def _refuses() -> None:
    raise ConnectionError("unreachable")


def readiness() -> DependencyRegistry:
    """One dependency in each state readiness can report: a store that answers, a store that
    fails, an advisory service that fails, and one nobody configured."""
    registry = DependencyRegistry()
    registry.register(Dependency(name="postgres", is_configured=lambda: True, probe=_answers))
    registry.register(Dependency(name="redis", is_configured=lambda: True, probe=_refuses))
    registry.register(
        Dependency(name="inference", is_configured=lambda: True, probe=_refuses, required=False)
    )
    registry.register(Dependency(name="object_storage", is_configured=lambda: False))
    return registry


async def health_events(database: Database) -> list[OutboundEvent]:
    async with database.session() as reread:
        return list(
            (
                await reread.execute(
                    select(OutboundEvent)
                    .where(OutboundEvent.event_type == EventType.SYSTEM_HEALTH_SNAPSHOT.value)
                    .order_by(OutboundEvent.event_id)
                )
            )
            .scalars()
            .all()
        )


async def test_the_health_snapshot_sends_one_event_per_component_in_the_published_shape(
    database: Database, database_settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§23.2's `{component, status, detail}`, one event per component: a store that fails is
    `down`, an advisory service that fails is `degraded`, and a dependency nobody configured
    is not claimed at all. An empty database measures no signal, so none is sent either —
    rather than four `ok`s about traffic that never happened."""
    standing_at(monkeypatch, START)
    jobs = replace(collaborators(database, database_settings), dependencies=readiness())

    await analytics_jobs.snapshot_health(context(jobs))

    events = await health_events(database)
    assert [event.payload["data"] for event in events] == [
        {"component": "inference", "status": "degraded", "detail": "its readiness probe failed"},
        {"component": "postgres", "status": "ok", "detail": None},
        {"component": "redis", "status": "down", "detail": "its readiness probe failed"},
    ]
    window = analytics_jobs._window_key(START, analytics_jobs.HEALTH_INTERVAL)
    assert [event.event_id for event in events] == [
        f"health:{window}:inference",
        f"health:{window}:postgres",
        f"health:{window}:redis",
    ]


async def test_a_retried_health_snapshot_sends_each_component_once(
    database: Database, database_settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deterministic `event_id` per window and component, so a retried job produces one
    event per component rather than two — `Outbox.record`'s own note about a natural
    idempotency key. Recording it again is a no-op rather than a primary-key violation: the
    outbox owns the idempotency, so a job that runs twice — a redelivery, a retry, a
    dispatcher that restarted — does not have to survive an `IntegrityError` to stay
    correct."""
    standing_at(monkeypatch, START)
    jobs = replace(collaborators(database, database_settings), dependencies=readiness())

    first = await analytics_jobs.snapshot_health(context(jobs))
    assert await analytics_jobs.snapshot_health(context(jobs)) == first

    assert len(await health_events(database)) == 3


async def test_the_health_snapshot_schedules_its_successor(
    database: Database, database_settings: Any
) -> None:
    await analytics_jobs.snapshot_health(context(collaborators(database, database_settings)))

    async with database.session() as reread:
        assert len(await scheduled(reread, analytics_jobs.SNAPSHOT_HEALTH)) == 1


# --------------------------------------------------------------- the usage rollup ---


def test_a_successor_reference_round_trips_the_cursor_and_nothing_else_does() -> None:
    """`_successor_reference`'s format and `_cursor_from_reference`'s reading of it are one
    contract between two passes. The hourly row's own reference, another job's, a
    malformed cursor and no reference at all all read as `None` — start of the roster —
    rather than as a guess at somebody else's string."""
    cursor = uuid.uuid4()

    assert analytics_jobs._cursor_from_reference(analytics_jobs._successor_reference(cursor)) == (
        cursor
    )
    assert analytics_jobs._cursor_from_reference(analytics_jobs.ROLL_USAGE_WINDOWS) is None
    assert analytics_jobs._cursor_from_reference(None) is None
    assert analytics_jobs._cursor_from_reference("deliver_outbound_events:now") is None
    assert (
        analytics_jobs._cursor_from_reference(f"{analytics_jobs.ROLL_USAGE_WINDOWS}:not-a-uuid")
        is None
    )


def streaming(database: Database, settings: Any) -> tuple[analytics_jobs.AnalyticsJobs, Any]:
    """The rollup's collaborators with a usage sink that keeps what it is handed."""
    capture = CapturingUsage(accepting())
    jobs = collaborators(database, settings)
    return replace(jobs, streams=replace(jobs.streams, usage=capture)), capture


async def summaries(database: Database) -> list[OutboundEvent]:
    async with database.session() as reread:
        return list(
            (
                await reread.execute(
                    select(OutboundEvent)
                    .where(OutboundEvent.event_type == EventType.USAGE_WINDOW_SUMMARY.value)
                    .order_by(OutboundEvent.event_id)
                )
            )
            .scalars()
            .all()
        )


async def test_the_usage_rollup_streams_both_pools(
    database: Database, session: AsyncSession, api_settings: Any
) -> None:
    """§18.2's two independent budgets: a rollup that summed the pools would report a student
    as comfortable while they are blocked on one of them — the exact conflation §18.2's UI
    rule exists to prevent, arriving in the analytics layer instead."""
    user = await subscribed(session)
    jobs, capture = streaming(database, api_settings)

    await analytics_jobs.roll_usage_windows(context(jobs))

    [batch] = capture.batches
    assert [(row.user_id, row.pool) for row in batch] == [
        (str(user.id), Pool.GENERAL.value),
        (str(user.id), Pool.WEB_SEARCH.value),
    ]


# --------------------------------------- §23.2's `usage.window_summary`, per settled period ---

BOUNDARY: Final = datetime.fromtimestamp(
    int(datetime(2026, 11, 16, tzinfo=UTC).timestamp()) // (5 * 24 * 3600) * (5 * 24 * 3600),
    tz=UTC,
)
"""A five-day period's end, and so a five-hour period's too: every period of either window is
aligned on the epoch, and a five-day length is twenty-four five-hour ones."""


def settled(settings: Any) -> datetime:
    """Half an hour after both periods ending at `BOUNDARY` became final."""
    lease = timedelta(seconds=settings.metering_concurrency_lease_seconds)
    return BOUNDARY + lease + analytics_jobs.PERIOD_SETTLE_MARGIN + timedelta(minutes=30)


async def charged(
    database: Database,
    user_id: uuid.UUID,
    credits: str,  # noqa: A002
    *,
    at: datetime,
    action: Action = Action.REASONING_MESSAGE,
    from_overage: bool = False,
    status: LedgerStatus = LedgerStatus.SETTLED,
) -> None:
    """One action and its one line: `credits` charged to `user_id` at `at`. A released action's
    line is Eulen's, as `ledger.release` leaves it."""
    reservation = uuid.uuid4()
    released = status is LedgerStatus.RELEASED
    async with database.session() as session:
        session.add(
            CreditLedgerEntry(
                user_id=user_id,
                reservation_id=reservation,
                action=action,
                pool=ACTION_POOL[action],
                status=status,
                held_credits=Decimal(credits),
                from_overage=from_overage,
            )
        )
        session.add(
            LedgerLine(
                reservation_id=reservation,
                step_key="seed",
                kind=LineKind.MODEL_CALL,
                attribution=Attribution.PLATFORM if released else Attribution.STUDENT,
                cause=AbsorbedCause.FAILED_ACTION if released else None,
                purpose="chat",
                price_version="seed",
                usd=Decimal(credits) * Decimal("0.001"),
                credits=Decimal(credits),
                occurred_at=at,
                user_id=user_id,
            )
        )


async def test_a_settled_period_is_summarised_per_student_in_the_published_shape(
    database: Database,
    session: AsyncSession,
    api_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One event per student and window, `{user_id, window, credits_used, credits_limit,
    overage_credits_used}` as Track A's contract publishes it, covering exactly one period.

    `credits_used` is what the student's windows were charged in it, and nothing else: not a
    line before the period or after it, not a released action's (Eulen's, not theirs), not
    the separate web-search quota, not purchased credits — which are `overage_credits_used`.
    A student charged nothing has no summary, and nothing about money is in any of them."""
    student = await subscribed(session)
    idle = await subscribed(session)
    hour = timedelta(hours=1)
    await charged(database, student.id, "10.5", at=BOUNDARY - 2 * hour)
    await charged(database, student.id, "3", at=BOUNDARY - hour, from_overage=True)
    await charged(database, student.id, "4", at=BOUNDARY - 6 * hour)
    await charged(database, student.id, "7", at=BOUNDARY - hour, status=LedgerStatus.RELEASED)
    await charged(database, student.id, "2", at=BOUNDARY - hour, action=Action.WEB_SEARCH_CALL)
    await charged(database, student.id, "100", at=BOUNDARY + timedelta(minutes=1))
    await charged(database, student.id, "50", at=BOUNDARY - timedelta(days=5, minutes=1))
    standing_at(monkeypatch, settled(api_settings))
    plus = capacities_for(api_settings, Tier.PLUS, Pool.GENERAL)

    await analytics_jobs.roll_usage_windows(context(collaborators(database, api_settings)))

    events = await summaries(database)
    assert [event.payload["data"] for event in events] == [
        {
            "user_id": str(student.id),
            "window": "5d",
            # The five-hour period's two charges and the one six hours before the boundary.
            "credits_used": 14.5,
            "credits_limit": float(plus.five_day),
            "overage_credits_used": 3.0,
        },
        {
            "user_id": str(student.id),
            "window": "5h",
            "credits_used": 10.5,
            "credits_limit": float(plus.five_hour),
            "overage_credits_used": 3.0,
        },
    ]
    assert [event.event_id for event in events] == [
        f"usage:5d:{BOUNDARY.isoformat()}:{student.id}",
        f"usage:5h:{BOUNDARY.isoformat()}:{student.id}",
    ]
    # Stamped with the period's end: Track A buckets a summary by the day it occurred on.
    assert {event.payload["occurred_at"] for event in events} == {BOUNDARY.isoformat()}
    assert str(idle.id) not in str([event.payload for event in events])
    assert "price" not in str(events[0].payload)
    assert "revenue" not in str(events[0].payload)


async def test_a_period_is_summarised_once_however_many_passes_see_it(
    database: Database,
    session: AsyncSession,
    api_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Track A sums `credits_used` across summaries, so a period summarised twice would count
    its credits twice: a retried pass and every later pass inside the same period find the
    summary already there."""
    student = await subscribed(session)
    await charged(database, student.id, "8", at=BOUNDARY - timedelta(hours=1))
    jobs = collaborators(database, api_settings)

    for later in (timedelta(0), timedelta(0), timedelta(hours=1), timedelta(hours=3)):
        standing_at(monkeypatch, settled(api_settings) + later)
        await analytics_jobs.roll_usage_windows(context(jobs))

    assert len(await summaries(database)) == 2


async def test_a_period_still_settling_is_not_summarised(
    database: Database,
    session: AsyncSession,
    api_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Until every hold that can have charged in a period has closed, a line can still be
    written into it or moved to Eulen by a release, so its summary would carry numbers that
    later change. A pass inside that time summarises the period before it instead."""
    student = await subscribed(session)
    await charged(database, student.id, "8", at=BOUNDARY - timedelta(hours=1))
    standing_at(monkeypatch, settled(api_settings) - timedelta(hours=1))

    await analytics_jobs.roll_usage_windows(context(collaborators(database, api_settings)))

    assert await summaries(database) == []


async def test_a_soft_deleted_account_is_left_out_of_the_rollup(
    database: Database, session: AsyncSession, api_settings: Any
) -> None:
    """§4.6 hides the account from Eulen's future responses, and a usage summary sent to
    Track A is one of them."""
    user = User(
        email="gone@example.edu.jo",
        email_verified_at=datetime.now(UTC),
        deleted_at=datetime.now(UTC),
    )
    session.add(user)
    await session.flush()
    session.add(
        Subscription(
            user_id=user.id,
            tier=Tier.PLUS,
            billing_interval=BillingInterval.YEAR,
            status=SubscriptionStatus.ACTIVE,
        )
    )
    await session.commit()

    result = await analytics_jobs.roll_usage_windows(context(collaborators(database, api_settings)))

    assert result == "0"


async def test_a_full_rollup_pass_hands_its_successor_the_cursor(
    database: Database,
    session: AsyncSession,
    api_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The batch is a chain, not a ceiling.

    With `USAGE_ROLLUP_BATCH` monkeypatched to one, a two-student roster takes two passes:
    the first writes the student it covered into a successor's reference, and the second —
    handed that reference the way the dispatcher hands it — covers the student after it.
    Without the chain the same first student would be rolled up every hour and the second
    never would be.
    """
    monkeypatch.setattr(analytics_jobs, "USAGE_ROLLUP_BATCH", 1)
    first = User(
        id=uuid.UUID(int=1), email="first@example.edu.jo", email_verified_at=datetime.now(UTC)
    )
    second = User(
        id=uuid.UUID(int=2), email="second@example.edu.jo", email_verified_at=datetime.now(UTC)
    )
    session.add_all([first, second])
    await session.flush()
    session.add_all(
        [
            Subscription(
                user_id=student.id,
                tier=Tier.PLUS,
                billing_interval=BillingInterval.YEAR,
                status=SubscriptionStatus.ACTIVE,
            )
            for student in (first, second)
        ]
    )
    await session.commit()

    jobs, capture = streaming(database, api_settings)

    await analytics_jobs.roll_usage_windows(context(jobs))

    successor = f"{analytics_jobs.ROLL_USAGE_WINDOWS}:{first.id}"
    async with database.session() as reread:
        assert {
            row.reference for row in await scheduled(reread, analytics_jobs.ROLL_USAGE_WINDOWS)
        } == {analytics_jobs.ROLL_USAGE_WINDOWS, successor}

    await analytics_jobs.roll_usage_windows(context(jobs), _due_work_reference=successor)

    async with database.session() as reread:
        # The second pass found no third student, so the chain ends where the roster does.
        assert len(await scheduled(reread, analytics_jobs.ROLL_USAGE_WINDOWS)) == 2

    assert [{row.user_id for row in batch} for batch in capture.batches] == [
        {str(first.id)},
        {str(second.id)},
    ]


async def test_a_retry_of_one_rollup_pass_does_not_stream_its_rows_twice(
    database: Database, session: AsyncSession, api_settings: Any
) -> None:
    """§24.3's at-least-once execution, met by the one half of a pass that has no key of its
    own: the stream. A retry or redelivery of a dispatched pass carries its due row's id, and
    the run that streamed first marked it; a different pass — a different row — streams."""
    await subscribed(session)
    jobs, capture = streaming(database, api_settings)
    dispatched = str(uuid.uuid4())

    await analytics_jobs.roll_usage_windows(context(jobs), dispatched)
    assert await analytics_jobs.roll_usage_windows(context(jobs), dispatched) == "1"

    assert [len(batch) for batch in capture.batches] == [2], "both pools, once"

    await analytics_jobs.roll_usage_windows(context(jobs), str(uuid.uuid4()))

    assert [len(batch) for batch in capture.batches] == [2, 2]


# ------------------------------------------------------------- the account export ---


async def test_a_missing_export_row_is_reported_rather_than_raised(
    database: Database, database_settings: Any
) -> None:
    """§24.3 assumes at-least-once execution, so a job for a row that is gone is ordinary."""
    result = await analytics_jobs.run_account_export(
        context(collaborators(database, database_settings)), str(uuid.uuid4())
    )

    assert result == "missing"


async def test_an_unknown_subject_closes_the_audit_row_with_a_reason(
    database: Database, session: AsyncSession, database_settings: Any
) -> None:
    """§24.3: a job that cannot complete writes a durable failure record.

    An audit row stuck at `running` forever is indistinguishable from an export still in
    flight.
    """
    row = AccountExport(
        subject_user_id=uuid.uuid4(),
        requested_by="ops@aimware",
        reason="investigation",
        status=AccountExportStatus.REQUESTED,
    )
    session.add(row)
    await session.commit()

    result = await analytics_jobs.run_account_export(
        context(collaborators(database, database_settings)), str(row.id)
    )

    assert result == "subject_not_found"
    async with database.session() as reread:
        stored = await reread.get(AccountExport, row.id)
        assert stored is not None
        assert stored.status is AccountExportStatus.FAILED
        assert stored.error_reason == "subject_not_found"


async def test_a_failed_export_records_its_reason_when_the_queue_gives_up(
    database: Database, session: AsyncSession, database_settings: Any
) -> None:
    """§24.3's durable failure record, written by the attempt that is actually the last.

    The job re-raises so the queue retries, and re-raising is what makes the session it
    ran in roll back — so a `fail()` flushed into that session goes with it and leaves the
    row exactly as it was found. This asserts the reason survives the raise.

    Unconfigured storage is the failure: the archive assembles and cannot be stored.
    """
    subject = User(email="export@example.edu.jo", email_verified_at=datetime.now(UTC))
    session.add(subject)
    await session.flush()
    row = AccountExport(
        subject_user_id=subject.id,
        requested_by="ops@aimware",
        reason="investigation",
        status=AccountExportStatus.REQUESTED,
    )
    session.add(row)
    await session.commit()

    jobs = collaborators(database, database_settings)
    with pytest.raises(ObjectStorageNotConfiguredError):
        await analytics_jobs.run_account_export(
            {**context(jobs), "job_try": jobs.max_tries}, str(row.id)
        )

    async with database.session() as reread:
        stored = await reread.get(AccountExport, row.id)
        assert stored is not None
        assert stored.status is AccountExportStatus.FAILED
        assert stored.error_reason == "ObjectStorageNotConfiguredError"


async def test_an_earlier_failed_attempt_leaves_the_export_reopenable(
    database: Database, session: AsyncSession, database_settings: Any
) -> None:
    """A failure the queue will retry must not close the audit row.

    `account_export.run` treats a `failed` row as finished, so recording the failure on
    every attempt would turn one transient fault into a permanently failed export: the
    remaining attempts would find the closed row and do nothing.
    """
    subject = User(email="retry@example.edu.jo", email_verified_at=datetime.now(UTC))
    session.add(subject)
    await session.flush()
    row = AccountExport(
        subject_user_id=subject.id,
        requested_by="ops@aimware",
        reason="investigation",
        status=AccountExportStatus.REQUESTED,
    )
    session.add(row)
    await session.commit()

    jobs = collaborators(database, database_settings)
    with pytest.raises(ObjectStorageNotConfiguredError):
        await analytics_jobs.run_account_export({**context(jobs), "job_try": 1}, str(row.id))

    async with database.session() as reread:
        stored = await reread.get(AccountExport, row.id)
        assert stored is not None
        assert stored.status is AccountExportStatus.REQUESTED
        assert stored.error_reason is None


async def test_a_finished_export_is_returned_untouched(
    database: Database, session: AsyncSession, database_settings: Any
) -> None:
    """Idempotent: a retried job neither re-assembles a completed archive nor reopens a
    closed audit row."""
    row = AccountExport(
        subject_user_id=uuid.uuid4(),
        requested_by="ops@aimware",
        reason="investigation",
        status=AccountExportStatus.READY,
        storage_key="acct/" + "a" * 64,
        completed_at=datetime.now(UTC),
    )
    session.add(row)
    await session.commit()

    result = await analytics_jobs.run_account_export(
        context(collaborators(database, database_settings)), str(row.id)
    )

    assert result == "ready"


# ------------------------------------------------------------------- the schedules ---


async def test_the_dispatcher_seeds_every_recurring_row(database: Database) -> None:
    """§24.4's bootstrap and self-heal: a row lost to a job that exhausted its retries
    comes back on the next restart rather than staying gone."""
    now = datetime.now(UTC)

    await analytics_jobs.ensure_analytics_schedules(database, now)
    await analytics_jobs.ensure_analytics_schedules(database, now)

    async with database.session() as session:
        for kind in (
            analytics_jobs.DELIVER_OUTBOUND_EVENTS,
            analytics_jobs.DELIVER_MEMORY_EVENTS,
            analytics_jobs.SNAPSHOT_HEALTH,
            analytics_jobs.ROLL_USAGE_WINDOWS,
        ):
            rows = await scheduled(session, kind)
            assert len(rows) == 1, kind
            assert rows[0].next_run_at <= now + timedelta(seconds=1)


@pytest.mark.parametrize(
    "interval",
    [analytics_jobs.HEALTH_INTERVAL, analytics_jobs.USAGE_ROLLUP_INTERVAL],
)
def test_a_window_key_is_stable_within_its_window(interval: timedelta) -> None:
    """Floored to the interval, so two runs inside one window agree on the name — which is
    what makes the derived `event_id` an idempotency key rather than a timestamp with extra
    steps."""
    base = datetime(2026, 9, 6, 12, 0, tzinfo=UTC)

    assert analytics_jobs._window_key(base, interval) == analytics_jobs._window_key(
        base + interval / 4, interval
    )
    assert analytics_jobs._window_key(base, interval) != analytics_jobs._window_key(
        base + interval * 2, interval
    )


# --------------------------------------------- §18.8's disclosure ahead of the block ---


class RecordingNotifier:
    def __init__(self) -> None:
        self.raised: list[tuple[uuid.UUID, Any, dict[str, Any]]] = []

    async def raise_for(
        self,
        user_id: uuid.UUID,
        *,
        category: Any,
        payload: dict[str, Any],
        at: datetime,
        occurrence: str | None = None,
    ) -> None:
        written(category, payload)
        self.raised.append((user_id, category, payload))
        return None


async def subscribed(session: AsyncSession, tier: Tier = Tier.PLUS) -> User:
    user = User(email=f"{uuid.uuid4().hex[:8]}@example.edu.jo", email_verified_at=datetime.now(UTC))
    session.add(user)
    await session.flush()
    session.add(
        Subscription(
            user_id=user.id,
            tier=tier,
            billing_interval=BillingInterval.YEAR,
            status=SubscriptionStatus.ACTIVE,
        )
    )
    await session.commit()
    return user


def test_a_full_window_is_not_approaching_and_an_absent_pool_never_is() -> None:
    """A share rather than an absolute (§18.1's capacities differ by tier), and a capacity
    of zero is a pool this tier does not have rather than one about to run out."""
    from eulen.services.notifications import APPROACHING_SHARE, approaching

    assert approaching(Decimal(100), Decimal(100)) is False
    assert approaching(Decimal(100) * APPROACHING_SHARE, Decimal(100)) is True
    assert approaching(Decimal(0), Decimal(0)) is False


async def test_a_student_with_a_full_window_is_not_warned(
    database: Database, session: AsyncSession, api_settings: Any
) -> None:
    """§17.4's "rare and factual by default": a notice that fired hourly at any balance
    would be re-engagement noise."""
    await subscribed(session)
    jobs = collaborators(database, api_settings)
    notifier = RecordingNotifier()
    warned = analytics_jobs.AnalyticsJobs(
        database=jobs.database,
        storage=jobs.storage,
        streams=jobs.streams,
        sender=jobs.sender,
        credits=jobs.credits,
        account_rows=jobs.account_rows,
        redis=jobs.redis,
        notifier=notifier,  # type: ignore[arg-type]
    )

    await analytics_jobs.roll_usage_windows(context(warned))

    assert notifier.raised == []


async def test_a_rollup_without_a_notifier_still_reports_to_track_a(
    database: Database, session: AsyncSession, api_settings: Any
) -> None:
    """The summary and the stream are still produced, and nothing claims a student was
    warned — which is the honest shape for a process with no notifier wired."""
    await subscribed(session)

    result = await analytics_jobs.roll_usage_windows(context(collaborators(database, api_settings)))

    assert result == "1"


# ------------------------------------- §17.4's usage-window notice, approach and refill ---

START = datetime(2026, 11, 16, 9, 30, tzinfo=UTC)
"""An instant inside one hourly rollup window, the first rollup each test below runs at."""


class _Unstreamed:
    """§7.5's in-app channel, accepted and dropped: what these tests read is the durable row."""

    async def publish_notification(
        self,
        user_id: str,
        *,
        notification_id: str,
        category: str,
        payload: Mapping[str, Any],
    ) -> None:
        return None


def notifying(database: Database, settings: Any) -> analytics_jobs.AnalyticsJobs:
    """The rollup's collaborators with the real notifier, so a notice is a row in
    `notifications` under its real uniqueness constraint rather than an entry in a list."""
    return replace(
        collaborators(database, settings),
        notifier=Notifier(
            database,
            _Unstreamed(),
            WritingMailer(),
            client_origin=CLIENT_ORIGIN,
            unsubscribe=UNSUBSCRIBE,
        ),
    )


def standing_at(monkeypatch: pytest.MonkeyPatch, instant: datetime) -> None:
    """Run the rollup as though it were `instant`: the window it names, and the instant it
    reads every balance at — which is what refills a bucket between two passes."""

    class At(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls.fromtimestamp(instant.timestamp(), tz=tz)

    monkeypatch.setattr(analytics_jobs, "datetime", At)


async def running_low(
    database: Database, settings: Any, user_id: uuid.UUID, *, at: datetime, share: Decimal
) -> None:
    """Leave a Plus student's general five-day window at `share` of its capacity as of `at`,
    their five-hour window full, and none of their buckets in Redis — so the next read seeds
    both from these rows, exactly as a cold account's first read does.

    The five-day window, because it refills a fifth of itself a day: a student a tenth of the
    way from empty is still near the end hours later, and a notice that repeats is visible."""
    capacities = capacities_for(settings, Tier.PLUS, Pool.GENERAL)
    redis = RedisConnection(settings)
    try:
        await redis.client.delete(
            *(
                namespaced_key(KeyRole.CREDIT_BUCKET, str(user_id), pool.value, window.value)
                for pool in Pool
                for window in Window
            ),
            namespaced_key(KeyRole.CREDIT_BUCKET, str(user_id), "overage"),
        )
    finally:
        await redis.close()
    async with database.session() as session:
        await session.execute(delete(CreditBucket).where(CreditBucket.user_id == user_id))
        session.add_all(
            [
                CreditBucket(
                    user_id=user_id,
                    window=window,
                    balance=capacities.capacity(window) * (share if low else Decimal(1)),
                    last_refill_at=at,
                    capacity=capacities.capacity(window),
                    refill_per_second=capacities.refill_per_second(window),
                )
                for window, low in ((Window.FIVE_HOURS, False), (Window.FIVE_DAYS, True))
            ]
        )


async def usage_notices(database: Database, user_id: uuid.UUID) -> list[tuple[str, bool]]:
    """Every usage-window notice recorded for `user_id`, oldest first, as `(pool, reset)`."""
    async with database.session() as session:
        found = await session.execute(
            select(Notification)
            .where(
                Notification.user_id == user_id,
                Notification.category == NotificationCategory.USAGE_WINDOW,
            )
            .order_by(Notification.created_at)
        )
        return [(row.payload["pool"], row.payload["reset"]) for row in found.scalars().all()]


async def test_a_student_near_the_end_of_a_window_is_warned_once_not_every_hour(
    database: Database,
    session: AsyncSession,
    api_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§17.4's "rare and factual by default": the same fact, three hourly passes, one notice.

    Each pass is a new outbox window, so the outbox cannot make the second pass's notice the
    first one's duplicate. Only the notice's own occurrence can, and `(user_id, category,
    occurrence)` binds only a notice that names one."""
    user = await subscribed(session)
    await running_low(database, api_settings, user.id, at=START, share=Decimal("0.1"))
    jobs = notifying(database, api_settings)

    for hour in range(3):
        standing_at(monkeypatch, START + timedelta(hours=hour))
        await analytics_jobs.roll_usage_windows(context(jobs))

    assert await usage_notices(database, user.id) == [(Pool.GENERAL.value, False)]


async def test_the_window_that_ran_low_is_announced_once_it_has_refilled(
    database: Database,
    session: AsyncSession,
    api_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other half of §17.4's category, and the promise the first half makes in its own
    words: "I'll tell you exactly when it refills". Announced once, on the pass that finds
    the window full again, and not on the passes after it."""
    user = await subscribed(session)
    await running_low(database, api_settings, user.id, at=START, share=Decimal("0.1"))
    jobs = notifying(database, api_settings)

    for instant in (START, START + timedelta(days=5, hours=1), START + timedelta(days=5, hours=2)):
        standing_at(monkeypatch, instant)
        await analytics_jobs.roll_usage_windows(context(jobs))

    assert await usage_notices(database, user.id) == [
        (Pool.GENERAL.value, False),
        (Pool.GENERAL.value, True),
    ]


async def test_a_window_that_runs_low_again_after_refilling_is_warned_again(
    database: Database,
    session: AsyncSession,
    api_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once per descent, not once ever: the refill notice closes what the warning opened, so
    the next time the window runs low is a new fact, and it is told."""
    user = await subscribed(session)
    await running_low(database, api_settings, user.id, at=START, share=Decimal("0.1"))
    jobs = notifying(database, api_settings)
    refilled = START + timedelta(days=5, hours=1)
    again = refilled + timedelta(hours=1)

    for instant in (START, refilled):
        standing_at(monkeypatch, instant)
        await analytics_jobs.roll_usage_windows(context(jobs))
    await running_low(database, api_settings, user.id, at=again, share=Decimal("0.1"))
    standing_at(monkeypatch, again)
    await analytics_jobs.roll_usage_windows(context(jobs))

    assert await usage_notices(database, user.id) == [
        (Pool.GENERAL.value, False),
        (Pool.GENERAL.value, True),
        (Pool.GENERAL.value, False),
    ]
