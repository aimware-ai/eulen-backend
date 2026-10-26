"""The durable outbox for the Track A feed (§23.2, §23.3, §32.63).

Two of §29.2's non-optional outbox properties are asserted here — **`event_id` is the
row's own key, so a retry cannot invent one**, and **the event is written in the same
transaction as its cause**. The third, that the signature is computed over raw bytes,
belongs to the Phase 12 sender and is not asserted against code that does not exist.

The envelope is fixed when the event is created rather than rebuilt at send time, and
that is the property most of these tests are really about: §23.2 signs the raw body
bytes and §23.4's reconciliation endpoint must return "exactly what was or should have
been sent", neither of which survives an envelope reassembled by whatever code happens to
be deployed when it goes out.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.analytics.outbox import (
    SCHEMA_VERSION,
    DeliveryStatus,
    EventType,
    OutboundEvent,
    Outbox,
)
from eulen.data.base import Base
from eulen.data.engine import Database


async def _all(session: AsyncSession) -> list[OutboundEvent]:
    return list((await session.execute(select(OutboundEvent))).scalars().all())


TABLE = Base.metadata.tables[OutboundEvent.__tablename__]
"""The mapped table, read from the metadata rather than off the class.

`Model.__table__` is typed as a generic `FromClause`, which has neither a primary key
nor indexes as far as a type checker is concerned. The metadata holds the real `Table`.
"""


# ------------------------------------------------------------------ the vocabulary ---


def test_the_v1_vocabulary_is_track_as_published_one() -> None:
    """§23.2's six types, verbatim. Track A owns the contract and Eulen implements it as
    published — the dependency direction is deliberately one-way and Eulen does not
    negotiate changes to it."""
    assert {event.value for event in EventType} == {
        "user.registered",
        "user.plan_changed",
        "usage.window_summary",
        "abuse.flag_raised",
        "system.health_snapshot",
        "institution.license_activated",
    }


def test_revenue_is_absent_from_the_vocabulary() -> None:
    """§23.2: financial reporting is Stripe's feed, received by Track A directly. Eulen
    must never emit an event that competes with Stripe as the source of truth for
    money."""
    forbidden = ("revenue", "payment", "invoice", "charge", "refund", "mrr")
    for event in EventType:
        assert not any(word in event.value for word in forbidden)


# -------------------------------------------------------------------- the envelope ---


async def test_the_envelope_carries_every_field_of_schema_version_one(
    session: AsyncSession,
) -> None:
    """§23.2: `schema_version`, `event_id`, `event_type`, `occurred_at`, `data`."""
    occurred = datetime.now(UTC)

    event = await Outbox(session).record(EventType.USER_REGISTERED, occurred, {"user_id": "u-1"})

    assert event is not None
    assert event.payload == {
        "schema_version": SCHEMA_VERSION,
        "event_id": event.event_id,
        "event_type": "user.registered",
        "occurred_at": occurred.isoformat(),
        "data": {"user_id": "u-1"},
    }


async def test_the_envelope_is_json_serializable_as_stored(
    session: AsyncSession,
) -> None:
    """The sender signs raw bytes (§23.2). An envelope holding a `datetime` would be
    serialised by whatever the sender happens to use, so the instant is a string here
    and the stored payload is already exactly what goes on the wire."""
    event = await Outbox(session).record(
        EventType.ABUSE_FLAG_RAISED, datetime.now(UTC), {"signal": "captcha_failed"}
    )

    assert event is not None
    assert json.loads(json.dumps(event.payload)) == event.payload


async def test_the_schema_version_is_stored_rather_than_inferred(
    session: AsyncSession,
) -> None:
    """An event written under one contract version and delivered after a deploy that
    adopted the next must be delivered as what it was."""
    event = await Outbox(session).record(
        EventType.USER_REGISTERED, datetime.now(UTC), {"user_id": "u-1"}
    )

    assert event is not None
    assert event.payload["schema_version"] == 1


# -------------------------------------------------------------------- the event id ---


async def test_the_event_id_is_the_primary_key(session: AsyncSession) -> None:
    """§23.3: `event_id` is Track A's idempotency key and is reused verbatim on every
    retry. Making it the primary key means there is no second identifier a retry could
    key on by mistake."""
    event = await Outbox(session).record(
        EventType.USER_REGISTERED, datetime.now(UTC), {"user_id": "u-1"}
    )

    assert event is not None
    assert list(TABLE.primary_key.columns.keys()) == ["event_id"]
    assert event.payload["event_id"] == event.event_id


async def test_the_id_inside_the_envelope_matches_the_row(session: AsyncSession) -> None:
    """A payload whose `event_id` differed from the row's would make the retry that
    resends it look like a new event to Track A — which is exactly what defeats an
    idempotency key."""
    for _ in range(3):
        await Outbox(session).record(
            EventType.USER_REGISTERED, datetime.now(UTC), {"user_id": "u-1"}
        )

    rows = await _all(session)
    assert [row.event_id for row in rows] == [row.payload["event_id"] for row in rows]
    assert len({row.event_id for row in rows}) == 3


async def test_a_caller_may_supply_a_natural_idempotency_key(
    session: AsyncSession,
) -> None:
    """A periodic rollup keyed on its window is idempotent to *produce* as well as to
    deliver, which a minted UUID would not be."""
    event = await Outbox(session).record(
        EventType.USAGE_WINDOW_SUMMARY,
        datetime.now(UTC),
        {"window": "5h"},
        event_id="usage:u-1:2026-08-22T00",
    )

    assert event is not None
    assert event.event_id == "usage:u-1:2026-08-22T00"


async def test_a_supplied_id_that_is_already_recorded_is_a_no_op(database: Database) -> None:
    """Which is the point of supplying one: the second attempt records nothing and says so
    by returning `None`, rather than Track A receiving the same logical event twice.

    A no-op rather than a raised `IntegrityError` because the second attempt is a *retry*:
    the caller still has work to do in that transaction (the rollup has a stream to append
    and a notice to send), and an integrity error would poison all of it — under
    `worker.retrying` the job would then fail identically on every attempt until its
    retries ran out.
    """
    async with database.session() as first:
        assert (
            await Outbox(first).record(
                EventType.USAGE_WINDOW_SUMMARY, datetime.now(UTC), {}, event_id="fixed"
            )
            is not None
        )

    async with database.session() as second:
        assert (
            await Outbox(second).record(
                EventType.USAGE_WINDOW_SUMMARY, datetime.now(UTC), {}, event_id="fixed"
            )
            is None
        )

    async with database.session() as reader:
        assert len(await _all(reader)) == 1


# ------------------------------------------------------------- the resting state ---


async def test_a_new_event_rests_pending_and_due_immediately(
    session: AsyncSession,
) -> None:
    """The correct state for an outbox whose sender arrives in Phase 12: an event
    written before its sender is delivered once the sender exists, and an event not
    written is lost."""
    occurred = datetime.now(UTC)

    event = await Outbox(session).record(EventType.USER_REGISTERED, occurred, {})

    assert event is not None
    assert event.status == DeliveryStatus.PENDING.value
    assert event.attempts == 0
    assert event.last_error is None
    assert event.next_attempt_at == occurred


def test_the_delivery_states_are_the_three_the_contract_names() -> None:
    """§23.3. `failed` is terminal by contract: a `400` means retrying the same body
    fails identically, so the row is marked and alerted rather than retried forever."""
    assert {status.value for status in DeliveryStatus} == {"pending", "delivered", "failed"}


# ------------------------------------------- the transaction the event rides in ---


async def test_an_event_is_written_in_the_transaction_that_caused_it(
    database: Database,
) -> None:
    """§29.2's outbox test, and §23.3's load-bearing property.

    The event and its cause commit together, so an event cannot be lost between "the
    thing happened" and "we told Track A".
    """
    async with database.session() as session:
        await Outbox(session).record(EventType.USER_REGISTERED, datetime.now(UTC), {})

    async with database.session() as reader:
        assert len(await _all(reader)) == 1


async def test_an_event_does_not_survive_a_rolled_back_transaction(
    database: Database,
) -> None:
    """The other half, and the reason `Outbox` takes a session rather than a `Database`.

    A state change that rolled back must not leave Track A believing it happened —
    which is precisely what a fire-and-forget call inside a request handler would do.
    """
    with pytest.raises(RuntimeError):
        async with database.session() as session:
            await Outbox(session).record(EventType.USER_REGISTERED, datetime.now(UTC), {})
            raise RuntimeError("the state change failed after the event was recorded")

    async with database.session() as reader:
        assert await _all(reader) == []


async def test_the_row_is_visible_before_the_commit_within_its_own_transaction(
    session: AsyncSession,
) -> None:
    """`record` flushes, so a caller that needs the id — to log it, or to reference it
    from another row in the same transaction — has it without committing first."""
    event = await Outbox(session).record(EventType.USER_REGISTERED, datetime.now(UTC), {})

    assert event is not None
    found = await session.get(OutboundEvent, event.event_id)

    assert found is not None


async def test_next_attempt_at_is_indexed_for_the_sender(session: AsyncSession) -> None:
    """The Phase 12 sender's whole predicate, against a table that grows with every
    registration and every plan change."""
    indexed = {next(iter(index.columns)).name for index in TABLE.indexes}

    assert "next_attempt_at" in indexed


async def test_the_type_column_accepts_a_value_the_schema_does_not_enumerate(
    session: AsyncSession,
) -> None:
    """Text rather than a database enum, deliberately and unlike every other enumerated
    column in this schema: the vocabulary is Track A's, and a contract that gains a type
    must not require a migration on this side before a row can be written."""
    occurred = datetime.now(UTC) - timedelta(minutes=1)
    session.add(
        OutboundEvent(
            event_id="hand-written",
            event_type="something.track_a_added_later",
            occurred_at=occurred,
            payload={},
            status=DeliveryStatus.PENDING.value,
            next_attempt_at=occurred,
        )
    )

    await session.flush()

    assert (await session.get(OutboundEvent, "hand-written")) is not None


# ------------------------------------------- the recorded axis's bounds (§23.4, 0055) ---


async def _commit_deadline(database: Database) -> timedelta:
    """The deadline the database enforces, read from the trigger rather than copied here.

    A constant in this file would be a second statement of a number the migration owns, and
    the two could drift without any test noticing. The trigger carries its own argument.
    """
    async with database.session() as session:
        definition = (
            await session.execute(
                text(
                    "SELECT pg_get_triggerdef(oid) FROM pg_trigger "
                    "WHERE tgname = 'outbound_events_commit_deadline'"
                )
            )
        ).scalar_one()
    found = re.search(r"outbound_events_commit_deadline\(\s*'?(\d+)'?\s*\)", definition)
    assert found is not None, definition
    return timedelta(seconds=int(found.group(1)))


def _recorded(event_id: str, *, created_at: datetime) -> OutboundEvent:
    """A row with an explicit `created_at`, which is how a test forges an old insert."""
    occurred = datetime.now(UTC)
    return OutboundEvent(
        event_id=event_id,
        event_type=EventType.USER_REGISTERED.value,
        occurred_at=occurred,
        payload={},
        status=DeliveryStatus.PENDING.value,
        next_attempt_at=occurred,
        created_at=created_at,
    )


async def test_created_at_is_the_instant_of_the_insert_not_of_the_transaction(
    session: AsyncSession,
) -> None:
    """`now()` is the transaction's start; a writer that waits before it records its event
    would carry an instant from before its own insert, and a sweep already past that instant
    would never look again. `clock_timestamp()` is the insert's own."""
    began = (await session.execute(text("SELECT now()"))).scalar_one()
    await session.execute(text("SELECT pg_sleep(1)"))

    event = await Outbox(session).record(EventType.USER_REGISTERED, datetime.now(UTC), {})

    assert event is not None
    assert event.created_at - began >= timedelta(seconds=1)


