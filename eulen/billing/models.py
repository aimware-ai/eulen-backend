"""`stripe_events` and `overage_purchases` (§4.2, §18.7, §19.2).

**The webhook discipline is a schema property before it is a code property** (§19.2).
`stripe_events.stripe_event_id` is the primary key, so "idempotent on the Stripe event
id" is enforced by the database rather than by a check somewhere in a worker — an
insert of a redelivered event fails on the constraint, and that failure *is* the
idempotency.

**Unknown event types are stored and acknowledged, never rejected** (§19.2). Refusing an
unrecognised type converts a delivery into an infinite retry, so `event_type` is plain
text with no enum and no validation: the vocabulary is Stripe's, it grows without asking
this backend, and a migration must never stand between Stripe and a `200`.

**The raw envelope is kept whole.** §19.2 requires the verified envelope persisted
synchronously — one indexed insert — before acknowledging, so what is stored is the
event exactly as Stripe sent it. A row holding a summary rather than the payload would
make the worker's failure unrecoverable: it could not reprocess what it never received.

**No amount appears in either table.** §19.2 makes Stripe the sole source of truth for
money and says Eulen's own tables record entitlement state, never a parallel revenue
figure. `overage_purchases` therefore records credits — granted, refunded, disputed — and
the Stripe identifiers that moved them, never what they sold for. "Why this many credits"
is answerable from those plus Stripe's own record of the payment, and answering it from a
column here would be keeping a second set of books.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import ForeignKeyConstraint, Index, Numeric, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from eulen.accounts.metering import CREDIT_PRECISION, CREDIT_SCALE
from eulen.data.base import Base, UserScopedMixin


class StripeEvent(Base):
    """§4.2's `stripe_events`: one raw verified envelope per delivery (§19.2).

    Not a user-scoped table. An event's subject is inside its payload, and several types
    — an invoice against an institution, an account-level notice — have no student at
    all. A nullable `user_id` column would claim a convention this table cannot honour,
    which is the same reasoning `outbound_events` and `due_work` each record.
    """

    __tablename__ = "stripe_events"
    __table_args__ = (
        # The worker claims unprocessed rows oldest-first, so the predicate it runs on
        # every poll gets an index rather than a sequential scan over every event the
        # account has ever received.
        Index("ix_stripe_events_processed_at_created_at", "processed_at", "created_at"),
    )

    stripe_event_id: Mapped[str] = mapped_column(primary_key=True)
    """Stripe's own event id, and the idempotency key (§19.2).

    The primary key rather than a plain unique column, so there is no second identifier
    a redelivery could key on by mistake — the same reasoning `outbound_events.event_id`
    records for the other direction.
    """

    event_type: Mapped[str] = mapped_column(nullable=False)
    """Stripe's `type`, verbatim. Text and unvalidated — see the module docstring."""

    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    """The verified envelope, whole.

    Stored as received so that reprocessing after a bug fix reprocesses what actually
    happened, rather than what a parser at the time understood of it.
    """

    processed_at: Mapped[datetime | None] = mapped_column(default=None)
    """When a worker finished acting on this event, or null while it is outstanding.

    Null is the queue. A row that is still null hours later is a visible failure rather
    than a lost plan change, which is the property that makes "persist, then 200, then
    dispatch" safer than dispatching first (§19.2).
    """

    attempts: Mapped[int] = mapped_column(server_default=text("0"), nullable=False)
    """Processing attempts made, so a poisoned event is distinguishable from a slow
    one."""

    last_error: Mapped[str | None] = mapped_column(default=None)
    """Why the most recent attempt failed, so a stuck row says why (§24.3)."""


class OveragePurchase(Base, UserScopedMixin):
    """§4.2's `overage_purchases`: one completed purchase of overage credits (§18.7).

    The immutable record of a grant. The *balance* it tops up lives in `accounts` with
    the metering tables, because §18.7 puts the overage ledger inside the enforcement
    check order — this table is the half that is about the purchase, and that one is the
    half that is about the spend.
    """

    __tablename__ = "overage_purchases"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_overage_purchases_user_id_users"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    stripe_checkout_session_id: Mapped[str] = mapped_column(unique=True, nullable=False)
    """The Checkout session that paid for this grant.

    Unique, and that uniqueness is what makes granting idempotent under Stripe's
    at-least-once delivery: a redelivered `checkout.session.completed` cannot credit a
    student twice, because the second insert cannot land.
    """

    stripe_payment_intent_id: Mapped[str | None] = mapped_column(unique=True, default=None)
    """The payment the session collected — what a refund or a dispute names (§18.7).

    A refund or a dispute arrives as an event about the charge, not about the session, and
    this is how it finds the credits it takes back. Null only on a grant made before
    clawback existed."""

    credits_granted: Mapped[Decimal] = mapped_column(
        Numeric(CREDIT_PRECISION, CREDIT_SCALE), nullable=False
    )
    """Credits added to the overage balance (§18.7).

    What Stripe settled after its fee, divided by the overage rate — the credit's fixed
    cost times the 1.4x markup (`OverageRate`). The buyer bears the processing fee, so a
    purchase is worth what reached Eulen; this column is the one durable record of what
    the student received.
    """

    credits_refunded: Mapped[Decimal] = mapped_column(
        Numeric(CREDIT_PRECISION, CREDIT_SCALE), server_default=text("0"), nullable=False
    )
    """Credits taken back for refunds of this payment so far, in proportion to the amount
    refunded. Cumulative, so a second partial refund takes back only its own share."""

    credits_disputed: Mapped[Decimal] = mapped_column(
        Numeric(CREDIT_PRECISION, CREDIT_SCALE), server_default=text("0"), nullable=False
    )
    """Credits held back while a dispute of this payment is open or was lost; returned to
    the balance, and to zero here, when the dispute closes in Eulen's favour."""

    granted_at: Mapped[datetime] = mapped_column(nullable=False)
    """When the purchase completed at Stripe — not when this row was written. Webhook
    delivery is at-least-once and can be delayed."""
