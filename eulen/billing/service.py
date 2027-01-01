"""Turning verified payment events into entitlement state, and granting overage (§18.7,
§19.2, §19.5, §19.6).

**The processor decides, this module records.** Nothing here changes a plan on its own
initiative: every transition below is caused by an event the processor sent, which is what
keeps it the single source of truth rather than one of two sources that can
disagree (§19.2).

**Written in Stripe's vocabulary, whichever processor is in use** (`billing.gateway`). The
event types, the object shapes and the statuses below are Stripe's, because that is the shape
every stored event has; Dodo Payments' events are stated in it before they are stored
(`billing.dodo_events`), so the rules here are the only ones that move a plan. Where this
module says "Stripe", read the processor in use.

**Unknown event types are acknowledged and ignored** (§19.2). `apply` returns without
error for anything it does not recognise, and the row is marked processed. Refusing an
unrecognised type converts a delivery into an infinite retry; recognising it later is a
deploy, not a migration, because the raw envelope was kept.

**Every handler is idempotent**, because at-least-once delivery is assumed (§19.2,
§24.3). Plan transitions are idempotent on the resulting `(tier, status)` pair, and an
overage grant is idempotent on the Checkout session id — enforced by a unique constraint
rather than by a check, so a race between two deliveries loses one insert instead of
crediting a student twice.

**The overage grant introduces no number of its own** (§18.7). Credits are what Stripe
settled after its processing fee, divided by the overage rate — the credit's fixed cost
(`eulen.accounts.pricing.units.CREDIT_USD`) times `overage_price_multiplier`. The pack size is
therefore whatever price exists in Stripe, and changing it is a Stripe dashboard edit rather
than a deploy. Nothing in this backend holds a "credits per pack" constant that could drift
out of agreement with what a student paid.

**The buyer bears what their purchase costs to collect and to reverse** (founder,
2026-09-27). The grant is net of Stripe's fee. A refund takes back the refunded share of
the credits; a dispute holds back the disputed share until it closes — returned if Eulen
wins, kept if it loses, and a lost dispute ends the account's ability to buy overage. Credits
already spent leave the balance negative, which admits nothing until a purchase repays it.

**Every move is recorded as a movement and landed after this transaction commits**
(`eulen.accounts.movements`). The live balance is in Redis and the Postgres row is its
mirror (§4.4), so the intent commits with the write that authorises it — the purchase row,
the refund's counter — and only then is the balance touched. That is what makes a
redelivered event, a concurrent handler and a process killed mid-apply all land the same
effect exactly once; applying the move inside this transaction was how a rolled-back
refund could leave its clawback live with its guard gone.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any, Final

from sqlalchemy import BigInteger, cast, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.buckets import ensure_overage
from eulen.accounts.institutions import (
    Institution,
    InstitutionEventKind,
    cover,
    covered_otherwise,
    held_seat,
    institution_for_customer,
    record_signal,
)
from eulen.accounts.ledger import lock_account
from eulen.accounts.metering import CREDIT_SCALE, BalanceMovement
from eulen.accounts.movements import Movements
from eulen.accounts.subscriptions import (
    PAYING_STATUSES,
    BillingInterval,
    Identity,
    Subscription,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    pause,
    record_identity,
    record_pending,
    resolve,
    transition,
)
from eulen.billing.gateway import PaymentGateway
from eulen.billing.models import (
    OveragePurchase,
    SeatFallbackCharge,
    SeatFallbackState,
    StripeEvent,
)
from eulen.data.locks import lock_content_address

logger = logging.getLogger(__name__)

CHECKOUT_COMPLETED: Final = "checkout.session.completed"
SUBSCRIPTION_CREATED: Final = "customer.subscription.created"
SUBSCRIPTION_UPDATED: Final = "customer.subscription.updated"
SUBSCRIPTION_DELETED: Final = "customer.subscription.deleted"
INVOICE_PAID: Final = "invoice.paid"
INVOICE_PAYMENT_FAILED: Final = "invoice.payment_failed"
ASYNC_PAYMENT_SUCCEEDED: Final = "checkout.session.async_payment_succeeded"
CHARGE_REFUNDED: Final = "charge.refunded"
DISPUTE_CREATED: Final = "charge.dispute.created"
DISPUTE_CLOSED: Final = "charge.dispute.closed"

DISPUTE_RETURNED: Final[frozenset[str]] = frozenset({"won", "warning_closed"})
"""A closed dispute's statuses under which the money stayed with Eulen: won, or an inquiry
that closed without becoming a chargeback. The disputed credits are returned."""

DISPUTE_LOST: Final = "lost"

ABOUT_A_SUBSCRIPTION: Final = (SUBSCRIPTION_UPDATED, SUBSCRIPTION_DELETED)
ABOUT_A_PAYMENT: Final = (CHARGE_REFUNDED, DISPUTE_CREATED, DISPUTE_CLOSED)
"""What can be processed before its subscription, or its purchase, is on file
(`EventProcessor._apply_again`)."""

CLOCK_MARGIN: Final = timedelta(hours=1)
"""How far Stripe's clock and a worker's may disagree when the events processed since an
instant of Stripe's are looked for (`EventProcessor._apply_again`)."""

HANDLED_EVENT_TYPES: Final[frozenset[str]] = frozenset(
    {
        CHECKOUT_COMPLETED,
        ASYNC_PAYMENT_SUCCEEDED,
        CHARGE_REFUNDED,
        DISPUTE_CREATED,
        DISPUTE_CLOSED,
        SUBSCRIPTION_CREATED,
        SUBSCRIPTION_UPDATED,
        SUBSCRIPTION_DELETED,
        INVOICE_PAID,
        INVOICE_PAYMENT_FAILED,
    }
)
"""The Stripe events this backend acts on.

Everything else is stored and acknowledged (§19.2). The set is small on purpose: each
entry is a way entitlement state can change, and a handler that exists for an event
nobody has reasoned about is a way it can change by accident.
"""

METADATA_USER_ID: Final = "eulen_user_id"
METADATA_PURPOSE: Final = "eulen_purpose"
METADATA_TIER: Final = "eulen_tier"
METADATA_INTERVAL: Final = "eulen_interval"
"""Metadata Eulen writes onto a Checkout session, and what its webhooks read back.

Prefixed, because Stripe metadata is a shared namespace a human may also edit from the
dashboard, and an unprefixed `tier` is a key someone will eventually set by hand meaning
something else.

`eulen_user_id` and `eulen_purpose` are read back by the handlers here — the first to
attribute an event to an account, the second to tell an overage purchase from a plan. The
tier and interval are written for the record rather than for this backend: Stripe copies a
session's metadata onto the subscription and its invoices, so the dashboard and a support
conversation can see what was bought. The plan itself is resolved from the **price id**
(`_plan_from_subscription`), never from these keys — a key a human can edit is not an
authority on what a student is entitled to.
"""

PURPOSE_SUBSCRIPTION: Final = "subscription"
PURPOSE_OVERAGE: Final = "overage"
PURPOSE_SEAT_FALLBACK: Final = "seat_fallback"
"""§19.6's personal-card fallback (§32.101): on the setup session that saves the card, and
on the subscription the fallback starts when the seat ends."""

METADATA_SEAT_FALLBACK: Final = "eulen_seat_fallback"
"""The `seat_fallback_charges` row a fallback subscription was created for, so its webhook
settles that row even where the sweep that started it never heard back."""

INVOICE_PREFIX: Final = "in_"

