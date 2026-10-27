"""The durable outbox for the Track A feed (§23.3, §32.63).

**Delivery is at-least-once with a durable outbox, never a fire-and-forget call inside a
request handler.** Two properties carry that, and both are easy to break by accident:

1. **`event_id` is globally unique and is reused verbatim on every retry.** It is Track
   A's idempotency key, and fabricating a new id for a logically identical event is
   precisely what defeats it. Here the id is the row's primary key, so a redelivery
   cannot invent one.
2. **The row is written in the same transaction as the state change that caused it.**
   `Outbox` therefore takes a caller-supplied `AsyncSession` rather than a `Database`,
   exactly as `DueWorkRepository` does and for the same reason: an event must not
   survive a transaction that rolled back, and a state change must not commit without
   the event that tells Track A about it.

**What is here, and what is not.** This phase *causes* two of §23.2's events —
`user.registered` when an account is created (§5.1), and `abuse.flag_raised` when a
free-tier abuse control fires (§6.1, §6.3) — so this phase writes them. Signing,
delivery, backoff and §23.4's reconciliation endpoint are Phase 12's, which is where the
plan's coverage map places §23. Splitting it this way is not a compromise: an event
written to a durable outbox before its sender exists is an event that will be delivered
once the sender does, whereas an event not written is one that is simply lost. Rows
accumulated as `pending` until Phase 12's drain shipped, which was the correct resting
state for an outbox with no drain yet; `jobs.deliver_outbound_events` is that drain.

**Revenue is deliberately absent from the vocabulary** (§23.2). Financial reporting is
Stripe's feed, received by Track A directly, and Eulen must never emit an event that
competes with Stripe as the source of truth for money.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Final

from sqlalchemy import Index, Integer, func, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from eulen.data.base import Base

logger = logging.getLogger(__name__)

SCHEMA_VERSION: Final = 1
"""The envelope version Track A publishes (§23.2).

Carried in the payload rather than inferred at send time: an outbox row written under
one contract version and delivered after a deploy that adopted the next must be
delivered as what it was, not as what the sender now speaks.
"""

RECORDING_TRANSACTION_BOUND: Final = timedelta(seconds=300)
"""How long a transaction may stay open after it starts recording an event (§23.4).

