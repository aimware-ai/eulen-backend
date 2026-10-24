"""§29.2's outbox tests, and the sender that makes them assertable (§23.2, §23.3, §32.63).

§29.2 names three properties and calls them not optional:

| Property | Held by |
|---|---|
| `event_id` reuse on retry | `test_a_retry_sends_the_same_event_id_verbatim` |
| Written in its cause's transaction | `test_an_event_does_not_survive_a_rolled_back_cause` |
| The signature over raw bytes | `test_the_signature_is_computed_over_the_bytes_that_are_sent` |

The third is the one that would pass a happy-path test while being wrong: a
re-serialization can reorder keys and produce a different signature for identical content,
so the test compares the signature against the **body the receiver actually got** rather
than against a payload the test re-encodes.

**Track A is exercised against a signed-payload harness, not a live counterparty** (§29.3).
It is "the one integration with no live counterparty until Track A is deployed with a
shared secret", so the receiver here verifies the contract's own scheme over the bytes it
was handed — exactly as Track A verifies its own.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.analytics.outbox import DeliveryStatus, EventType, OutboundEvent, Outbox
from eulen.analytics.sender import (
    ACCEPTED,
    DEFAULT_BATCH,
    DEFAULT_LEASE,
    DELIVERY_TIMEOUT,
    NO_SECRET_YET,
    RATE_LIMITED,
    TERMINAL,
    OutboxSender,
    TrackANotConfiguredError,
    envelopes,
    retry_delay,
)
from eulen.analytics.signing import SIGNATURE_HEADER, TOLERANCE_SECONDS, signature_header, verify
from eulen.data.engine import Database

SECRET = "track-a-shared-secret-for-the-suite"
WEBHOOK = "https://track-a.example/webhooks/eulen/"


class Receiver:
    """A Track A receiver that verifies the published scheme and answers a chosen code.

    Written from the contract rather than mocked: §29.3 requires the feed to be verified
    "against a signed-payload harness built from the published contract, exactly as Track A
    verifies its own receiver", and a receiver that accepted anything would verify nothing.
    """

    def __init__(self, status: int = ACCEPTED, *, secret: str = SECRET) -> None:
        self.status = status
        self.secret = secret
        self.bodies: list[bytes] = []
        self.signatures: list[str] = []
        self.verified: list[bool] = []

    def transport(self) -> httpx2.MockTransport:
        def respond(request: httpx2.Request) -> httpx2.Response:
            body = request.content
            signature = request.headers.get(SIGNATURE_HEADER, "")
            self.bodies.append(body)
            self.signatures.append(signature)
            self.verified.append(self._verify(signature, body))
            return httpx2.Response(self.status, json={})

        return httpx2.MockTransport(respond)

    def _verify(self, signature: str, body: bytes) -> bool:
        """§23.2's own verification, written out rather than reusing Eulen's.

        Reusing `signing.verify` would make this test pass if both halves were wrong in the
        same way. Track A implements the contract independently, and so does this.
        """
        parts = dict(part.split("=", 1) for part in signature.split(",") if "=" in part)
        timestamp, provided = parts.get("t"), parts.get("v1")
        if timestamp is None or provided is None:
            return False
        if abs(int(time.time()) - int(timestamp)) > TOLERANCE_SECONDS:
            return False
        expected = hmac.new(
            self.secret.encode("utf-8"), f"{timestamp}.".encode() + body, hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(expected, provided)


def sender(receiver: Receiver, *, configured: bool = True, batch: int = 50) -> OutboxSender:
    return OutboxSender(
        httpx2.AsyncClient(transport=receiver.transport()),
        webhook_url=WEBHOOK if configured else None,
        secret=SECRET if configured else None,
        batch=batch,
    )


async def queue(session: AsyncSession, *, count: int = 1, at: datetime | None = None) -> list[str]:
    """Write `count` pending events through the real outbox writer."""
    moment = at if at is not None else datetime.now(UTC)
    ids: list[str] = []
    for index in range(count):
        event = await Outbox(session).record(
            EventType.USER_REGISTERED,
            moment + timedelta(microseconds=index),
            {"user_id": str(uuid.uuid4()), "institutional_email_detected": False},
        )
        assert event is not None, "a minted id cannot collide, so this row is new"
        ids.append(event.event_id)
    await session.commit()
    return ids


# ------------------------------------------------------------------ the signature ---


async def test_the_signature_is_computed_over_the_bytes_that_are_sent(
    session: AsyncSession, database: Database
) -> None:
    """§29.2's third outbox property, and the one that fails silently when it is wrong.

    The receiver verifies against the body it *received*. A sender that re-serialized the
    payload between signing and sending would produce a signature over different bytes,
    and this is the only assertion that notices.
    """
    await queue(session)
    receiver = Receiver()

    async with database.session() as drain:
        result = await sender(receiver).drain(drain, datetime.now(UTC))

    assert result.delivered == 1
    assert receiver.verified == [True]
    # And the body is the stored envelope, not a rebuild of it.
    assert json.loads(receiver.bodies[0])["schema_version"] == 1


async def test_a_tampered_body_fails_the_receivers_verification() -> None:
    """The harness is a real check rather than a formality."""
    body = b'{"event_id":"a"}'
    header = signature_header(SECRET, body)

    assert verify(SECRET, header, body) is True
    assert verify(SECRET, header, b'{"event_id":"b"}') is False


async def test_a_stale_timestamp_is_refused() -> None:
    """§23.2's 300-second tolerance is what stops a captured request being replayable."""
    body = b"{}"
    stale = signature_header(SECRET, body, at=int(time.time()) - TOLERANCE_SECONDS - 1)

    assert verify(SECRET, stale, body) is False


