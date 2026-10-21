"""Turning verified Stripe events into entitlement state, and granting overage (§18.7,
§19.2, §19.5, §19.6).

**Stripe decides, this module records.** Nothing here changes a plan on its own
initiative: every transition below is caused by an event Stripe sent, which is what
keeps Stripe the single source of truth rather than one of two sources that can
disagree (§19.2).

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
from datetime import UTC, datetime
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.buckets import ensure_overage
from eulen.accounts.metering import CREDIT_SCALE
from eulen.accounts.movements import Movements
from eulen.accounts.subscriptions import (
    BillingInterval,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    pause,
    resolve,
    transition,
)
from eulen.billing.models import OveragePurchase, StripeEvent
from eulen.billing.stripe_gateway import StripeGateway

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
"""Metadata Eulen writes onto a Checkout session and reads back off its webhook.

Prefixed, because Stripe metadata is a shared namespace a human may also edit from the
dashboard, and an unprefixed `tier` is a key someone will eventually set by hand meaning
something else.
"""

PURPOSE_SUBSCRIPTION: Final = "subscription"
PURPOSE_OVERAGE: Final = "overage"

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


def _user_id(payload: dict[str, Any]) -> uuid.UUID | None:
    """Eulen's own user id, from the session's metadata or reference.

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
        logger.warning("Stripe object carried an unparseable Eulen user id")
        return None


def _plan_from_metadata(payload: dict[str, Any]) -> tuple[Tier, BillingInterval] | None:
    obj = _object(payload)
    metadata = obj.get("metadata")
    if not isinstance(metadata, dict):
        return None
    try:
        return (
            Tier(metadata[METADATA_TIER]),
            BillingInterval(metadata[METADATA_INTERVAL]),
        )
    except (KeyError, ValueError):
        return None


def _plan_from_subscription(
    gateway: StripeGateway, payload: dict[str, Any]
) -> tuple[Tier, BillingInterval] | None:
    """Which plan a `customer.subscription.*` event is about.

    Resolved from the **price id on the subscription's first item**, matched against the
    configured catalogue. Not from the product name and not from the amount: the price id
    is the only identifier that is stable across a price change, and matching on an
    amount would silently reclassify every subscriber the day a price moves.
    """
    obj = _object(payload)
    items = obj.get("items")
    data = items.get("data") if isinstance(items, dict) else None
    if not isinstance(data, list) or not data:
        return None
    first = data[0]
    price = first.get("price") if isinstance(first, dict) else None
    price_id = price.get("id") if isinstance(price, dict) else None
    if not isinstance(price_id, str):
        return None
    for reference in gateway.catalogue:
        if reference.price_id == price_id:
            return reference.tier, reference.interval
    logger.info("Subscription references a price this deployment does not configure")
    return None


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
    except IntegrityError:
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


