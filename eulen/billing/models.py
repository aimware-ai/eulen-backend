"""`stripe_events`, `overage_purchases`, and §19.6's personal-card fallback (§4.2, §18.7,
§19.2, §32.101).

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

**The fallback's two tables keep the same line** (§32.101). `seat_fallback_consents` holds
the one figure a consent is *about* — the monthly price the student read and agreed to —
because a charge at any other price is one they never agreed to, and that comparison has to
be made against what they saw, not against what Stripe says today. It is a term of consent,
not revenue. `seat_fallback_charges` records only identifiers and outcomes: what was charged
is Stripe's to say.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import ForeignKeyConstraint, Index, Numeric, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from eulen.accounts.metering import CREDIT_PRECISION, CREDIT_SCALE
from eulen.accounts.models import Language
from eulen.accounts.subscriptions import Tier
from eulen.data.base import Base, UserScopedMixin, native_enum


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
    """The verified envelope, whole; for an erased account, without the person
    (`accounts.payment_events`).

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
    one.

    **Diagnostic only, and that is a decision.** It counts failures on both paths — the
    worker's own retries and the sweeper's recoveries — so it is the number a support
    conversation quotes. Nothing branches on it: an attempt budget applied to the fast path
    would be spent within minutes on a transient outage, which is precisely how an event
    used to stop being retried while the outage was still going on (`recovery_attempts`).
    """

    recovery_attempts: Mapped[int] = mapped_column(server_default=text("0"), nullable=False)
    """Sweeper-driven recovery attempts made. This, not `attempts`, bounds the retries.

    Separate from `attempts` because the two answer different questions. `attempts` is how
    hard this event has been tried; this is how many *durable* retries have been spent, each
    spaced by its own backoff, so the budget is measured in hours rather than in the second.
    """

    next_attempt_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the sweeper may try this event again, or null when nothing has failed yet.

    Null means due, so a fresh event — and an event whose worker failed before any recovery
    was attempted — is collected by the very next sweep rather than after a delay it did not
    earn.
    """

    exhausted_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the recovery budget ran out, or null while this event is still being retried.

    **Exhaustion is a state, not a deletion.** The row and its payload stay, so an operator
    can reprocess it after fixing the cause, and the alert that set this says which event it
    was. A row that simply stopped being selected would be indistinguishable from one that
    was never retried.
    """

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


class SeatFallbackConsent(Base, UserScopedMixin):
    """`seat_fallback_consents`: a student's agreement that their own card carries their plan
    on when their seat ends unrenewed (§19.6, §32.101).

    **Explicit, never inferred** (founder, 2026-10-22). A card on file is not consent: the
    student switches the fallback on, having read the wording `wording_version` names in
    `language`, at the price `amount_minor` states. Without a live row nothing is ever
    charged, and the seat takes §19.5's pause.

    **Withdrawn, never deleted.** Switching it off stamps `withdrawn_at`; agreeing again — or
    to a new price — is a new row. The table is therefore the history of what the student
    agreed to and when, which is what a disputed charge is answered from. At most one row per
    account is live, by the partial unique index.
    """

    __tablename__ = "seat_fallback_consents"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_seat_fallback_consents_user_id_users"
        ),
        Index(
            "uq_seat_fallback_consents_user_id_live",
            "user_id",
            unique=True,
            postgresql_where=text("withdrawn_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    wording_version: Mapped[str] = mapped_column(nullable=False)
    """Which authored wording the student agreed to (`accounts.copy.SEAT_FALLBACK_CONSENT`).
    A changed wording is a new version, and the old text stays in the code it was read from."""

    language: Mapped[Language] = mapped_column(
        native_enum(Language, "user_language"), nullable=False
    )
    """The language that wording was shown in — the account's own at the time (§22.1)."""

    tier: Mapped[Tier] = mapped_column(native_enum(Tier, "subscription_tier"), nullable=False)
    """The tier whose monthly price the wording named: the seat's, when consent was given."""

    amount_minor: Mapped[int] = mapped_column(nullable=False)
    """The monthly price the wording stated, in the currency's minor units. The fallback
    charges only while Stripe's price for `tier` still equals it (§32.101)."""

    currency: Mapped[str] = mapped_column(nullable=False)
    """The ISO currency of `amount_minor`, lower case, as Stripe reports it."""

    given_at: Mapped[datetime] = mapped_column(nullable=False)

    withdrawn_at: Mapped[datetime | None] = mapped_column(default=None)