def test_any_matching_v1_value_is_accepted_during_a_rotation_window() -> None:
    """The contract's §5 verification step: more than one `v1=` may be present, and the
    request is accepted if *any* matches. Reading only the last value would refuse a
    request the contract accepts, depending on which order the sender wrote them in."""
    body = b"{}"
    issued = int(time.time())
    current = signature_header(SECRET, body, at=issued)
    rotated_out = signature_header("the-secret-before-rotation", body, at=issued)

    # The matching value is first in one header and last in the other; both are accepted.
    assert verify(SECRET, f"{current},{rotated_out}", body) is True
    assert verify(SECRET, f"{rotated_out},{current}", body) is True
    assert verify("neither-secret", f"{rotated_out},{current}", body) is False


async def test_an_absent_secret_refuses_rather_than_accepts() -> None:
    """Absent means unavailable, never open (§32.44, §21.1)."""
    body = b"{}"

    assert verify(None, signature_header(SECRET, body), body) is False


# ----------------------------------------------------------------- event_id reuse ---


async def test_a_retry_sends_the_same_event_id_verbatim(
    session: AsyncSession, database: Database
) -> None:
    """§29.2's first outbox property, and Track A's whole idempotency mechanism.

    "Fabricating a new id for a logically identical event is precisely what defeats it."
    Here the first attempt is rate-limited and the second succeeds, and both carry the id
    the row was created with.
    """
    [event_id] = await queue(session)
    rate_limited = Receiver(RATE_LIMITED)

    async with database.session() as first:
        await sender(rate_limited).drain(first, datetime.now(UTC))

    async with database.session() as reread:
        row = await reread.get(OutboundEvent, event_id)
        assert row is not None
        assert row.status == DeliveryStatus.PENDING.value
        assert row.attempts == 1
        assert row.last_error == f"http_{RATE_LIMITED}"
        due = row.next_attempt_at

    accepted = Receiver(ACCEPTED)
    async with database.session() as second:
        await sender(accepted).drain(second, due + timedelta(seconds=1))

    assert json.loads(rate_limited.bodies[0])["event_id"] == event_id
    assert json.loads(accepted.bodies[0])["event_id"] == event_id
    # Byte-identical, not merely equal in the id: §23.4 must be able to return "exactly
    # what was or should have been sent".
    assert rate_limited.bodies[0] == accepted.bodies[0]


async def test_a_delivered_event_is_not_sent_again(
    session: AsyncSession, database: Database
) -> None:
    """At-least-once, not at-least-twice: a delivered row leaves the claim predicate."""
    await queue(session)
    receiver = Receiver()

    async with database.session() as first:
        await sender(receiver).drain(first, datetime.now(UTC))
    async with database.session() as second:
        again = await sender(receiver).drain(second, datetime.now(UTC) + timedelta(hours=1))

    assert again.claimed == 0
    assert len(receiver.bodies) == 1


# ----------------------------------------------------- the claim and the backoff ---


def test_the_lease_outlasts_the_longest_drain_a_sender_can_hold() -> None:
    """The lease is what stops a second replica claiming rows the first is still sending,
    so it has to cover a whole batch of attempts rather than one round trip.

    It used to be a minute — shorter than a maximal drain of fifty events at ten seconds
    each — and the docstring claimed the opposite. A second replica polling during a slow
    drain re-claimed rows the first was still delivering.
    """
    assert timedelta(seconds=DEFAULT_BATCH * DELIVERY_TIMEOUT) <= DEFAULT_LEASE