async def test_the_schema_defaults_created_at_to_the_statement_clock(
    session: AsyncSession,
) -> None:
    """Asserted on the database, because Alembic does not compare server defaults and the
    migration-against-model check would pass whatever the default were."""
    default = (
        await session.execute(
            text(
                "SELECT column_default FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'outbound_events' "
                "AND column_name = 'created_at'"
            )
        )
    ).scalar_one()

    assert default == "clock_timestamp()"


async def test_a_row_cannot_commit_after_the_deadline_and_takes_its_transaction_with_it(
    database: Database,
) -> None:
    """The bound that makes "visible no later than `created_at` plus the deadline" true.

    The stale row is forged by writing its `created_at` in the past, which exercises the
    production trigger without waiting out the deadline. The refusal must fail the whole
    transaction: the event and the state change it announces fail together (§23.3), so a fresh
    row written beside it is gone too — a late event is never emitted without its cause or the
    other way round.
    """
    deadline = await _commit_deadline(database)
    now = datetime.now(UTC)

    with pytest.raises(DBAPIError, match="before its transaction committed"):
        async with database.session() as session:
            session.add(_recorded("stale", created_at=now - deadline - timedelta(seconds=60)))
            session.add(_recorded("fresh-beside-it", created_at=now))
            await session.flush()

    async with database.session() as session:
        assert await _all(session) == []


