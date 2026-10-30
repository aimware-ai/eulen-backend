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
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.events.outbox import EventType, OutboundEvent, Outbox
from eulen.accounts.events.streams import AnalyticsStreams, TinybirdStream
from eulen.accounts.events.tinybird import CostLedgerStream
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
from eulen.data.redis import RedisConnection
from eulen.data.scheduling import DueWork
from eulen.worker import ACCOUNT_ROWS

TRACK_A_SECRET = "track-a-shared-secret-for-the-suite"
WEBHOOK = "https://track-a.example/webhooks/eulen/"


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


async def test_the_health_snapshot_emits_one_event_per_window(
    database: Database, database_settings: Any
) -> None:
    """A deterministic `event_id` derived from the window, so a retried job produces one
    event rather than two — `Outbox.record`'s own note about a natural idempotency key."""
    jobs = collaborators(database, database_settings)

    first = await analytics_jobs.snapshot_health(context(jobs))
    # The second run re-derives the same `event_id`, and recording it again is a no-op
    # rather than a primary-key violation: the outbox owns the idempotency, so a job that
    # runs twice — a redelivery, a retry, a dispatcher that restarted — does not have to
    # survive an `IntegrityError` to stay correct.
    assert await analytics_jobs.snapshot_health(context(jobs)) == first

    async with database.session() as reread:
        rows = list(
            (
                await reread.execute(
                    select(OutboundEvent).where(
                        OutboundEvent.event_type == EventType.SYSTEM_HEALTH_SNAPSHOT.value
                    )
                )
            )
            .scalars()
            .all()
        )

    assert len(rows) == 1
    assert rows[0].event_id.startswith("health:")
    assert "citation_verification_failures" in rows[0].payload["data"]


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


def test_a_pass_names_its_event_by_window_and_cursor() -> None:
    """The first pass of a window keeps the id it has always had; a continuation adds the
    cursor, so several passes can share a window while each still has its own idempotency
    key."""
    window = "2026-08-22T12:00:00+00:00"
    cursor = uuid.uuid4()

    assert analytics_jobs._summary_event_id(window, None) == f"usage:{window}"
    assert analytics_jobs._summary_event_id(window, cursor) == f"usage:{window}:{cursor}"


async def test_the_usage_rollup_reports_both_pools_and_no_money(
    database: Database, session: AsyncSession, api_settings: Any
) -> None:
    """§18.2's two independent budgets, and §23.2's "revenue is never emitted".

    A rollup that summed the pools would report a student as comfortable while they are
    blocked on one of them — the exact conflation §18.2's UI rule exists to prevent,
    arriving in the analytics layer instead.
    """
    user = User(email="student@example.edu.jo", email_verified_at=datetime.now(UTC))
    session.add(user)
    await session.flush()
    session.add(
        Subscription(
            user_id=user.id,
            tier=Tier.MACH,
            billing_interval=BillingInterval.YEAR,
            status=SubscriptionStatus.ACTIVE,
        )
    )
    await session.commit()

    await analytics_jobs.roll_usage_windows(context(collaborators(database, api_settings)))

    async with database.session() as reread:
        [event] = list(
            (
                await reread.execute(
                    select(OutboundEvent).where(
                        OutboundEvent.event_type == EventType.USAGE_WINDOW_SUMMARY.value
                    )
                )
            )
            .scalars()
            .all()
        )

    [account] = event.payload["data"]["accounts"]
    assert set(account) == {
        "user_id",
        "tier",
        "general_remaining_5h",
        "general_remaining_5d",
        "web_search_remaining_5h",
        "web_search_remaining_5d",
    }
    # Nothing about money: Stripe is Track A's own feed and the sole source of truth for it.
    assert "price" not in str(event.payload)
    assert "revenue" not in str(event.payload)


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
            tier=Tier.MACH,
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
                tier=Tier.MACH,
                billing_interval=BillingInterval.YEAR,
                status=SubscriptionStatus.ACTIVE,
            )
            for student in (first, second)
        ]
    )
    await session.commit()

    await analytics_jobs.roll_usage_windows(context(collaborators(database, api_settings)))

    successor = f"{analytics_jobs.ROLL_USAGE_WINDOWS}:{first.id}"
    async with database.session() as reread:
        assert {
            row.reference for row in await scheduled(reread, analytics_jobs.ROLL_USAGE_WINDOWS)
        } == {analytics_jobs.ROLL_USAGE_WINDOWS, successor}

    await analytics_jobs.roll_usage_windows(
        context(collaborators(database, api_settings)), _due_work_reference=successor
    )

    async with database.session() as reread:
        events = list(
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
        # The second pass found no third student, so the chain ends where the roster does.
        assert len(await scheduled(reread, analytics_jobs.ROLL_USAGE_WINDOWS)) == 2

    assert [
        account["user_id"] for event in events for account in event.payload["data"]["accounts"]
    ] == [str(first.id), str(second.id)]
    # The continuation's id carries the cursor it started from, so a retry of either pass
    # collides with its own row rather than the other's.
    assert events[0].event_id.startswith("usage:")
    assert events[1].event_id.endswith(f":{first.id}")


async def test_a_retry_of_one_rollup_pass_does_not_duplicate_its_event(
    database: Database, session: AsyncSession, api_settings: Any
) -> None:
    """The id names the window, so a second attempt inside the same hour collides with its
    own row rather than emitting the summary twice — §24.3's at-least-once assumption, met
    without Track A seeing a duplicate."""
    user = User(email="student@example.edu.jo", email_verified_at=datetime.now(UTC))
    session.add(user)
    await session.flush()
    session.add(
        Subscription(
            user_id=user.id,
            tier=Tier.MACH,
            billing_interval=BillingInterval.YEAR,
            status=SubscriptionStatus.ACTIVE,
        )
    )
    await session.commit()

    capture = CapturingUsage(accepting())
    jobs = collaborators(database, api_settings)
    jobs = replace(jobs, streams=replace(jobs.streams, usage=capture))

    await analytics_jobs.roll_usage_windows(context(jobs))

    # The second pass re-derives the same event id, and that has to be a no-op rather than
    # a collision: the stream append and §18.8's notice run after the event is recorded
    # precisely because neither can be replayed — the stream has no dedupe key, and the
    # notice is promised once per student, per pool, per window.
    assert await analytics_jobs.roll_usage_windows(context(jobs)) == "1"

    assert len(capture.batches) == 1
    assert len(capture.batches[0]) == 2, "both pools, once"

    async with database.session() as reread:
        events = list(
            (
                await reread.execute(
                    select(OutboundEvent).where(
                        OutboundEvent.event_type == EventType.USAGE_WINDOW_SUMMARY.value
                    )
                )
            )
            .scalars()
            .all()
        )

    assert len(events) == 1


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
        self, user_id: uuid.UUID, *, category: Any, payload: dict[str, Any], at: datetime
    ) -> None:
        self.raised.append((user_id, category, payload))
        return None


async def subscribed(session: AsyncSession, tier: Tier = Tier.MACH) -> User:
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