class SeatFallbackState(StrEnum):
    """Where one off-session fallback charge stands (§32.101)."""

    PENDING = "pending"
    """Recorded before Stripe is asked, and not yet answered — a crash, an outage, or a lost
    response. Retried until `seats.RETRY_WINDOW` after the seat's own end (`paid_through`),
    under the row's idempotency key; a key Stripe has answered with its own error is retired
    only after Stripe has been searched for the subscription that attempt might have made
    (`key_generation`)."""

    CHARGED = "charged"
    """Stripe created the monthly subscription and its first invoice was paid."""

    REFUSED = "refused"
    """The card was declined, the bank asked for authentication the student was not there to
    give, or Stripe refused the request. The seat paused at once (founder, 2026-10-22)."""

    ABANDONED = "abandoned"
    """The retry window closed before Stripe gave an answer — whether it was unreachable for
    all of it, or the sweep first reached the seat after the window had passed — and the seat
    paused. A subscription Stripe nevertheless created arrives by webhook and is adopted
    (`billing.service`), so it can never bill a student the record says was not charged."""


class SeatFallbackCharge(Base):
    """`seat_fallback_charges`: one attempt to carry a seat's holder on their own card, per
    seat per term (§19.6, §32.101).

    **Written before Stripe is called, and committed.** An off-session charge is the one
    money movement this backend starts on its own initiative, so the intent is durable first
    and the call second: a process that dies in between leaves a `pending` row whose
    idempotency key the next sweep reuses, and Stripe answers that retry with the first
    attempt's result rather than charging again.

    **One per seat per term**, by the unique constraint: a seat that ends twice — renewed in
    between — is two terms and two rows; the same term can never be charged twice.

    Not user-scoped: the seat names who holds it, and the student's own view of what
    happened is their plan's snapshot row (`SEAT_FALLBACK` or `SEAT_LAPSED`).
    """

    __tablename__ = "seat_fallback_charges"
    __table_args__ = (
        ForeignKeyConstraint(
            ["seat_id"],
            ["institution_seats.id"],
            name="fk_seat_fallback_charges_seat_id_institution_seats",
        ),
        UniqueConstraint("seat_id", "paid_through"),
        # The sweep's read of the charges that may have become redundant — charged, by age.
        Index("ix_seat_fallback_charges_state_started_at", "state", "started_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    seat_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    paid_through: Mapped[datetime] = mapped_column(nullable=False)
    """The seat term this charge carries on from: the `paid_through` that had passed."""

    state: Mapped[SeatFallbackState] = mapped_column(
        native_enum(SeatFallbackState, "seat_fallback_state"), nullable=False
    )

    idempotency_key: Mapped[str] = mapped_column(unique=True, nullable=False)
    """The key every attempt at this charge is sent under, so Stripe dedupes the retries
    (§26.3) — suffixed with `key_generation` once that is above zero."""

    key_generation: Mapped[int] = mapped_column(server_default=text("0"), nullable=False)
    """How many times the key has been retired because Stripe answered it with an error of
    its own (a 5xx, or a key it would not accept again).

    **Why a key is ever retired.** Stripe saves the first result for a key, a 500 included, and
    returns it to every retry — so after a 500 the same key can never succeed, and the student
    would sit unpaid-for until the window closed and then pause despite consenting. A connection
    that never reached Stripe, or a rate limit, saves nothing, and keeps the key. Before an
    attempt under a retired key's successor, Stripe is searched for a subscription naming this
    row (`StripeGateway.find_fallback_subscription`), so a 500 that hid a success can never be
    charged twice."""

    price_id: Mapped[str] = mapped_column(nullable=False)
    """The monthly price the subscription was asked for — the consented tier's."""

    stripe_subscription_id: Mapped[str | None] = mapped_column(unique=True, default=None)
    """The subscription Stripe created, once it has; what a late renewal ends at its period
    end, and how a webhook for it finds this row."""

    failure: Mapped[str | None] = mapped_column(default=None)
    """Why an attempt failed — Stripe's error class and code, never its message, which can
    carry card details a log should not."""

    started_at: Mapped[datetime] = mapped_column(nullable=False)

    settled_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the row left `pending`."""

    cancel_requested_at: Mapped[datetime | None] = mapped_column(default=None)
    """When Stripe was told to end this subscription at its period end because it had become
    redundant — the seat was renewed past it, the student is covered by another plan or seat,
    or they withdrew their consent (founder, 2026-10-22: stop charges, never refund)."""


class PlanRenewalStop(Base, UserScopedMixin):
    """`plan_renewal_stops`: staff asked Stripe to stop a card plan renewing, and Stripe
    answered (§19.7).

    Only added to: one row per request Stripe answered — that the plan will end with its
    period, or that it had already ended — and never one it refused or did not answer.
    It records who asked and why. Whether the plan is set to end is Stripe's to say, and
    `subscriptions.ends_at_period_end` is written from Stripe's own event, never from this row.
    In the account's export, and erased with it.
    """

    __tablename__ = "plan_renewal_stops"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_plan_renewal_stops_user_id_users"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    stripe_subscription_id: Mapped[str] = mapped_column(nullable=False)
    """The subscription that was set to end at its period end."""

    stopped_by: Mapped[str] = mapped_column(Text(), nullable=False)
    """The staff member who asked, as the signed request named them."""

    reason: Mapped[str] = mapped_column(Text(), nullable=False)
    """Why, in their words."""