async def test_a_row_inside_the_deadline_commits(database: Database) -> None:
    """The guard refuses lateness, not age: a row inserted a minute inside the deadline is
    the slow-but-legitimate transaction the margin exists for."""
    deadline = await _commit_deadline(database)

    async with database.session() as session:
        session.add(
            _recorded(
                "slow-but-in-time",
                created_at=datetime.now(UTC) - deadline + timedelta(seconds=60),
            )
        )

    async with database.session() as session:
        assert [event.event_id for event in await _all(session)] == ["slow-but-in-time"]


async def test_a_retry_of_an_old_event_is_not_refused(database: Database) -> None:
    """A producer that re-records a natural-key event after the deadline — the retry of a
    rollup — inserts nothing (`ON CONFLICT DO NOTHING`), so the trigger has no row to refuse.
    Without that, the retry the outbox exists to make safe would fail its own job."""
    deadline = await _commit_deadline(database)
    async with database.session() as session:
        first = await Outbox(session).record(
            EventType.SYSTEM_HEALTH_SNAPSHOT, datetime.now(UTC), {}, event_id="health:window"
        )
    assert first is not None
    # An UPDATE, not an INSERT: it is how this test ages a row that was committed in time.
    async with database.session() as session:
        await session.execute(
            update(OutboundEvent)
            .where(OutboundEvent.event_id == "health:window")
            .values(created_at=datetime.now(UTC) - deadline - timedelta(hours=1))
        )

    async with database.session() as session:
        again = await Outbox(session).record(
            EventType.SYSTEM_HEALTH_SNAPSHOT, datetime.now(UTC), {}, event_id="health:window"
        )

    assert again is None