_STRIPE_STATUS: Final[dict[str, SubscriptionStatus]] = {
    "active": SubscriptionStatus.ACTIVE,
    "trialing": SubscriptionStatus.ACTIVE,
    "past_due": SubscriptionStatus.PAST_DUE,
    "incomplete": SubscriptionStatus.PAUSED,
    "incomplete_expired": SubscriptionStatus.PAUSED,
    "unpaid": SubscriptionStatus.PAUSED,
    "canceled": SubscriptionStatus.PAUSED,
    "paused": SubscriptionStatus.PAUSED,
}
"""Stripe's subscription statuses, mapped onto §4.2's four.

Two mappings carry decisions rather than translations:

**`trialing` is active.** A student in a trial has the entitlements they were promised.

**`past_due` stays `past_due` and is *not* paused.** Stripe reports `past_due` while it
is still retrying a card, which is a payment in progress rather than one that failed —
`entitlements.py` keeps such an account fully entitled, because cutting a student off
mid-essay for their bank's timing is a punishment for something they did not do.
Everything terminal — `unpaid`, `canceled`, `incomplete_expired` — lands on `paused`,
which is §19.5's graceful pause and where a genuinely failed payment belongs.
"""

_CREDIT_QUANTUM: Final = Decimal(1).scaleb(-CREDIT_SCALE)


class ChargeNotSettledError(RuntimeError):
    """A paid overage purchase whose settlement Stripe cannot report yet.

    Raised so the event is retried (`billing.jobs`): the grant is net of Stripe's fee, and
    the fee is known only once the charge has settled. Never granted at a guessed fee.
    """


class UnpriceableOverageError(RuntimeError):
    """A paid overage purchase this backend cannot turn into credits — a currency the
    overage rate is not stated in, or a session reporting no amount. Raised so the event
    stays visibly unprocessed with its reason, rather than a payment granting nothing."""


class UnpriceableSubscriptionError(RuntimeError):
    """A subscription names a price this deployment does not configure.

    **Raised rather than ignored, and the difference is a student's plan.** A well-formed
    subscription whose price id the catalogue does not know means a price exists in Stripe
    that Eulen cannot map back to a tier — a deployment that is missing a price id, or a
    price created in the dashboard and never added here. Acknowledging that event would
    mark it processed with no transition, leaving a paying student on the tier they had,
    for good and with nothing saying why. Raised, it keeps the row's `last_error`, retries
    under §24.3's bounded backoff, and is visible to whoever fixes the catalogue.

    A payload that is malformed — no items, no price — stays a logged no-op: that is not a
    configuration gap, and retrying it would never help.
    """


CUSTOMER_PREFIX: Final = "cus_"
SUBSCRIPTION_PREFIX: Final = "sub_"
"""What a Stripe customer and subscription id begin with. Checked before one is written:
these values are compared to the ones on file, and an expanded object or a placeholder
stored as though it were an id would refuse every later event for the real subscription."""

UNIQUE_VIOLATION: Final = "23505"
"""Postgres' unique-violation SQLSTATE, per the standard's class 23."""


@dataclass(frozen=True, slots=True)
class OverageRate:
    """What one overage credit sells for (§18.7).

    The credit's fixed cost times `overage_price_multiplier` — "a modest markup, not sold
    at cost". Derived rather than declared, so there is no third place the rate could be
    written down differently.
    """

    credit_cost_usd: Decimal
    multiplier: Decimal

    @property
    def price_per_credit_usd(self) -> Decimal:
        return self.credit_cost_usd * self.multiplier

    def credits_for(self, amount_usd: Decimal) -> Decimal:
        """How many credits a payment of `amount_usd` buys.

        Rounded **down**, to the ledger's own precision. A grant that rounded up would
        hand out credits nobody paid for; rounding down at the sixth decimal place costs
        a student less than a millionth of one message.
        """
        if self.price_per_credit_usd <= 0:  # pragma: no cover — configuration is > 0
            raise ValueError("The overage rate must be positive.")
        exact = amount_usd / self.price_per_credit_usd
        return exact.quantize(_CREDIT_QUANTUM, rounding=ROUND_DOWN)


def _share(granted: Decimal, part: int, whole: int) -> Decimal:
    """`granted × part / whole`, rounded up to the ledger's precision and never past
    `granted` — the share of a purchase a refund or a dispute takes back."""
    exact = granted * Decimal(part) / Decimal(whole)
    return min(granted, exact.quantize(_CREDIT_QUANTUM, rounding=ROUND_UP))


def _object(payload: dict[str, Any]) -> dict[str, Any]:
    """The `data.object` an event is about."""
    data = payload.get("data")
    if not isinstance(data, dict):
        return {}
    obj = data.get("object")
    return obj if isinstance(obj, dict) else {}


def _instant(value: Any) -> datetime | None:
    """A Stripe unix timestamp as an aware UTC datetime."""
    if not isinstance(value, int):
        return None
    return datetime.fromtimestamp(value, tz=UTC)


def _stripe_id(value: Any, prefix: str) -> str | None:
    """A Stripe object id of the expected kind, or `None`.

    Checked for its prefix rather than merely for being a string. Stripe sends an id as a
    string and an *expanded object* in its place whenever the caller asked for expansion, so
    a payload can carry a dict where an id belongs — and a value like that, written onto the
    account, would compare unequal to the real id on every later event and refuse all of
    them for the subscription the student is actually on.
    """
    if isinstance(value, str) and value.startswith(prefix):
        return value
    return None


def _invoice_subscription_id(invoice: dict[str, Any]) -> str | None:
    """The subscription an invoice bills, from either place the API puts it.

    `invoice.paid` and `invoice.payment_failed` name the subscription at the top level on
    the pinned API version, and nested under `parent.subscription_details` on the shapes
    since the 2025-03-31 release — the same nested location `_user_id` reads its metadata
    from. Read from both, because whether an invoice may touch an account's plan must not
    depend on which of the two the payload happens to use.
    """
    direct = _stripe_id(invoice.get("subscription"), SUBSCRIPTION_PREFIX)
    if direct is not None:
        return direct
    parent = invoice.get("parent")
    details = parent.get("subscription_details") if isinstance(parent, dict) else None
    raw = details.get("subscription") if isinstance(details, dict) else None
    return _stripe_id(raw, SUBSCRIPTION_PREFIX)


def _subscription_period_end(subscription: dict[str, Any]) -> datetime | None:
    """The end of a subscription's current period, from either place the API puts it.

    At the top level on the shapes before the 2025-03-31 release, and on each subscription
    item since — the pinned SDK's `Subscription` no longer carries the field at all, only
    `SubscriptionItem` does. Reading the top level alone meant a payload at the pinned
    version recorded no period end for any personal plan.
    """
    direct = _instant(subscription.get("current_period_end"))
    if direct is not None:
        return direct
    items = subscription.get("items")
    data = items.get("data") if isinstance(items, dict) else None
    first = data[0] if isinstance(data, list) and data else None
    return _instant(first.get("current_period_end")) if isinstance(first, dict) else None


def _ends_at_period_end(subscription: dict[str, Any]) -> bool:
    """Whether a subscription is set to end rather than renew: "cancel at period end"
    (`cancel_at_period_end`), or a date it is set to end on (`cancel_at`)."""
    return (
        subscription.get("cancel_at_period_end") is True
        or subscription.get("cancel_at") is not None
    )


def _is_seat_fallback(subscription: dict[str, Any]) -> bool:
    """Whether a subscription is one §19.6's fallback started (§32.101), by the purpose Eulen
    wrote onto it."""
    metadata = subscription.get("metadata")
    return isinstance(metadata, dict) and metadata.get(METADATA_PURPOSE) == PURPOSE_SEAT_FALLBACK


