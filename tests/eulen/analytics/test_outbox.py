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

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.events import outbox
from eulen.accounts.events.outbox import (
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


_BOUNDED_SETTINGS = ("statement_timeout", "idle_in_transaction_session_timeout")
"""The timeouts `Outbox.record` sets on every Postgres; `transaction_timeout` joins them on 17+."""


async def _server_major(session: AsyncSession) -> int:
    return int((await session.execute(text("SHOW server_version_num"))).scalar_one()) // 10_000


async def _settings_in_ms(session: AsyncSession, names: tuple[str, ...]) -> dict[str, int]:
    rows = await session.execute(
        text("SELECT name, setting FROM pg_settings WHERE name = ANY(:names)"),
        {"names": list(names)},
    )
    return {str(name): int(setting) for name, setting in rows.tuples()}


@pytest.fixture
def one_second_bound(monkeypatch: pytest.MonkeyPatch) -> timedelta:
    """The production bound, shortened so a test can outlast it without waiting five minutes."""
    bound = timedelta(seconds=1)
    monkeypatch.setattr(outbox, "RECORDING_TRANSACTION_BOUND", bound)
    return bound


async def _cause(session: AsyncSession) -> None:
    """A state change in the same transaction as its event, so a test can see both roll back."""
    occurred = datetime.now(UTC)
    session.add(
        OutboundEvent(
            event_id="the-state-change",
            event_type=EventType.USER_PLAN_CHANGED.value,
            occurred_at=occurred,
            payload={},
            status=DeliveryStatus.PENDING.value,
            next_attempt_at=occurred,
        )
    )
    await session.flush()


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


async def test_recording_bounds_its_own_transaction_and_no_other(database: Database) -> None:
    """The bound is Postgres's own timeouts, set `LOCAL`: in force for the transaction that
    recorded the event, and gone for the next one on the same connection, so nothing else the
    product runs is governed by it. `transaction_timeout` is the hard bound wherever the server
    has it — CI's Postgres does, so there this asserts all three."""
    expected = int(outbox.RECORDING_TRANSACTION_BOUND.total_seconds() * 1000)
    async with database.session() as session:
        names: tuple[str, ...] = _BOUNDED_SETTINGS
        if await _server_major(session) >= 17:
            names = (*names, "transaction_timeout")
        before = await _settings_in_ms(session, names)
        await Outbox(session).record(EventType.USER_REGISTERED, datetime.now(UTC), {})
        during = await _settings_in_ms(session, names)
        await session.commit()
        after = await _settings_in_ms(session, names)

    assert during == dict.fromkeys(names, expected)
    assert after == before


async def test_work_after_recording_past_the_bound_fails_with_its_cause(
    database: Database, one_second_bound: timedelta
) -> None:
    """The event and the state change it announces fail together (§23.3): a transaction that
    keeps the database busy past the bound after recording commits neither."""
    with pytest.raises(DBAPIError):
        async with database.session() as session:
            await _cause(session)
            await Outbox(session).record(EventType.USER_PLAN_CHANGED, datetime.now(UTC), {})
            await session.execute(text("SELECT pg_sleep(:seconds)"), {"seconds": 2})

    async with database.session() as session:
        assert await _all(session) == []


async def test_an_open_session_held_past_the_bound_fails_with_its_cause(
    database: Database, one_second_bound: timedelta
) -> None:
    """The outside call made with the session open — the stall a request handler can actually
    meet. Postgres ends the idle session, so the commit has nothing to commit on."""
    with pytest.raises(DBAPIError):
        async with database.session() as session:
            await _cause(session)
            await Outbox(session).record(EventType.USER_PLAN_CHANGED, datetime.now(UTC), {})
            await asyncio.sleep(2)

    async with database.session() as session:
        assert await _all(session) == []


async def test_short_statements_past_the_bound_fail_where_the_server_has_a_transaction_timeout(
    database: Database, one_second_bound: timedelta
) -> None:
    """The shape the statement and idle timeouts cannot see — each statement quick, none idle,
    the transaction long. `transaction_timeout` (Postgres 17+) is what bounds it."""
    async with database.session() as session:
        if await _server_major(session) < 17:
            pytest.skip("transaction_timeout exists from Postgres 17; CI's Postgres has it.")

    with pytest.raises(DBAPIError):
        async with database.session() as session:
            await _cause(session)
            await Outbox(session).record(EventType.USER_PLAN_CHANGED, datetime.now(UTC), {})
            for _ in range(15):
                await session.execute(text("SELECT pg_sleep(:seconds)"), {"seconds": 0.2})

    async with database.session() as session:
        assert await _all(session) == []


async def test_time_spent_before_recording_is_not_counted(
    database: Database, one_second_bound: timedelta
) -> None:
    """The bound starts where the row's instant does, so a transaction that waited before it
    recorded its event — the lock wait `clock_timestamp()` exists for — still commits."""
    async with database.session() as session:
        await _cause(session)
        await session.execute(text("SELECT pg_sleep(:seconds)"), {"seconds": 2})
        await Outbox(session).record(EventType.USER_PLAN_CHANGED, datetime.now(UTC), {})

    async with database.session() as session:
        assert len(await _all(session)) == 2