class EventProcessor:
    """Applies one verified Stripe event to entitlement state.

    Holds the gateway because resolving a plan needs the configured catalogue and an
    overage grant needs the price Stripe actually charged. It holds no session: the
    caller owns the transaction, so the plan change, its `entitlement_snapshots` row and
    its Track A outbox event commit together or not at all (§19.5, §23.3).
    """

    def __init__(self, gateway: StripeGateway, rate: OverageRate, movements: Movements) -> None:
        self._gateway = gateway
        self._rate = rate
        self._movements = movements

    async def apply(self, session: AsyncSession, event: StripeEvent) -> None:
        """Act on one event. Unknown types are a no-op, never an error (§19.2)."""
        if event.event_type not in HANDLED_EVENT_TYPES:
            logger.info(
                "Stripe event stored and acknowledged without action",
                extra={"stripe_event_type": event.event_type},
            )
            return

        payload = event.payload
        at = _instant(payload.get("created")) or datetime.now(UTC)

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
        elif event.event_type in (SUBSCRIPTION_CREATED, SUBSCRIPTION_UPDATED):
            await self._subscription_changed(session, payload, at)
        elif event.event_type == SUBSCRIPTION_DELETED:
            await self._subscription_deleted(session, payload, at)
        elif event.event_type == INVOICE_PAID:
            await self._invoice_paid(session, payload, at)
        elif event.event_type == INVOICE_PAYMENT_FAILED:
            await self._invoice_failed(session, payload, at)

    async def _checkout_completed(
        self, session: AsyncSession, payload: dict[str, Any], at: datetime
    ) -> None:
        """A student finished paying — for a plan, or for overage credits (§18.7, §19.2).

        A subscription checkout is deliberately **not** where the plan transition
        happens: Stripe sends `customer.subscription.created` for that, and acting on
        both would write the transition twice from two events that can arrive in either
        order. What this handler does for a subscription is carry the customer id back,
        so the portal is reachable even before the subscription event lands.
        """
        obj = _object(payload)
        user_id = _user_id(payload)
        if user_id is None:
            logger.warning("Checkout completed with no Eulen user id; ignoring")
            return

        metadata = obj.get("metadata")
        purpose = metadata.get(METADATA_PURPOSE) if isinstance(metadata, dict) else None
        customer_id = obj.get("customer") if isinstance(obj.get("customer"), str) else None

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

        plan = _plan_from_metadata(payload)
        if plan is None:
            logger.info("Checkout completed without a recognisable plan; awaiting subscription")
            return
        tier, interval = plan
        await transition(
            session,
            user_id,
            tier=tier,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=at,
            billing_interval=interval,
            stripe_customer_id=customer_id,
            stripe_subscription_id=(
                obj.get("subscription") if isinstance(obj.get("subscription"), str) else None
            ),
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
        await _grant_overage(
            session,
            self._movements,
            user_id=user_id,
            granted=granted,
            checkout_session_id=session_id,
            payment_intent_id=payment_intent_id,
            at=at,
        )

    async def _purchase(
        self, session: AsyncSession, payment_intent_id: object
    ) -> OveragePurchase | None:
        """The overage purchase a charge event is about, locked; `None` for any other
        charge — a subscription's, which moves no credits."""
        if not isinstance(payment_intent_id, str):
            return None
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

        Cumulative: Stripe reports the total refunded so far, so the share is recomputed
        from it and only the difference is taken — a second partial refund, or this event
        delivered again, moves nothing twice. Rounded up, in Eulen's favour, and never past
        what the purchase granted less what a dispute already holds.

        The clawback is named for the cumulative level it brings the refund to, not for
        this delivery: `refund:{payment_intent}:{total}`. A partial refund to 30 credits and
        a later one to 50 are two effects and get two rows; the same event twice derives the
        same name and reaches the same row.
        """
        charge = _object(payload)
        purchase = await self._purchase(session, charge.get("payment_intent"))
        if purchase is None:
            return
        amount = charge.get("amount")
        refunded = charge.get("amount_refunded")
        if not isinstance(amount, int) or amount <= 0 or not isinstance(refunded, int):
            logger.warning("A refund carried no amounts; nothing taken back")
            return
        share = _share(purchase.credits_granted, refunded, amount)
        target = min(share, purchase.credits_granted - purchase.credits_disputed)
        taken = target - purchase.credits_refunded
        if taken <= 0:
            return
        purchase.credits_refunded = target
        await self._movements.queue(
            session,
            op_id=f"refund:{purchase.stripe_payment_intent_id}:{target:.6f}",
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

        Named for the cumulative level the hold reaches, like a refund:
        `dispute_hold:{payment_intent}:{held}`. A dispute's amount is fixed, so this is one
        effect per dispute and a redelivery derives its own name again.
        """
        dispute = _object(payload)
        purchase = await self._purchase(session, dispute.get("payment_intent"))
        if purchase is None:
            return
        disputed = dispute.get("amount")
        charge_id = dispute.get("charge")
        if not isinstance(disputed, int) or not isinstance(charge_id, str):
            logger.warning("A dispute carried no amount or charge; nothing held back")
            return
        charged = await self._gateway.charge_amount_minor(charge_id)
        if charged is None:
            raise ChargeNotSettledError("The disputed charge could not be read; retried.")
        share = _share(purchase.credits_granted, disputed, charged)
        target = min(share, purchase.credits_granted - purchase.credits_refunded)
        held = target - purchase.credits_disputed
        if held <= 0:
            return
        purchase.credits_disputed = target
        await self._movements.queue(
            session,
            op_id=f"dispute_hold:{purchase.stripe_payment_intent_id}:{target:.6f}",
            user_id=purchase.user_id,
            pool=None,
            amount=-held,
            from_overage=True,
            at=at,
            reference=charge_id,
        )
        logger.info(
            "Overage credits held back for a dispute",
            extra={"user_id": str(purchase.user_id), "credits_held": str(held)},
        )

    async def _dispute_closed(
        self, session: AsyncSession, payload: dict[str, Any], at: datetime
    ) -> None:
        """Return the held-back credits if Eulen kept the money; otherwise keep them, and
        a lost dispute ends the account's overage purchases (§18.7).

        Either outcome is one fact and takes one name, `dispute_close:{payment_intent}`:
        a dispute closes once, and a redelivery of the close reaches that row rather than
        moving the balance again. A loss still records a zero movement, because the close
        was processed and the mirror has to say so.
        """
        dispute = _object(payload)
        purchase = await self._purchase(session, dispute.get("payment_intent"))
        if purchase is None:
            return
        status = dispute.get("status")
        if status in DISPUTE_RETURNED:
            returned = purchase.credits_disputed
            if returned <= 0:
                return
            purchase.credits_disputed = Decimal(0)
            await self._movements.queue(
                session,
                op_id=f"dispute_close:{purchase.stripe_payment_intent_id}",
                user_id=purchase.user_id,
                pool=None,
                amount=returned,
                from_overage=True,
                at=at,
            )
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
                op_id=f"dispute_close:{purchase.stripe_payment_intent_id}",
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
        self, session: AsyncSession, payload: dict[str, Any], at: datetime
    ) -> None:
        """A subscription was created or changed — the canonical plan transition.

        The reason recorded distinguishes an upgrade from a downgrade by comparing the
        new tier against the one already on file, which is what makes the audit trail
        readable later (§19.5). A status that is not entitled is recorded as a payment
        failure or a downgrade rather than as an "update", because §19.5's whole point
        is that those two produce the same graceful pause and the record has to say
        which it was.
        """
        obj = _object(payload)
        user_id = _user_id(payload)
        if user_id is None:
            logger.warning("Subscription event carried no Eulen user id; ignoring")
            return

        plan = _plan_from_subscription(self._gateway, payload)
        if plan is None:
            return
        tier, interval = plan

        customer = obj.get("customer")
        subscription_id = obj.get("id")
        raw_status = obj.get("status")
        status = _STRIPE_STATUS.get(raw_status) if isinstance(raw_status, str) else None
        if status is None:
            logger.warning(
                "Subscription carried an unmapped status; treating it as paused",
                extra={"stripe_subscription_status": str(raw_status)},
            )
            status = SubscriptionStatus.PAUSED

        current = await resolve(session, user_id)
        if status is SubscriptionStatus.PAUSED:
            reason = TransitionReason.CANCELLED
        elif status is SubscriptionStatus.PAST_DUE:
            reason = TransitionReason.PAYMENT_FAILED
        elif tier.rank > current.tier.rank:
            reason = TransitionReason.UPGRADE
        elif tier.rank < current.tier.rank:
            reason = TransitionReason.DOWNGRADE
        else:
            reason = TransitionReason.RENEWAL

        await transition(
            session,
            user_id,
            tier=tier,
            status=status,
            reason=reason,
            at=at,
            billing_interval=interval,
            stripe_customer_id=customer if isinstance(customer, str) else None,
            stripe_subscription_id=subscription_id if isinstance(subscription_id, str) else None,
            current_period_end=_instant(obj.get("current_period_end")),
        )

    async def _subscription_deleted(
        self, session: AsyncSession, payload: dict[str, Any], at: datetime
    ) -> None:
        """A subscription ended — §19.5's pause, keeping the tier.

        The tier is **not** reset to Idle. `pause` keeps it and moves only the status,
        which is what makes a resume exact: the row still says which plan the student
        had, so re-activating restores it rather than reconstructing it (§32.58).
        """
        user_id = _user_id(payload)
        if user_id is None:
            logger.warning("Subscription deletion carried no Eulen user id; ignoring")
            return
        await pause(session, user_id, reason=TransitionReason.CANCELLED, at=at)

    async def _invoice_paid(
        self, session: AsyncSession, payload: dict[str, Any], at: datetime
    ) -> None:
        """A renewal succeeded. Restores an account that was `past_due`.

        Recorded rather than assumed: a student whose retried card finally cleared has
        transitioned back to active, and an audit trail that showed the failure but not
        the recovery would misrepresent the account.
        """
        user_id = _user_id(payload)
        if user_id is None:
            return
        current = await resolve(session, user_id)
        if current.tier is Tier.IDLE:
            return
        await transition(
            session,
            user_id,
            tier=current.tier,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.RENEWAL,
            at=at,
            current_period_end=_instant(_object(payload).get("period_end")),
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
        user_id = _user_id(payload)
        if user_id is None:
            return
        current = await resolve(session, user_id)
        if current.tier is Tier.IDLE:
            return
        await transition(
            session,
            user_id,
            tier=current.tier,
            status=SubscriptionStatus.PAST_DUE,
            reason=TransitionReason.PAYMENT_FAILED,
            at=at,
        )