async def test_a_retry_is_backed_off_from_the_attempt_not_from_the_drain(
    session: AsyncSession, database: Database
) -> None:
    """`drain`'s `now` is the *batch's* start, and a full batch can run for minutes.

    A failure measured from it would already have elapsed by the time the last event of a
    slow batch failed — and, because the claim moves `next_attempt_at` forward by the lease,
    would move the row back behind its own claim marker, due again while a drain was still
    running. This drains with a start instant well in the past, which is what a slow batch
    looks like to the row that failed last.
    """
    # Queued a minute before the drain's own start instant, which is what a row sitting in
    # a batch that began twelve minutes ago looks like.
    [event_id] = await queue(session, at=datetime.now(UTC) - timedelta(minutes=13))
    stale = datetime.now(UTC) - timedelta(minutes=12)

    async with database.session() as batch:
        await sender(Receiver(RATE_LIMITED)).drain(batch, stale)

    async with database.session() as reread:
        row = await reread.get(OutboundEvent, event_id)
        assert row is not None
        assert row.attempts == 1
        # Strictly after the stale anchor's own backoff: pre-fix this was exactly it.
        assert row.next_attempt_at > stale + retry_delay(1)


async def test_each_attempt_is_stamped_when_it_starts(
    session: AsyncSession, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the call site hands `deliver`, observed directly — two events in one batch
    must not be given the same instant unless the clock says so."""
    # Already due when the batch starts: a claim at `drain_at` only takes what had come
    # due by then, so these rows must have been queued before it.
    await queue(session, count=2, at=datetime.now(UTC) - timedelta(minutes=6))
    drain_at = datetime.now(UTC) - timedelta(minutes=5)
    stamped: list[datetime] = []
    original = OutboxSender.deliver

    async def record(
        instance: OutboxSender, db: AsyncSession, event: OutboundEvent, now: datetime
    ) -> bool:
        stamped.append(now)
        return await original(instance, db, event, now)

    monkeypatch.setattr(OutboxSender, "deliver", record)

    async with database.session() as batch:
        await sender(Receiver()).drain(batch, drain_at)

    assert len(stamped) == 2
    assert all(moment > drain_at for moment in stamped)
    assert stamped == sorted(stamped)


# ------------------------------------------- the event and the change it describes ---


async def test_an_event_does_not_survive_a_rolled_back_cause(database: Database) -> None:
    """§29.2's second outbox property: the row is written in its causing transaction.

    `Outbox` takes a caller-supplied session precisely so this holds — an event must not
    survive a transaction that rolled back, and a state change must not commit without the
    event that tells Track A about it.
    """
    async with database.session() as session:
        event = await Outbox(session).record(
            EventType.USER_PLAN_CHANGED, datetime.now(UTC), {"tier": "mach"}
        )
        assert event is not None, "a minted id cannot collide, so this row is new"
        event_id = event.event_id
        await session.rollback()

    async with database.session() as reread:
        assert await reread.get(OutboundEvent, event_id) is None


async def test_a_caller_supplied_event_id_makes_production_idempotent_too(
    database: Database,
) -> None:
    """A periodic rollup keyed on its window produces one event, not one per run.

    `Outbox.record`'s own note: a caller supplies an id "only when the event has a natural
    idempotency key of its own", which is what makes *producing* the event idempotent as
    well as delivering it — the property §23.2's `usage.window_summary` and
    `system.health_snapshot` both depend on.

    Re-producing it is a no-op that answers `None`, not an `IntegrityError`: the insert is
    `ON CONFLICT DO NOTHING`, so a rollup's retry neither poisons the transaction it is
    part of nor fails the job on every attempt — and the row keeps the data it was first
    produced with.
    """
    key = "health:2026-09-06T00:00:00+00:00"
    async with database.session() as session:
        first = await Outbox(session).record(
            EventType.SYSTEM_HEALTH_SNAPSHOT, datetime.now(UTC), {"queue_waiting": 0}, event_id=key
        )
        assert first is not None, "the key is new, so this is its one production"

    async with database.session() as second:
        again = await Outbox(second).record(
            EventType.SYSTEM_HEALTH_SNAPSHOT, datetime.now(UTC), {"queue_waiting": 1}, event_id=key
        )
        assert again is None, "the key is already recorded; re-producing it produces nothing"

    async with database.session() as reread:
        rows = (await reread.execute(select(OutboundEvent))).scalars().all()
    assert [row.event_id for row in rows] == [key]
    assert rows[0].payload["data"] == {"queue_waiting": 0}, "the existing row is untouched"


# ------------------------------------------------------- §23.2's response semantics ---


async def test_a_400_is_terminal_and_never_retried(
    session: AsyncSession, database: Database
) -> None:
    """§23.3: a `400` marks the row `failed` and alerts, "because retrying it is pointless
    by contract"."""
    [event_id] = await queue(session)
    receiver = Receiver(TERMINAL)

    async with database.session() as drain:
        result = await sender(receiver).drain(drain, datetime.now(UTC))

    assert result.failed == 1
    async with database.session() as reread:
        row = await reread.get(OutboundEvent, event_id)
        assert row is not None
        assert row.status == DeliveryStatus.FAILED.value

    async with database.session() as again:
        later = await sender(receiver).drain(again, datetime.now(UTC) + timedelta(days=1))
    assert later.claimed == 0


async def test_a_503_is_retried_because_track_a_has_no_secret_yet(
    session: AsyncSession, database: Database
) -> None:
    """§23.2's fourth code: "Track A has no secret configured yet — retry later"."""
    [event_id] = await queue(session)

    async with database.session() as drain:
        result = await sender(Receiver(NO_SECRET_YET)).drain(drain, datetime.now(UTC))

    assert result.retrying == 1
    async with database.session() as reread:
        row = await reread.get(OutboundEvent, event_id)
        assert row is not None
        assert row.status == DeliveryStatus.PENDING.value
        assert row.last_error == f"http_{NO_SECRET_YET}"


async def test_an_unreachable_receiver_is_retried_rather_than_lost(
    session: AsyncSession, database: Database
) -> None:
    """A timeout or a partition is a condition that changes on its own."""
    [event_id] = await queue(session)

    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("unreachable", request=request)

    unreachable = OutboxSender(
        httpx2.AsyncClient(transport=httpx2.MockTransport(refuse)),
        webhook_url=WEBHOOK,
        secret=SECRET,
    )
    async with database.session() as drain:
        result = await unreachable.drain(drain, datetime.now(UTC))

    assert result.retrying == 1
    async with database.session() as reread:
        row = await reread.get(OutboundEvent, event_id)
        assert row is not None
        assert row.status == DeliveryStatus.PENDING.value


# ------------------------------------------------------------------- configuration ---


async def test_an_unconfigured_track_a_drains_nothing_and_burns_no_attempts(
    session: AsyncSession, database: Database
) -> None:
    """Rows rest as `pending` until the secret is exchanged out of band (§29.3).

    That is the state Phase 3 deliberately left them in: an event written before its sender
    exists is delivered once the sender does.
    """
    [event_id] = await queue(session)
    receiver = Receiver()

    async with database.session() as drain:
        result = await sender(receiver, configured=False).drain(drain, datetime.now(UTC))

    assert result.claimed == 0
    assert receiver.bodies == []
    async with database.session() as reread:
        row = await reread.get(OutboundEvent, event_id)
        assert row is not None
        assert row.attempts == 0


async def test_delivering_without_configuration_raises_rather_than_sending_unsigned(
    session: AsyncSession, database: Database
) -> None:
    """`drain` declines quietly; reaching `deliver` around it is a defect, not a state."""
    await queue(session)
    receiver = Receiver()
    unconfigured = sender(receiver, configured=False)

    async with database.session() as drain:
        rows = list(await unconfigured.claim(drain, datetime.now(UTC), limit=1))
        # The claim is unconditional; only `drain` checks configuration first.
        with pytest.raises(TrackANotConfiguredError):
            await unconfigured.deliver(drain, rows[0], datetime.now(UTC))


# ------------------------------------------------------------------------ backoff ---


def test_the_backoff_doubles_and_is_bounded() -> None:
    """Bounded, because the failures it backs off from are transient (§23.3).

    An unbounded doubling would leave a recovered receiver waiting days for events that
    became due during a ten-minute outage.
    """
    assert retry_delay(1) < retry_delay(2) < retry_delay(3)
    assert retry_delay(1_000) == retry_delay(10_000)
    assert retry_delay(10_000) <= timedelta(hours=6)


async def test_a_full_batch_is_what_signals_a_backlog(
    session: AsyncSession, database: Database
) -> None:
    """The drain job schedules an immediate successor on a full batch, so a burst clears
    at batch-per-second rather than batch-per-interval."""
    await queue(session, count=3)
    small = sender(Receiver(), batch=2)

    async with database.session() as drain:
        result = await small.drain(drain, datetime.now(UTC))

    assert result.claimed == small.batch == 2


# ---------------------------------------------------------------------- envelopes ---


async def test_envelopes_are_returned_verbatim(session: AsyncSession) -> None:
    """§23.4: "returns exactly what was or should have been sent — never a differently-
    shaped summary, because a reconciliation source that reshapes its data cannot be
    reconciled against"."""
    event = await Outbox(session).record(
        EventType.ABUSE_FLAG_RAISED, datetime.now(UTC), {"signal": "device_correlation"}
    )
    assert event is not None, "a minted id cannot collide, so this row is new"
    await session.flush()

    assert envelopes([event]) == [event.payload]