def _user_id(payload: dict[str, Any], *, report: bool = True) -> uuid.UUID | None:
    """Eulen's own user id, from the session's metadata or reference. An unparseable one is
    logged unless `report` is off, for a second read of an object already reported.

    Read from what Eulen wrote onto the session, never inferred from an email address:
    §4.2 deliberately does not make `users.email` unique, because uniqueness there would
    be Eulen asserting something the identity provider does not guarantee — and matching
    a payment to an account by a non-unique column is how a student pays for someone
    else's plan.
    """
    obj = _object(payload)
    metadata = obj.get("metadata")
    raw = metadata.get(METADATA_USER_ID) if isinstance(metadata, dict) else None
    if raw is None:
        raw = obj.get("client_reference_id")
    if raw is None:
        # An invoice carries none of the above: the subscription's metadata reaches it only
        # as a snapshot under `parent.subscription_details` (the API's shape since the
        # 2025-03-31 release; the pinned SDK's `Invoice.Parent.SubscriptionDetails`). Read
        # from there, `invoice.paid` and `invoice.payment_failed` find their student;
        # without it every renewal and every failed charge was acknowledged and ignored.
        parent = obj.get("parent")
        details = parent.get("subscription_details") if isinstance(parent, dict) else None
        snapshot = details.get("metadata") if isinstance(details, dict) else None
        raw = snapshot.get(METADATA_USER_ID) if isinstance(snapshot, dict) else None
    if not isinstance(raw, str):
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        if not report:
            return None
        # The object's own type, never the id: this line exists so support can tell which
        # Stripe object arrived malformed, and a value that failed to parse as a UUID is
        # not something a log should keep either way.
        logger.warning(
            "Payment object carried an unparseable Eulen user id",
            extra={"stripe_object": str(obj.get("object"))},
        )
        return None


def _plan_from_subscription(
    gateway: PaymentGateway, payload: dict[str, Any]
) -> tuple[Tier, BillingInterval] | None:
    """Which plan a `customer.subscription.*` event is about.

    Resolved from the **price id on the subscription's first item**, matched against the
    configured catalogue. Not from the product name and not from the amount: the price id
    is the only identifier that is stable across a price change, and matching on an
    amount would silently reclassify every subscriber the day a price moves.

    Returns `None` only for a payload that carries no price id at all — the shape is
    malformed and no retry will improve it. A price id the catalogue does not know is a
    different fact and raises, because that is a deployment missing a price the student is
    actually being billed for (§24.3).
    """
    obj = _object(payload)
    items = obj.get("items")
    data = items.get("data") if isinstance(items, dict) else None
    if not isinstance(data, list) or not data:
        return None
    first = data[0]
    price = first.get("price") if isinstance(first, dict) else None
    price_id = price.get("id") if isinstance(price, dict) else None
    if not isinstance(price_id, str) or not price_id:
        return None
    for reference in gateway.catalogue:
        if reference.price_id == price_id:
            return reference.tier, reference.interval
    raise UnpriceableSubscriptionError(
        f"Subscription references a price this deployment does not configure: {price_id!r}."
    )


async def _created_before(session: AsyncSession, subscription_id: str, at: datetime) -> bool:
    """Whether a creation of this subscription, earlier than `at`, has already been applied."""
    found = await session.scalar(
        select(StripeEvent.stripe_event_id)
        .where(StripeEvent.event_type == SUBSCRIPTION_CREATED)
        .where(StripeEvent.processed_at.is_not(None))
        .where(StripeEvent.payload["data"]["object"]["id"].astext == subscription_id)
        .where(cast(StripeEvent.payload["created"].astext, BigInteger) < int(at.timestamp()))
        .limit(1)
    )
    return found is not None


async def _on_file_for_another(session: AsyncSession, customer_id: str, user_id: uuid.UUID) -> bool:
    """Whether `customer_id` is the processor customer of an account other than `user_id`."""
    found = await session.scalar(
        select(Subscription.id)
        .where(Subscription.stripe_customer_id == customer_id)
        .where(Subscription.user_id != user_id)
        .limit(1)
    )
    return found is not None


async def _lock_payment(session: AsyncSession, payment_intent_id: str) -> None:
    """Apply one payment's grant, refunds and disputes one at a time.

    A refund or a dispute names a payment and no account, and the purchase it looks for may
    be being recorded at that moment, so there is no row to lock yet. Taken before either
    side reads: the refund then finds the purchase, or the grant finds the refund.
    """
    await lock_content_address(session, "stripe_payment", payment_intent_id)


async def _grant_overage(
    session: AsyncSession,
    movements: Movements,
    *,
    user_id: uuid.UUID,
    granted: Decimal,
    checkout_session_id: str,
    payment_intent_id: str,
    at: datetime,
) -> bool:
    """Add purchased credits to the overage balance. Idempotent on the session id.

    The purchase row is inserted **first**, so the unique constraint decides whether
    this delivery is the one that grants. Crediting first and recording afterwards would
    make a redelivery that raced the insert credit twice — the balance would move before
    anything could refuse it.

    The movement is queued either way. A conflicting purchase row normally means the
    credits were granted too, but a crash between that commit and the effect's apply
    leaves the row present and the credits still owed — and picking that up here is what
    makes a redelivery of an old event self-healing rather than a job for the sweeper
    alone. Either way the effect's own name, `grant:{checkout_session}`, is what records
    it once.
    """
    try:
        # A SAVEPOINT, not the outer transaction. A duplicate delivery must lose exactly
        # this insert; `session.rollback()` here would discard everything the caller has
        # done in the same transaction, including plan changes and outbox events that
        # have nothing to do with this purchase.
        async with session.begin_nested():
            session.add(
                OveragePurchase(
                    user_id=user_id,
                    stripe_checkout_session_id=checkout_session_id,
                    stripe_payment_intent_id=payment_intent_id,
                    credits_granted=granted,
                    granted_at=at,
                )
            )
    except IntegrityError as error:
        # Distinguished by SQLSTATE, not by the constraint's name: the unique constraint is
        # auto-named, so a name match would break the first time the column is spelled
        # differently — and treating *any* integrity error here as "already granted" would
        # swallow a foreign-key or check failure as a successful redelivery.
        if getattr(error.orig, "sqlstate", None) != UNIQUE_VIOLATION:
            raise
        logger.info(
            "Overage purchase already granted",
            extra={"user_id": str(user_id)},
        )
        recorded = False
    else:
        recorded = True

    await movements.queue(
        session,
        op_id=f"grant:{checkout_session_id}",
        user_id=user_id,
        pool=None,
        amount=granted,
        from_overage=True,
        at=at,
        reference=payment_intent_id,
    )

    if not recorded:
        return False
    logger.info(
        "Overage credits granted",
        extra={"user_id": str(user_id), "credits_granted": str(granted)},
    )
    return True


def subscription_event_account(event: StripeEvent) -> uuid.UUID | None:
    """The account a subscription's creation or change names, or `None` for any other event.

    What the event's processing hands on once it has committed (`jobs._process`): a deleted
    account a subscription event names may hold a plan that must be ended
    (`billing.departures`), and Stripe is asked outside the event's transaction.
    """
    if event.event_type not in (SUBSCRIPTION_CREATED, SUBSCRIPTION_UPDATED):
        return None
    # Not reported: the event's own handler reads the same id and reports a malformed one.
    return _user_id(event.payload, report=False)


