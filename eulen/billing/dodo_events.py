"""Dodo Payments' webhooks, stated in the stored event vocabulary (§19.2, `billing.gateway`).

`billing.service` applies events in the shape Stripe sends them, and that is the shape every
stored event has. A Dodo Payments delivery is restated in it here, once, as it is received, so
the rules that move a plan are the same ones whoever took the payment: one state machine, one
erasure allow-list (`accounts.payment_events`), one set of stored paths
(`EventProcessor._apply_again`). Dodo's own body is kept beside the restated event, under
`dodo`, so the record still holds what was sent.

**What each delivery becomes.** Every Dodo subscription event carries the whole subscription,
so its *status* decides what it is, and its name only whether it starts a plan:

- a subscription that is `cancelled` or `expired` is `customer.subscription.deleted`, whichever
  event reported it;
- `subscription.active` is `customer.subscription.created`. It is the first event of a paid
  subscription — Dodo sends nothing for one that is still `pending` — and the only one that may
  replace the subscription on file. Dodo sends it again when a subscription on hold is paid for,
  and `billing.service` applies that later one as the change it is;
- every other subscription event is `customer.subscription.updated`;
- a subscription that is `pending` or `failed` was never paid for, entitles nothing, and is
  stored without action.

`on_hold` is stated as Stripe's `unpaid` — renewals have stopped and access is over, §19.5's
pause — and `past_due` as `past_due`: Dodo's grace period, during which the customer keeps
access.

A succeeded payment for overage credits is `checkout.session.completed`, paid, with the payment
standing as both the session and its payment: a Dodo payment is the one object a purchase, its
refunds and its disputes all name. Its amount is what **settled**, in the settlement currency,
so the grant is computed in the dollars Eulen was credited whatever currency the buyer paid in.
`refund.succeeded` is `charge.refunded`, and a dispute's opening and its decided outcomes are
`charge.dispute.created` and `charge.dispute.closed`.

**Everything else is stored under `dodo.<type>` and acted on by nothing**, including Dodo's own
`invoice.*` events, whose names are Stripe's and whose meaning is not.

**Every payment, refund, subscription and dispute is stated with its record**: its ids, its
amounts, its dates and its state, in the stored vocabulary's names, whether or not anything acts
on the event. Those are the fields an erased person's event keeps (`accounts.payment_events`),
and Dodo's own body, which names the person, is not kept. So what the law asks to be kept of a
payment outlives the account under Dodo Payments as it does under Stripe. A plan's charge is
stored as `dodo.payment.succeeded` with the payment's record and moves nothing.

**Only what Eulen wrote is acted on.** Every Dodo product has a public payment link that takes
metadata from its address, so the account a payment names is something a buyer can type. The
checkout Eulen opens signs it (`DodoGateway`), and a subscription or payment whose metadata is
not signed is stored without action: nobody can put a plan on, or take one from, an account
that did not buy it here. The signature covers the purpose as well as the account, and the
purpose has to be the event's own: a subscription signed as a subscription, and credits only
for a one-off payment signed as overage. A plan bought through a link under metadata signed
for overage would otherwise start the plan and grant its price in credits as well.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any, Final

from eulen.billing.service import (
    CHARGE_REFUNDED,
    CHECKOUT_COMPLETED,
    DISPUTE_CLOSED,
    DISPUTE_CREATED,
    METADATA_PURPOSE,
    PURPOSE_OVERAGE,
    PURPOSE_SUBSCRIPTION,
    SUBSCRIPTION_CREATED,
    SUBSCRIPTION_DELETED,
    SUBSCRIPTION_UPDATED,
)

logger = logging.getLogger(__name__)

UNTRANSLATED_PREFIX: Final = "dodo."
"""What an event stored without action is typed with, so that none can be mistaken for one of
the handled types — Dodo names two of its own events exactly as Stripe names two of its."""

SUBSCRIPTION_STATUS: Final[dict[str, str]] = {
    "active": "active",
    "past_due": "past_due",
    "on_hold": "unpaid",
    "paused": "paused",
    "cancelled": "canceled",
    "expired": "canceled",
}
"""Dodo's subscription statuses in Stripe's words. One this does not list is passed through as
it is, and `billing.service` pauses on a status it does not know."""

NEVER_STARTED: Final = frozenset({"pending", "failed"})
ENDED: Final = frozenset({"cancelled", "expired"})

DISPUTE_OPENED: Final = "dispute.opened"
DISPUTE_OUTCOME: Final[dict[str, str]] = {
    "dispute.won": "won",
    "dispute.cancelled": "won",
    "dispute.lost": "lost",
    "dispute.accepted": "lost",
}
"""The dispute events that decide where the money went, as the closed status
`billing.service` reads. Won or withdrawn, it stayed with Eulen; lost or accepted, it went back
to the cardholder. `dispute.challenged` decides nothing, and `dispute.expired` is not stated to
decide it either way, so both are stored without action and the held credits stay held."""

Signed = Callable[[Mapping[str, Any]], bool]
"""Whether a metadata mapping is one Eulen wrote (`DodoGateway.wrote`)."""


def envelope(event_id: str, body: Mapping[str, Any], *, signed: Signed) -> dict[str, Any]:
    """The event to store for one verified Dodo Payments delivery.

    `event_id` is the delivery's `webhook-id`, which Dodo repeats on every retry, so the stored
    row's primary key refuses a duplicate as it does Stripe's.
    """
    raw_type = body.get("type")
    data = body.get("data")
    translated = (
        _translate(raw_type, data, signed)
        if isinstance(raw_type, str) and isinstance(data, dict)
        else None
    )
    event_type, obj = translated or (f"{UNTRANSLATED_PREFIX}{raw_type}", {})
    return {
        "id": event_id,
        "type": event_type,
        "created": _epoch(body.get("timestamp")),
        "data": {"object": obj},
        "dodo": dict(body),
    }


def _translate(
    raw_type: str, data: dict[str, Any], signed: Signed
) -> tuple[str, dict[str, Any]] | None:
    if raw_type.startswith("subscription."):
        acted_on = _subscription(raw_type, data) if _written_by_eulen(data, signed) else None
        return acted_on or (f"{UNTRANSLATED_PREFIX}{raw_type}", _subscription_record(data))
    if raw_type.startswith("payment."):
        overage = (
            _overage_payment(data)
            if raw_type == "payment.succeeded" and _written_by_eulen(data, signed)
            else None
        )
        return overage or (f"{UNTRANSLATED_PREFIX}{raw_type}", _payment(data))
    if raw_type.startswith("refund."):
        return _refund(raw_type, data)
    if raw_type.startswith("dispute."):
        return _dispute(raw_type, data)
    return None


def _written_by_eulen(data: dict[str, Any], signed: Signed) -> bool:
    metadata = data.get("metadata")
    if isinstance(metadata, dict) and signed(metadata):
        return True
    logger.warning(
        "A Dodo Payments object does not carry metadata Eulen signed; stored without action",
        extra={"dodo_object": str(data.get("payload_type"))},
    )
    return False


def _subscription(raw_type: str, data: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    raw_status = data.get("status")
    if (
        raw_status in NEVER_STARTED
        or data["metadata"].get(METADATA_PURPOSE) != PURPOSE_SUBSCRIPTION
    ):
        return None
    if raw_status in ENDED:
        event_type = SUBSCRIPTION_DELETED
    elif raw_type == "subscription.active":
        event_type = SUBSCRIPTION_CREATED
    else:
        event_type = SUBSCRIPTION_UPDATED
    return event_type, {**_subscription_record(data), "metadata": data.get("metadata")}


def _subscription_record(data: dict[str, Any]) -> dict[str, Any]:
    """A subscription's record: which one, whose, its product and price, its period and its
    state. Without its metadata, which only a subscription Eulen signed is read by."""
    raw_status = data.get("status")
    return {
        "object": "subscription",
        "id": data.get("subscription_id"),
        "customer": _customer_id(data),
        "status": (
            SUBSCRIPTION_STATUS.get(raw_status, raw_status) if isinstance(raw_status, str) else None
        ),
        "items": {
            "data": [
                {
                    "price": {
                        "id": data.get("product_id"),
                        "unit_amount": _amount(data.get("recurring_pre_tax_amount")),
                    },
                    "quantity": _amount(data.get("quantity")),
                    "current_period_start": _epoch(data.get("previous_billing_date")),
                    "current_period_end": _epoch(data.get("next_billing_date")),
                }
            ]
        },
        "cancel_at_period_end": data.get("cancel_at_next_billing_date") is True,
        "currency": data.get("currency"),
        "start_date": _epoch(data.get("created_at")),
        "canceled_at": _epoch(data.get("cancelled_at")),
    }


def _overage_payment(data: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """A succeeded one-off payment for overage credits (§18.7); `None` for any other payment —
    a plan's charge moves no credits, whatever its metadata says, and the plan's own events
    are what move the plan."""
    metadata = data["metadata"]
    if metadata.get(METADATA_PURPOSE) != PURPOSE_OVERAGE or data.get("status") != "succeeded":
        return None
    if data.get("subscription_id") is not None or data.get("subscription_ids"):
        return None
    # The payment's record but for its state and its subscription: a session's state is
    # `payment_status`, and an overage purchase has no subscription.
    session = _payment(data)
    del session["status"], session["subscription"]
    return CHECKOUT_COMPLETED, {
        **session,
        "object": "checkout.session",
        "payment_status": "paid",
        "metadata": metadata,
    }


def _payment(data: dict[str, Any]) -> dict[str, Any]:
    """A payment's record: which payment, of which subscription and customer, what settled and
    the tax in it, in the settlement currency, when, and its state. The amounts are the ones
    Eulen was credited; what the buyer paid in their own currency is on the invoice Dodo
    Payments issued as the seller."""
    payment_id = data.get("payment_id")
    return {
        "object": "payment",
        "id": payment_id,
        "payment_intent": payment_id,
        "subscription": data.get("subscription_id"),
        "customer": _customer_id(data),
        "amount_total": data.get("settlement_amount"),
        "currency": data.get("settlement_currency"),
        "total_details": {"amount_tax": _amount(data.get("settlement_tax"))},
        "status": data.get("status"),
        "created": _epoch(data.get("created_at")),
    }


def _refund(raw_type: str, data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """A refund's record, and for one that succeeded the charge it refunds.

    The amount here is this refund's and is kept for the record. What is taken back is worked
    out from the total refunded so far, read from the payment when the event is applied
    (`DodoGateway.refund_totals`)."""
    payment_id = data.get("payment_id")
    refund = {
        "object": "refund",
        "id": data.get("refund_id"),
        "payment_intent": payment_id,
        "amount": _amount(data.get("amount")),
        "currency": data.get("currency"),
        "status": data.get("status"),
        "created": _epoch(data.get("created_at")),
    }
    if raw_type != "refund.succeeded":
        return f"{UNTRANSLATED_PREFIX}{raw_type}", refund
    return CHARGE_REFUNDED, {
        "object": "charge",
        "id": payment_id,
        "payment_intent": payment_id,
        "refunds": {"data": [refund]},
    }


def _dispute(raw_type: str, data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    payment_id = data.get("payment_id")
    obj: dict[str, Any] = {
        "object": "dispute",
        "id": data.get("dispute_id"),
        "payment_intent": payment_id,
        "charge": payment_id,
        "amount": _minor_units(data.get("amount")),
        "currency": data.get("currency"),
        "created": _epoch(data.get("created_at")),
    }
    if raw_type == DISPUTE_OPENED:
        return DISPUTE_CREATED, obj
    if raw_type in DISPUTE_OUTCOME:
        obj["status"] = DISPUTE_OUTCOME[raw_type]
        return DISPUTE_CLOSED, obj
    obj["status"] = data.get("dispute_status")
    return f"{UNTRANSLATED_PREFIX}{raw_type}", obj


def _customer_id(data: dict[str, Any]) -> str | None:
    customer = data.get("customer")
    customer_id = customer.get("customer_id") if isinstance(customer, dict) else None
    return customer_id if isinstance(customer_id, str) else None


def _epoch(value: Any) -> int | None:
    """An ISO 8601 instant as whole unix seconds, which is how the stored vocabulary states
    one; `None` for anything else."""
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value)
    except ValueError:
        return None
    if instant.tzinfo is None:
        return None
    return int(instant.timestamp())


def _amount(value: Any) -> int | None:
    """A whole number as Dodo sends an amount or a quantity; `None` for anything else."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _minor_units(value: Any) -> int | None:
    """A dispute's amount as whole minor units, or `None`.

    Dodo's schema types it a string and its own tooling sends a number; its documentation does
    not state the unit. It is read as the currency's smallest unit, as every other amount Dodo
    sends is, and only where it is written as a whole number: one with a decimal point is in
    some other unit, and is left out rather than guessed at. `billing.service` then holds
    everything the purchase has left, which is returned if the dispute is won.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    return int(value) if isinstance(value, str) and value.isascii() and value.isdigit() else None