The recorded axis promises that a row is visible no later than its `created_at` plus this
bound, and Track A's one-hour re-read (`aimware.reporting.reconciliation._EULEN_WINDOW_OVERLAP`)
relies on that promise, so the bound must stay well below the re-read. Every writer records
its event in a transaction that commits within seconds.
"""

_TRANSACTION_TIMEOUT_SINCE: Final = (17,)
"""The first Postgres major version with `transaction_timeout`."""


class EventType(StrEnum):
    """The v1 event vocabulary Eulen emits (§23.2).

    The whole vocabulary is declared here, not just the two this phase raises, because
    it is Track A's published contract rather than a list this backend grows — Eulen
    implements the contract exactly as published and does not negotiate changes to it.
    """

    USER_REGISTERED = "user.registered"
    """A new account is created (§5.1, §23.2)."""

    USER_PLAN_CHANGED = "user.plan_changed"
    """A plan tier changes (§19). Raised in Phase 4."""

    USAGE_WINDOW_SUMMARY = "usage.window_summary"
    """Periodic rollup of the dual rolling windows (§18.1). Raised in Phase 12."""

    ABUSE_FLAG_RAISED = "abuse.flag_raised"
    """A free-tier abuse control fires (§6.1, §6.3)."""

    SYSTEM_HEALTH_SNAPSHOT = "system.health_snapshot"
    """Periodic platform health telemetry (§25.5). Raised in Phase 12."""

    INSTITUTION_LICENSE_ACTIVATED = "institution.license_activated"
    """An institutional license becomes active (§19.6). Raised in Phase 4."""


class DeliveryStatus(StrEnum):
    """§23.3's three delivery states.

    `failed` is terminal and means Track A answered `400` — a sender-side bug, where
    retrying the same body fails identically by contract, so the row is marked and
    alerted rather than retried forever.
    """

    PENDING = "pending"
    DELIVERED = "delivered"
    FAILED = "failed"


class OutboundEvent(Base):
    """One event owed to Track A.

    Not a user-scoped table in §4.2's sense: the subject of an event is inside its
    payload, and several event types (`system.health_snapshot`, and an
    `abuse.flag_raised` raised before any account exists) have no user at all. A
    nullable `user_id` column would claim a convention this table cannot honour, so
    there is none — the same reasoning `due_work.owner_user_id` records.
    """

    __tablename__ = "outbound_events"

    __table_args__ = (
        # §23.4's recorded axis filters, orders and pages on `(created_at, event_id)`, and
        # this composite is that read's access path (migration 0055). The occurred axis
        # deliberately carries no index of its own; see that migration's note.
        Index("ix_outbound_events_created_at_event_id", "created_at", "event_id"),
    )

    event_id: Mapped[str] = mapped_column(primary_key=True)
    """Track A's idempotency key, reused verbatim on every retry (§23.3).

    The primary key rather than a plain unique column, so there is no second identifier
    a retry could key on by mistake.
    """

    event_type: Mapped[str] = mapped_column(nullable=False)
    """One of `EventType`, stored as its wire value.

    Text rather than a database enum, deliberately and unlike every other enumerated
    column in this schema: the vocabulary is Track A's, not Eulen's, and a contract that
    gains a type must not require a migration on this side before a row can be written.
    """

    occurred_at: Mapped[datetime] = mapped_column(nullable=False)
    """When the state change happened — not when it was written, and not when it is
    sent. It is part of the signed envelope, so it must survive a retry unchanged."""

    created_at: Mapped[datetime] = mapped_column(
        server_default=func.clock_timestamp(),
        nullable=False,
    )
    """When the row was inserted — the recorded axis of §23.4's reconciliation read.

    **`clock_timestamp()`, unlike every other table's `now()`** (`Base.created_at`). `now()`
    is the instant the transaction began, so an event recorded after a lock wait or other work
    would carry an instant from before its own insert, and a sweep that had passed that instant
    would never look again. The transaction that writes the row is also bounded from just
    before this instant (`Outbox.record`, `RECORDING_TRANSACTION_BOUND`), which is what makes
    "visible no later than `created_at` plus the bound" true."""

    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    """The complete envelope: `schema_version`, `event_id`, `event_type`, `occurred_at`
    and `data`.

    Stored whole rather than assembled at send time. §23.2 signs the **raw body bytes**,
    and §23.4's reconciliation endpoint must return "exactly what was or should have
    been sent" — both are only true if the envelope is fixed when the event is created
    rather than rebuilt by whatever code happens to be deployed when it goes out.
    """

    status: Mapped[str] = mapped_column(
        nullable=False,
        server_default=text(f"'{DeliveryStatus.PENDING.value}'"),
    )
    """One of `DeliveryStatus`. Text for the same reason `event_type` is: this column is
    read by the Phase 12 sender, and a database enum would make its state machine a
    migration."""

    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"), nullable=False)
    """Delivery attempts made. Zero for a row the sender has not reached yet."""

    last_error: Mapped[str | None] = mapped_column(default=None)
    """The most recent delivery failure, so a stuck row says why (§24.3)."""

    next_attempt_at: Mapped[datetime] = mapped_column(index=True, nullable=False)
    """When the sender should next try this row.

    Indexed, because it is the sender's whole predicate against a table that grows with
    every registration and every plan change. Initialised to `occurred_at`, so a fresh
    event is due immediately and backoff is expressed by moving it forward.
    """


class Outbox:
    """Writes outbound events inside a caller-supplied transaction.

    Write-only by design at this phase. The read side — claiming due rows, signing,
    sending, recording the outcome — is the Phase 12 sender, and a half-built sender
    living here would be a second answer to "has this been delivered" that could
    disagree with the real one.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record(
        self,
        event_type: EventType,
        occurred_at: datetime,
        data: dict[str, Any],
        *,
        event_id: str | None = None,
    ) -> OutboundEvent | None:
        """Queue one event for Track A. Does not commit.

        `event_id` is minted here unless the caller supplies one. A caller supplies it
        only when the event has a natural idempotency key of its own — a periodic
        rollup keyed on its window, say — because that is what makes *producing* the
        event idempotent as well as delivering it. Everything else gets a UUID, which is
        globally unique and carries no meaning a future reader could come to depend on.

        **A supplied id that is already recorded is a no-op and returns `None`.** The
        insert is `ON CONFLICT DO NOTHING`, so re-producing an event whose natural key
        already exists — the retry of a rollup pass, say — leaves the existing row
        untouched instead of raising. Raising would be the wrong answer twice over: an
        `IntegrityError` poisons the caller's transaction, including the work it still
        has to do, and `worker.retrying` would fail the job the same way on every
        attempt until its retries were exhausted. `None` is what lets a caller that
        publishes a side effect alongside the event tell "this is new" from "this already
        happened"; callers that cannot act on the difference may ignore it.

        **The rest of the caller's transaction is bounded by `RECORDING_TRANSACTION_BOUND`**
        (§23.4), set as Postgres's own timeouts with `set_config(..., true)` — `SET LOCAL`, so
        they end with this transaction and govern no other. `transaction_timeout` (Postgres
        17+) is the hard bound, timed from here, which is before the insert stamps
        `created_at`. `statement_timeout` and `idle_in_transaction_session_timeout` hold on
        every version and stop the two stalls a recording transaction can actually hit, a lock
        wait and an outside call made with the session open; before 17 they are the whole
        bound, and a long run of short statements is not covered. A timeout fails the
        transaction, the state change with its event — `transaction_timeout` and the idle
        timeout by ending the session, so the caller sees a closed connection.
        """
        await self._bound_the_transaction()
        identifier = event_id if event_id is not None else str(uuid.uuid4())
        inserted = (
            await self._session.execute(
                pg_insert(OutboundEvent)
                .values(
                    event_id=identifier,
                    event_type=event_type.value,
                    occurred_at=occurred_at,
                    payload={
                        "schema_version": SCHEMA_VERSION,
                        "event_id": identifier,
                        "event_type": event_type.value,
                        # ISO-8601 rather than a `datetime`: the payload is JSON on the
                        # wire, and serialising it at send time would mean the bytes that
                        # get signed depend on the sender's serializer rather than on
                        # what was recorded here.
                        "occurred_at": occurred_at.isoformat(),
                        "data": data,
                    },
                    status=DeliveryStatus.PENDING.value,
                    next_attempt_at=occurred_at,
                )
                .on_conflict_do_nothing()
                .returning(OutboundEvent.event_id)
            )
        ).scalar_one_or_none()
        if inserted is None:
            logger.info(
                "Outbound event already recorded",
                extra={"event_id": identifier, "event_type": event_type.value},
            )
            return None
        event = await self._session.get_one(OutboundEvent, identifier)
        logger.info(
            "Outbound event recorded",
            extra={"event_id": identifier, "event_type": event_type.value},
        )
        return event

    async def _bound_the_transaction(self) -> None:
        """Set `RECORDING_TRANSACTION_BOUND` as this transaction's timeouts, in one round trip."""
        names = ["statement_timeout", "idle_in_transaction_session_timeout"]
        version = (await self._session.connection()).dialect.server_version_info or ()
        if version >= _TRANSACTION_TIMEOUT_SINCE:
            names.append("transaction_timeout")
        bound = f"{int(RECORDING_TRANSACTION_BOUND.total_seconds() * 1000)}ms"
        await self._session.execute(select(*(func.set_config(name, bound, True) for name in names)))