class EventProcessor:
    """Applies one verified Stripe event to entitlement state.

    Holds the gateway because resolving a plan needs the configured catalogue and an
    overage grant needs the price Stripe actually charged. It holds no session: the
    caller owns the transaction, so the plan change, its `entitlement_snapshots` row and
    its Track A outbox event commit together or not at all (§19.5, §23.3).
    """

    def __init__(self, gateway: PaymentGateway, rate: OverageRate, movements: Movements) -> None:
        self._gateway = gateway
        self._rate = rate
        self._movements = movements

    async def apply(self, session: AsyncSession, event: StripeEvent) -> None:
        """Act on one event. Unknown types are a no-op, never an error (§19.2)."""
        if event.event_type not in HANDLED_EVENT_TYPES:
            logger.info(
                "Payment event stored and acknowledged without action",
                extra={"stripe_event_type": event.event_type},
            )
            return

        payload = event.payload
        at = _instant(payload.get("created")) or datetime.now(UTC)

        # An institution's own Stripe customer is matched first, before anything reads a
        # student id: its lump invoice is the institution's, and an event about it must never
        # reach a student's plan — whatever metadata a hand-edited invoice may carry (§32.101).
        customer = _stripe_id(_object(payload).get("customer"), CUSTOMER_PREFIX)
        if customer is not None:
            institution = await institution_for_customer(session, customer)
            if institution is not None:
                await self._institution_event(session, institution, event, at)
                return

        # One account's events are applied one at a time. Each handler reads the plan and then
        # writes it under `resolve(..., for_update=True)`, but an account with no plan row yet
        # has nothing for that to lock: two of its events processed at once both read the
        # default Idle plan, and the second wrote over what the first had just decided — an
        # unpaid creation's expiry, recording a plan the student never had. The account's own
        # row always exists, so it is what serialises them. Taken first, before any plan, seat
        # or charge row, in the order a key redemption takes the same rows (`billing.router`).
        user_id = _user_id(payload, report=False)
        if user_id is not None:
            await lock_account(session, user_id)

        # A processor customer is one account's. An event naming an account and a customer
        # already on file for another would hand the first the second's portal, and through
        # it their invoices and their plan's cancellation — so it moves nothing. The lock makes
        # two accounts' first events about one customer take turns, so one of them is refused.
        if user_id is not None and customer is not None:
            await lock_content_address(session, "payment_customer", customer)
            if await _on_file_for_another(session, customer, user_id):
                logger.error(
                    "A payment event names an account and another account's customer; ignored",
                    extra={"user_id": str(user_id), "stripe_event_type": event.event_type},
                )
                return

        if event.event_type == CHECKOUT_COMPLETED:
            await self._checkout_completed(session, payload, at)
        elif event.event_type == ASYNC_PAYMENT_SUCCEEDED:
            await self._async_payment_succeeded(session, payload, at)
        elif event.event_type == CHARGE_REFUNDED:
            await self._charge_refunded(session, payload, at)
        elif event.event_type == DISPUTE_CREATED:
            await self._dispute_created(session, payload, at)
        elif event.event_type == DISPUTE_CLOSED:
            await self._dispute_closed(session, payload, at)
        elif event.event_type == SUBSCRIPTION_CREATED:
            await self._subscription_changed(session, payload, at, creation=True)
        elif event.event_type == SUBSCRIPTION_UPDATED:
            await self._subscription_changed(session, payload, at, creation=False)
        elif event.event_type == SUBSCRIPTION_DELETED:
            await self._subscription_deleted(session, payload, at)
        elif event.event_type == INVOICE_PAID:
            await self._invoice_paid(session, payload, at)
        elif event.event_type == INVOICE_PAYMENT_FAILED:
            await self._invoice_failed(session, payload, at)

    async def _apply_again(
        self,
        session: AsyncSession,
        event_types: tuple[str, ...],
        field: str,
        value: str,
        *,
        since: datetime,
    ) -> None:
        """Apply the events already processed about something only now on file, oldest first.

        Stripe delivers in no particular order, so an event can be processed before the one
        that puts its subject on file, and find nothing to act on. Whatever puts it on file
        applies those events again here. One not processed yet is left to its own turn, which
        will find its subject, so an event that cannot be applied holds up no other.

        Both sides hold the account's lock or the payment's until they commit, so an event
        that found nothing is marked processed by the time this looks.
        """
        processed = await session.execute(
            select(StripeEvent)
            .where(StripeEvent.event_type.in_(event_types))
            .where(StripeEvent.processed_at >= since - CLOCK_MARGIN)
            .where(StripeEvent.payload["data"]["object"][field].astext == value)
        )
        for event in sorted(
            processed.scalars(),
            key=lambda event: _instant(event.payload.get("created")) or event.created_at,
        ):
            await self.apply(session, event)

    async def _institution_event(
        self, session: AsyncSession, institution: Institution, event: StripeEvent, at: datetime
    ) -> None:
        """An event about an institution's own customer: recorded, and nothing moved.

        Its invoice's outcome joins the institution's history for the operator (§32.100: the
        lapse authority is the operator surface, and institutional money may also arrive by
        transfer or in cash). Every other event for that customer is acknowledged and
        ignored — there is no student on the other end of it to act for.
        """
        kind = {
            INVOICE_PAID: InstitutionEventKind.INVOICE_PAID,
            INVOICE_PAYMENT_FAILED: InstitutionEventKind.INVOICE_PAYMENT_FAILED,
        }.get(event.event_type)
        extra = {"institution_id": str(institution.id), "stripe_event_type": event.event_type}
        if kind is None:
            logger.info("Event for an institution's customer; nothing to apply", extra=extra)
            return
        await record_signal(
            session,
            institution,
            kind,
            stripe_event_id=event.stripe_event_id,
            stripe_invoice_id=_stripe_id(_object(event.payload).get("id"), INVOICE_PREFIX),
            at=at,
        )
        if kind is InstitutionEventKind.INVOICE_PAYMENT_FAILED:
            # A warning, because it is what an operator acts on: the decision to lapse is
            # theirs, and this is the signal that one may be due.
            logger.warning("An institution's invoice payment failed", extra=extra)
        else:
            logger.info("An institution's invoice was paid", extra=extra)

    async def _checkout_completed(
        self, session: AsyncSession, payload: dict[str, Any], at: datetime
    ) -> None:
        """A student finished paying — for a plan, or for overage credits (§18.7, §19.2).

        A subscription checkout is deliberately **not** where the plan transition happens:
        Stripe sends `customer.subscription.created` for that, and acting on both would
        write the transition twice from two events that can arrive in either order.
        `checkout.session.completed` says a payment was started; the subscription's own
        status is what says the plan is live. What this handler does for a subscription is
        carry the customer id back, so the portal is reachable even before the subscription
        event lands.

        **The customer id alone, never the subscription id.** The subscription id on this
        session names a subscription the plan state has not seen yet, and writing it here
        would make the `customer.subscription.created` that follows look like a change to a
        subscription already on file — losing the `CHECKOUT` reason that records, in the
        audit trail, that a completed purchase is what raised the tier.
        """
        obj = _object(payload)
        user_id = _user_id(payload)
        if user_id is None:
            logger.warning("Checkout completed with no Eulen user id; ignoring")
            return

        metadata = obj.get("metadata")
        purpose = metadata.get(METADATA_PURPOSE) if isinstance(metadata, dict) else None

        if purpose == PURPOSE_OVERAGE:
            if obj.get("payment_status") != "paid":
                # An asynchronous method — a bank debit — completes the session before the
                # money moves. The grant waits for `async_payment_succeeded`; granting now
                # would hand out credits for a payment that may still fail.
                logger.info(
                    "Overage checkout completed unpaid; awaiting the payment",
                    extra={"user_id": str(user_id)},
                )
                return
            await self._grant(session, obj, user_id, at)
            return

        if purpose == PURPOSE_SEAT_FALLBACK:
            # The student saved a card for §19.6's fallback (§32.101). Making it the
            # customer's default is what the off-session charge reads; a Stripe failure
            # raises `ProcessorUnavailableError`, so the event is retried rather than leaving a
            # consent with no card behind it. The customer id is then recorded below, as for
            # any other session.
            setup_intent = obj.get("setup_intent")
            cards = self._gateway.saved_cards
            if (
                cards is not None
                and isinstance(setup_intent, str)
                and not await cards.adopt_setup(setup_intent)
            ):
                logger.info(
                    "A fallback card setup completed with no card to adopt",
                    extra={"user_id": str(user_id)},
                )

        customer_id = _stripe_id(obj.get("customer"), CUSTOMER_PREFIX)
        if customer_id is None:
            logger.info(
                "Checkout completed without a customer id; nothing to record",
                extra={"user_id": str(user_id)},
            )
            return
        await record_identity(
            session,
            user_id,
            customer_id=customer_id,
            subscription_id=None,
            creation=False,
        )

    async def _async_payment_succeeded(
        self, session: AsyncSession, payload: dict[str, Any], at: datetime
    ) -> None:
        """An asynchronous payment for overage cleared — the grant its checkout deferred."""
        obj = _object(payload)
        metadata = obj.get("metadata")
        purpose = metadata.get(METADATA_PURPOSE) if isinstance(metadata, dict) else None
        if purpose != PURPOSE_OVERAGE:
            return
        user_id = _user_id(payload)
        if user_id is None:
            logger.warning("Overage payment succeeded with no Eulen user id; ignoring")
            return
        await self._grant(session, obj, user_id, at)

    async def _grant(
        self, session: AsyncSession, checkout: dict[str, Any], user_id: uuid.UUID, at: datetime
    ) -> None:
        """Grant a paid overage checkout its credits, net of Stripe's fee (§18.7).

        Priced from `amount_total`, which is what Stripe charged including any quantity the
        student chose, times the share of it that settled to Eulen.
        """
        session_id = checkout.get("id")
        payment_intent_id = checkout.get("payment_intent")
        amount_total = checkout.get("amount_total")
        currency = checkout.get("currency")
        if not isinstance(session_id, str) or not isinstance(payment_intent_id, str):
            raise UnpriceableOverageError("A paid overage checkout carried no payment.")
        if not isinstance(amount_total, int) or amount_total <= 0:
            raise UnpriceableOverageError("A paid overage checkout reported no amount.")
        if not isinstance(currency, str) or currency.casefold() != "usd":
            raise UnpriceableOverageError(
                f"Overage is priced in USD; this checkout was paid in {currency!r}."
            )
        settled = await self._gateway.settled_charge(payment_intent_id)
        if settled is None:
            raise ChargeNotSettledError(
                "The overage payment has not settled yet; its grant is retried."
            )
        paid = Decimal(amount_total) / Decimal(100)
        granted = self._rate.credits_for(paid * settled.net_ratio)
        if granted <= 0:
            raise UnpriceableOverageError("A paid overage checkout settled to nothing.")
        await _lock_payment(session, payment_intent_id)
        recorded = await _grant_overage(
            session,
            self._movements,
            user_id=user_id,
            granted=granted,
            checkout_session_id=session_id,
            payment_intent_id=payment_intent_id,
            at=at,
        )
        if recorded:
            await self._apply_again(
                session, ABOUT_A_PAYMENT, "payment_intent", payment_intent_id, since=at
            )

    async def _purchase(
        self, session: AsyncSession, payment_intent_id: object
    ) -> OveragePurchase | None:
        """The overage purchase a charge event is about, locked; `None` for any other
        charge — a subscription's, which moves no credits."""
        if not isinstance(payment_intent_id, str):
            return None
        await _lock_payment(session, payment_intent_id)
        return (
            (
                await session.execute(
                    select(OveragePurchase)
                    .where(OveragePurchase.stripe_payment_intent_id == payment_intent_id)
                    .with_for_update()
                )
            )
            .scalars()
            .first()
        )

    async def _charge_refunded(
        self, session: AsyncSession, payload: dict[str, Any], at: datetime
    ) -> None:
        """Take back the refunded share of an overage purchase's credits (§18.7).

        Cumulative: the processor reports the total refunded so far
        (`PaymentGateway.refund_totals`), so the share is recomputed
        from it and only the difference is taken — a second partial refund, or this event
        delivered again, moves nothing twice. Rounded up, in Eulen's favour, and never past
        what the purchase granted: credits a dispute already holds become the refund's, and
        that dispute's close does not return them.

        The clawback is named for the cumulative level it brings the refund to, not for
        this delivery: `refund:{payment_intent}:{total}`. A partial refund to 30 credits and
        a later one to 50 are two effects and get two rows; the same event twice derives the
        same name and reaches the same row.
        """
        charge = _object(payload)
        purchase = await self._purchase(session, charge.get("payment_intent"))
        if purchase is None:
            return
        totals = await self._gateway.refund_totals(charge)
        if totals is None:
            logger.warning("A refund carried no amounts; nothing taken back")
            return
        amount, refunded = totals
        already = purchase.credits_refunded + purchase.credits_disputed
        purchase.credits_refunded = max(
            purchase.credits_refunded, _share(purchase.credits_granted, refunded, amount)
        )
        purchase.credits_disputed = min(
            purchase.credits_disputed, purchase.credits_granted - purchase.credits_refunded
        )
        taken = purchase.credits_refunded + purchase.credits_disputed - already
        if taken <= 0:
            return
        await self._movements.queue(
            session,
            op_id=f"refund:{purchase.stripe_payment_intent_id}:{purchase.credits_refunded:.6f}",
            user_id=purchase.user_id,
            pool=None,
            amount=-taken,
            from_overage=True,
            at=at,
            reference=charge.get("id") if isinstance(charge.get("id"), str) else None,
        )
        logger.info(
            "Overage credits taken back for a refund",
            extra={"user_id": str(purchase.user_id), "credits_taken": str(taken)},
        )

    async def _dispute_created(
        self, session: AsyncSession, payload: dict[str, Any], at: datetime
    ) -> None:
        """Hold back the disputed share of an overage purchase's credits (§18.7).

        Named for the dispute, `dispute_hold:{dispute}`: a payment can be disputed more than
        once, and each dispute holds its own share, once however often it is delivered.

        A dispute whose share cannot be worked out — its amount cannot be read, or its charge
        has no amount in the dispute's currency — holds everything the purchase has left.
        Holding nothing would leave the credits of a payment its buyer is taking back free to
        spend; what is held is returned if the dispute is won.
        """
        dispute = _object(payload)
        purchase = await self._purchase(session, dispute.get("payment_intent"))
        if purchase is None:
            return
        dispute_id = dispute.get("id")
        disputed = dispute.get("amount")
        charge_id = dispute.get("charge")
        if not isinstance(dispute_id, str) or not isinstance(charge_id, str):
            logger.warning("A dispute carried no id or charge; nothing held back")
            return
        held = purchase.credits_granted - purchase.credits_refunded - purchase.credits_disputed
        share = None
        if isinstance(disputed, int):
            currency = dispute.get("currency")
            charged = await self._gateway.charge_amount_minor(
                charge_id, currency if isinstance(currency, str) else None
            )
            if charged is not None:
                share = _share(purchase.credits_granted, disputed, charged)
        if share is None:
            logger.error(
                "A dispute's share could not be worked out; all the purchase has left is held",
                extra={"user_id": str(purchase.user_id)},
            )
        else:
            held = min(share, held)
        if held <= 0 or not await self._movements.queue(
            session,
            op_id=f"dispute_hold:{dispute_id}",
            user_id=purchase.user_id,
            pool=None,
            amount=-held,
            from_overage=True,
            at=at,
            reference=charge_id,
        ):
            return
        purchase.credits_disputed += held
        logger.info(
            "Overage credits held back for a dispute",
            extra={"user_id": str(purchase.user_id), "credits_held": str(held)},
        )
        await self._apply_again(session, (DISPUTE_CLOSED,), "id", dispute_id, since=at)

    async def _dispute_closed(
        self, session: AsyncSession, payload: dict[str, Any], at: datetime
    ) -> None:
        """Return the held-back credits if Eulen kept the money; otherwise keep them, and
        a lost dispute ends the account's overage purchases (§18.7).

        Either outcome is one fact and takes one name, `dispute_close:{dispute}`: a dispute
        closes once, and a redelivery of the close reaches that row rather than moving the
        balance again. What is returned is what this dispute took, less what a refund has
        taken over since. A loss still records a zero movement, because the close was
        processed and the mirror has to say so.
        """
        dispute = _object(payload)
        purchase = await self._purchase(session, dispute.get("payment_intent"))
        if purchase is None:
            return
        status = dispute.get("status")
        if status in DISPUTE_RETURNED:
            hold = await session.scalar(
                select(BalanceMovement.amount).where(
                    BalanceMovement.op_id == f"dispute_hold:{dispute.get('id')}"
                )
            )
            returned = min(-(hold or Decimal(0)), purchase.credits_disputed)
            if returned <= 0 or not await self._movements.queue(
                session,
                op_id=f"dispute_close:{dispute.get('id')}",
                user_id=purchase.user_id,
                pool=None,
                amount=returned,
                from_overage=True,
                at=at,
            ):
                return
            purchase.credits_disputed -= returned
            logger.info(
                "Overage credits returned after a dispute closed in Eulen's favour",
                extra={"user_id": str(purchase.user_id), "credits_returned": str(returned)},
            )
            return
        if status == DISPUTE_LOST:
            # The block is written onto the row itself, so the row is created and held
            # here rather than left to the movement's apply, which has not run yet. A lost
            # dispute ends overage purchases whatever the account had bought before,
            # including nothing.
            balance = await ensure_overage(session, purchase.user_id, for_update=True)
            if balance.purchases_blocked_at is None:
                balance.purchases_blocked_at = at
            await self._movements.queue(
                session,
                op_id=f"dispute_close:{dispute.get('id')}",
                user_id=purchase.user_id,
                pool=None,
                amount=Decimal(0),
                from_overage=True,
                at=at,
            )
            logger.warning(
                "An overage dispute was lost; overage purchases are blocked for this account",
                extra={"user_id": str(purchase.user_id)},
            )

    async def _subscription_changed(
        self,
        session: AsyncSession,
        payload: dict[str, Any],
        at: datetime,
        *,
        creation: bool,
    ) -> None:
        """A subscription was created or changed — the canonical plan transition.

        **Identity first.** Before anything is written, the event's identifiers are matched
        against the ones on file, and an event naming a subscription this account is not on
        changes nothing. That is what stops a cancellation or a renewal of a dead
        subscription from moving the plan a student has since replaced it with.

        The reason recorded distinguishes a first activation from an upgrade, a downgrade
        and a renewal by comparing the new tier against the one already on file, which is
        what makes the audit trail readable later (§19.5). A status that is not entitled is
        recorded as a payment failure or a cancellation rather than as an "update", because
        §19.5's whole point is that those two produce the same graceful pause and the record
        has to say which it was.
        """
        obj = _object(payload)
        user_id = _user_id(payload)
        if user_id is None:
            logger.warning("Subscription event carried no Eulen user id; ignoring")
            return

        plan = _plan_from_subscription(self._gateway, payload)
        if plan is None:
            logger.warning(
                "Subscription payload named no price id; nothing to apply",
                extra={"user_id": str(user_id)},
            )
            return
        tier, interval = plan

        # Read under the row's lock, and before `record_identity` writes the identifiers
        # onto it: this is the question "was the account already on a Stripe subscription",
        # which identity recording is about to answer "no" to by adopting the id.
        current = await resolve(session, user_id, for_update=True)
        on_file = current.stripe_subscription_id
        first_activation = on_file is None
        subscription_id = _stripe_id(obj.get("id"), SUBSCRIPTION_PREFIX)

        raw_status = obj.get("status")
        status = _STRIPE_STATUS.get(raw_status) if isinstance(raw_status, str) else None
        if status is None:
            logger.warning(
                "Subscription carried an unmapped status; treating it as paused",
                extra={"stripe_subscription_status": str(raw_status)},
            )
            status = SubscriptionStatus.PAUSED

        fallback = _is_seat_fallback(obj)
        if fallback and await covered_otherwise(
            session, current, besides=subscription_id, now=datetime.now(UTC)
        ):
            # A fallback never replaces other cover (§32.101): asked before identity is
            # recorded, because a fallback's creation would otherwise supersede the plan the
            # student pays for, or the seat they are on, on the account's one row. Its charge
            # is still settled — it was paid — and the seat sweep ends it at its period end.
            await self._settle_fallback(session, obj, subscription_id, status)
            logger.warning(
                "A seat fallback arrived for an account covered otherwise; not applied",
                extra={"user_id": str(user_id)},
            )
            return

        if (
            creation
            and subscription_id is not None
            and subscription_id != on_file
            and await covered_otherwise(
                session, current, besides=subscription_id, now=datetime.now(UTC)
            )
            and await _created_before(session, subscription_id, at)
        ):
            # A subscription is created once. A second creation for one the account is not
            # on is Dodo Payments reporting a subscription the account has left as active
            # again (`dodo_events`): one on hold, paid late, after the account had moved to
            # another plan, a seat or a grant. It is taken as the update it is, so it replaces
            # none of them — where the account has nothing else in force it still starts the
            # plan, since it is then the one being paid for.
            creation = False

        # A subscription whose creation arrived before its first payment completed is applied
        # by its first entitled event as that creation would have been: the event that starts
        # it, whichever of Stripe's events it turns out to be.
        pending = (
            subscription_id is not None
            and subscription_id == current.pending_stripe_subscription_id
        )
        starts = creation or pending

        if (
            starts
            and status is SubscriptionStatus.PAUSED
            and not fallback
            and subscription_id is not None
            and subscription_id != on_file
        ):
            # Stripe creates a subscription before its first invoice is paid (`incomplete`),
            # and one whose payment never completes ends `incomplete_expired`: neither entitles
            # anything, so neither may move the plan. Recording one as the plan left an Idle
            # account "paused" on a plan it never had, put a seat holder buying their own plan
            # back on the seat, where the `active` update that followed was ignored, and paused
            # a plan still paid for when a second checkout's subscription was created unpaid.
            # The subscription is noted instead, and its first entitled event applies it.
            await record_pending(
                session,
                user_id,
                customer_id=_stripe_id(obj.get("customer"), CUSTOMER_PREFIX),
                subscription_id=subscription_id,
            )
            logger.info(
                "A subscription is not paid for yet; the plan is unchanged",
                extra={"user_id": str(user_id)},
            )
            if creation:
                # The event that starts it may have come first, and was ignored as being
                # about a subscription this account is not on.
                await self._apply_again(
                    session, ABOUT_A_SUBSCRIPTION, "id", subscription_id, since=at
                )
            return

        if current.status is SubscriptionStatus.INSTITUTIONAL and not starts:
            # The account's plan is the institution's, so an update to a subscription of
            # its own has nothing to move (§19.6). This is not only about stale
            # identifiers: a **creation** event is the one case that may take an account
            # off a seat, because §19.6 lets a seat holder buy a personal plan as a
            # standing fallback — and so is the first entitled event of a personal plan
            # whose creation arrived unpaid, which stands in for that creation. Nothing
            # else may — a renewal, a failed charge or a cancellation of a subscription the
            # row no longer names would otherwise end a seat the institution is still paying
            # for. Returned before the identifiers are recorded, so the row is not written to
            # either.
            logger.info(
                "Subscription event for an account on an institutional seat; ignoring",
                extra={"user_id": str(user_id)},
            )
            return

        if current.status is SubscriptionStatus.GRANTED and not starts:
            # The account's plan is one staff gave free, and it is on no subscription (§19.7):
            # granting cleared the id, so this event is about a subscription the account left
            # before the grant. With no id on file its own would be adopted as the account's,
            # and a renewal would then put the account on a card plan nobody bought, a failed
            # charge or a cancellation would take the granted plan away. Only an event that
            # starts a plan — one the person bought since — replaces a grant. Returned before
            # the identifiers are recorded, as above.
            logger.info(
                "Subscription event for an account on a granted plan; ignoring",
                extra={"user_id": str(user_id)},
            )
            return

        identity = await record_identity(
            session,
            user_id,
            customer_id=_stripe_id(obj.get("customer"), CUSTOMER_PREFIX),
            subscription_id=subscription_id,
            creation=starts,
        )
        if identity is Identity.FOREIGN:
            logger.warning(
                "Subscription event names a subscription this account is not on; ignoring",
                extra={"user_id": str(user_id)},
            )
            return

        if fallback:
            await self._settle_fallback(session, obj, subscription_id, status)
        if subscription_id is not None and subscription_id == on_file:
            applied_at = current.subscription_event_at
            if (creation and (applied_at is None or at <= applied_at)) or (
                applied_at is not None and at < applied_at
            ):
                # Stripe delivers in no particular order, and this event describes the
                # subscription on file as it was before what has already been applied: a
                # creation precedes everything else about its subscription, and an update
                # Stripe created earlier than the last one applied is older than it. Applying
                # either would walk the tier, the status or the set-to-end state backwards — an
                # unpaid creation arriving after its own activation would pause the plan it
                # became. Events created in the same second cannot be told apart, so they
                # apply in the order they are processed. A creation later than what was
                # applied is not one of these: it is Dodo Payments reporting a subscription
                # active again (`dodo_events`), and it applies as the change it is.
                logger.info(
                    "A subscription event older than the state already applied; ignoring",
                    extra={"user_id": str(user_id)},
                )
                return
        if status is SubscriptionStatus.PAUSED and await self._resume_seat(session, current, at):
            return

        if status is SubscriptionStatus.PAUSED:
            reason = TransitionReason.CANCELLED
        elif status is SubscriptionStatus.PAST_DUE:
            reason = TransitionReason.PAYMENT_FAILED
        elif status is SubscriptionStatus.ACTIVE and fallback and on_file != subscription_id:
            # §19.6's fallback took over from a seat that ended (§32.101). Recorded as that,
            # not as a checkout: the student consented to it, and did not buy it today.
            reason = TransitionReason.SEAT_FALLBACK
        elif status is SubscriptionStatus.ACTIVE and first_activation:
            # The account had no subscription on file and now has a live one. That is what
            # a completed Checkout produces, and the only transition it can be — not a
            # "renewal" of a plan nothing had recorded.
            reason = TransitionReason.CHECKOUT
        elif tier.rank > current.tier.rank:
            reason = TransitionReason.UPGRADE
        elif tier.rank < current.tier.rank:
            reason = TransitionReason.DOWNGRADE
        else:
            reason = TransitionReason.RENEWAL

        applied = await transition(
            session,
            user_id,
            tier=tier,
            status=status,
            reason=reason,
            at=at,
            billing_interval=interval,
            stripe_customer_id=_stripe_id(obj.get("customer"), CUSTOMER_PREFIX),
            stripe_subscription_id=subscription_id,
            current_period_end=_subscription_period_end(obj),
            ends_at_period_end=_ends_at_period_end(obj),
        )
        applied.subscription_event_at = at
        if pending:
            applied.pending_stripe_subscription_id = None
        await session.flush()
        await self._reopen_departure(session, payload, user_id, subscription_id, status)
        if subscription_id is not None and subscription_id != on_file:
            # It may already have changed, or ended, while it was not on file.
            await self._apply_again(session, ABOUT_A_SUBSCRIPTION, "id", subscription_id, since=at)

    async def _reopen_departure(
        self,
        session: AsyncSession,
        payload: dict[str, Any],
        user_id: uuid.UUID,
        subscription_id: str | None,
        status: SubscriptionStatus,
    ) -> None:
        """Forget that Stripe confirmed it will end this plan, where the event shows it in force and
        no longer ending (BLK-4, `billing.departures`).

        Someone set it to renew again, or a cancellation was undone. A deleted or closed account,
        which nobody can sign in to, would be charged at the next renewal; one reopened since would
        never have its plan ended if it were closed or deleted again. With the record
        cleared, the request this event's processing makes once it commits — and the departure
        sweep after it, until Stripe answers — ends the plan again. Stripe is not called here:
        this runs inside the event's transaction, holding the subscription row's lock.
        """
        if subscription_id is None or status not in PAYING_STATUSES:
            return
        if _ends_at_period_end(_object(payload)):
            return
        current = await resolve(session, user_id, for_update=True)
        if current.departure_end_requested_for == subscription_id:
            current.departure_end_requested_for = None

    async def _resume_seat(
        self, session: AsyncSession, current: Subscription, at: datetime
    ) -> bool:
        """Put an account whose personal plan just ended back on a seat it still holds.

        **A seat and a personal plan are two payers** (§32.101). A student on a seat may buy a
        plan of their own (§19.6 lets them, as a standing fallback); the seat then waits behind
        that plan, still paid for by the institution. When the plan ends, the seat is
        what covers them — pausing instead would take away a plan their institution is still
        paying for. Whether the seat is still paid is asked now, not as of the event: a
        delivery that arrives after the seat's own date has passed finds nothing to resume.
        """
        held = await held_seat(session, current, now=datetime.now(UTC))
        if held is None:
            return False
        await cover(session, current.user_id, held, reason=TransitionReason.SEAT_RESUMED, at=at)
        return True

    async def _settle_fallback(
        self,
        session: AsyncSession,
        subscription: dict[str, Any],
        subscription_id: str | None,
        status: SubscriptionStatus,
    ) -> None:
        """Settle the charge row a paid seat-fallback subscription names.

        The webhook is the fallback's second author (§32.101). The sweep that started the
        charge records its outcome from Stripe's own answer, but a process that died before
        it could — or an attempt abandoned while Stripe was unreachable that Stripe had in
        fact completed — leaves the row unsettled, and this is where it is adopted: a paid
        subscription naming its row marks that row charged, so the record never says a
        student was not charged when they were. A row recorded as refused is adopted too: if
        Stripe says the subscription is live and paid, it was charged, whatever an attempt was
        told — and only a charged row is ever ended when it becomes redundant.
        """
        metadata = subscription.get("metadata")
        raw = metadata.get(METADATA_SEAT_FALLBACK) if isinstance(metadata, dict) else None
        try:
            charge_id = uuid.UUID(raw) if isinstance(raw, str) else None
        except ValueError:
            charge_id = None
        if charge_id is None or subscription_id is None or status is not SubscriptionStatus.ACTIVE:
            return
        charge = await session.get(SeatFallbackCharge, charge_id, with_for_update=True)
        if charge is not None and charge.state is not SeatFallbackState.CHARGED:
            charge.state = SeatFallbackState.CHARGED
            charge.stripe_subscription_id = subscription_id
            charge.settled_at = datetime.now(UTC)
            await session.flush()
            logger.info("A seat fallback charge was settled by its webhook")

    async def _subscription_deleted(
        self, session: AsyncSession, payload: dict[str, Any], at: datetime
    ) -> None:
        """A subscription ended — §19.5's pause, keeping the tier.

        The tier is **not** reset to Idle. `pause` keeps it and moves only the status,
        which is what makes a resume exact: the row still says which plan the student
        had, so re-activating restores it rather than reconstructing it (§32.58).

        **A deletion for a subscription this account is not on pauses nothing.** A student
        who subscribed again has their old subscription cancelled at Stripe, and that
        cancellation arrives here after the new one is live — pausing on it would end the
        plan they are paying for, because of a subscription they already left. The identity
        seam is the same one the change handler uses, so both agree on which subscription
        is the account's.
        """
        obj = _object(payload)
        user_id = _user_id(payload)
        if user_id is None:
            logger.warning("Subscription deletion carried no Eulen user id; ignoring")
            return
        current = await resolve(session, user_id, for_update=True)
        deleted = _stripe_id(obj.get("id"), SUBSCRIPTION_PREFIX)
        if deleted is not None and deleted == current.pending_stripe_subscription_id:
            # A subscription that was never paid for ended: it never was the plan, so there is
            # nothing to pause and nothing to resume — only the note of it to drop.
            current.pending_stripe_subscription_id = None
            await session.flush()
            logger.info(
                "A subscription that was never paid for ended; the plan is unchanged",
                extra={"user_id": str(user_id)},
            )
            return
        if current.status is SubscriptionStatus.INSTITUTIONAL:
            # §19.6's seat is paid for by the institution, so there is no subscription of
            # the student's to end. A deletion that names one the row still holds is a
            # leftover identifier — redemption clears it, but rows written before that did
            # exist — and pausing on it would take away a seat the student still holds.
            logger.info(
                "A deletion names a subscription of an account on an institutional seat; ignoring",
                extra={"user_id": str(user_id)},
            )
            return
        if current.status is SubscriptionStatus.GRANTED:
            # A granted plan is on no subscription (§19.7), so the one that ended is one the
            # account left before the grant: with no id on file it would be adopted, and the
            # granted plan paused for it.
            logger.info(
                "A deletion names a subscription of an account on a granted plan; ignoring",
                extra={"user_id": str(user_id)},
            )
            return
        identity = await record_identity(
            session,
            user_id,
            customer_id=_stripe_id(obj.get("customer"), CUSTOMER_PREFIX),
            subscription_id=deleted,
            creation=False,
        )
        if identity is Identity.FOREIGN:
            logger.warning(
                "A deletion names a subscription this account is not on; ignoring",
                extra={"user_id": str(user_id)},
            )
            return
        current = await resolve(session, user_id, for_update=True)
        if await self._resume_seat(session, current, at):
            return
        paused = await pause(session, user_id, reason=TransitionReason.CANCELLED, at=at)
        # A deletion is its subscription's last event: whatever Stripe sent before it, and
        # delivers after it, must not make the ended plan active again.
        if paused.subscription_event_at is None or paused.subscription_event_at < at:
            paused.subscription_event_at = at
            await session.flush()

    async def _invoice_subject(
        self, session: AsyncSession, payload: dict[str, Any]
    ) -> Subscription | None:
        """The plan an invoice is about, locked, if this invoice may act on it.

        Three seams, and each one is a way a late or misplaced invoice could otherwise move
        a plan that is no longer its business (§19.2, §19.5):

        1. **Status.** Only an `active` or `past_due` account takes a payment outcome, and
           this is asked **before** the identifiers are recorded — an invoice that may not
           act must not write to the row either. A paused account's final invoice must not
           re-activate it, an institutional seat is billed through the institution
           (§19.6), so its student's card has nothing to settle and nothing to record, and
           Idle is free.
        2. **Identity.** The invoice names a subscription, and an invoice for one the
           account is not on changes nothing.
        3. **Order.** An invoice's `period_end` is when its items closed — on a renewal, the
           moment the new period began, so it is never recorded as the plan's own. A plan
           on file that runs past it has already heard from the subscription itself, and an
           invoice arriving after that would walk its payment state backwards: `past_due`
           after the retry that cleared it.

        Returns `None` when the invoice may not act, and every caller then does nothing.
        """
        invoice = _object(payload)
        user_id = _user_id(payload)
        if user_id is None:
            logger.warning("Invoice carried no Eulen user id; ignoring")
            return None

        subscription = await resolve(session, user_id, for_update=True)
        if subscription.status not in PAYING_STATUSES or subscription.tier is Tier.IDLE:
            # Idle is free, so no invoice settles or fails anything on it — and the first
            # invoice of a subscription not yet paid for arrives while the account is still on
            # Idle. Recording that invoice's subscription as the account's would make it look
            # applied, and the event that later activates it would no longer be the first
            # activation (`record_pending`).
            logger.info(
                "Invoice for an account that is not paying by card; ignoring",
                extra={"user_id": str(user_id), "subscription_status": subscription.status.value},
            )
            return None

        identity = await record_identity(
            session,
            user_id,
            customer_id=_stripe_id(invoice.get("customer"), CUSTOMER_PREFIX),
            subscription_id=_invoice_subscription_id(invoice),
            creation=False,
        )
        if identity is Identity.FOREIGN:
            logger.warning(
                "An invoice names a subscription this account is not on; ignoring",
                extra={"user_id": str(user_id)},
            )
            return None

        period_end = _instant(invoice.get("period_end"))
        stored_end = subscription.current_period_end
        if period_end is not None and stored_end is not None and period_end < stored_end:
            logger.info(
                "An invoice closed before the period on file ends; ignoring",
                extra={"user_id": str(user_id)},
            )
            return None
        return subscription

    async def _invoice_paid(
        self, session: AsyncSession, payload: dict[str, Any], at: datetime
    ) -> None:
        """A renewal succeeded. Restores an account that was `past_due`.

        Recorded rather than assumed: a student whose retried card finally cleared has
        transitioned back to active, and an audit trail that showed the failure but not
        the recovery would misrepresent the account.
        """
        current = await self._invoice_subject(session, payload)
        if current is None:
            return
        await transition(
            session,
            current.user_id,
            tier=current.tier,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.RENEWAL,
            at=at,
        )

    async def _invoice_failed(
        self, session: AsyncSession, payload: dict[str, Any], at: datetime
    ) -> None:
        """A charge failed. Moves the account to `past_due`, not to paused.

        Stripe keeps retrying, and §19.5's pause is for a payment that finally gave up —
        which arrives as `customer.subscription.updated` with a terminal status, or as a
        deletion. Pausing here would cut a student off during the retry window their
        card may well clear in.
        """
        current = await self._invoice_subject(session, payload)
        if current is None:
            return
        await transition(
            session,
            current.user_id,
            tier=current.tier,
            status=SubscriptionStatus.PAST_DUE,
            reason=TransitionReason.PAYMENT_FAILED,
            at=at,
        )
