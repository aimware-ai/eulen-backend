"""Dodo Payments' webhooks restated in the stored event vocabulary (§19.2, `billing.dodo_events`).

Pure: a Dodo body goes in and the event `billing.service` will apply comes out. What that
event then does to a plan is `test_webhook.py`'s subject and is the same whoever sent it;
`test_dodo_webhook.py` carries one of these through the route and the processor.
"""

from __future__ import annotations

from typing import Any

import pytest

from eulen.accounts.payment_events import without_person
from eulen.billing import dodo_events
from eulen.billing.service import (
    CHARGE_REFUNDED,
    CHECKOUT_COMPLETED,
    DISPUTE_CLOSED,
    DISPUTE_CREATED,
    HANDLED_EVENT_TYPES,
    SUBSCRIPTION_CREATED,
    SUBSCRIPTION_DELETED,
    SUBSCRIPTION_UPDATED,
)

USER_ID = "7f0c1f0e-3a55-4f0e-9d0a-2f1f6f3f4a11"
SIGNED = {"eulen_user_id": USER_ID, "eulen_purpose": "subscription", "eulen_signature": "s"}


def subscription(status: str = "active", **changes: Any) -> dict[str, Any]:
    """A subscription as Dodo sends one, with the fields the translation reads and some it
    must not carry over."""
    data: dict[str, Any] = {
        "payload_type": "Subscription",
        "subscription_id": "sub_Iuaq622bbmmfOGrVTqdXv",
        "product_id": "pdt_plus_month",
        "status": status,
        "customer": {
            "customer_id": "cus_TV52uJWWXt2yIoBBxpjaa",
            "email": "student@example.edu.jo",
            "name": "A Student",
        },
        "metadata": dict(SIGNED),
        "next_billing_date": "2027-01-31T10:00:00Z",
        "previous_billing_date": "2026-12-31T10:00:00Z",
        "cancel_at_next_billing_date": False,
        "billing": {"country": "JO", "city": "Amman"},
    }
    data.update(changes)
    return data


def body(event_type: str, data: dict[str, Any]) -> dict[str, Any]:
    return {
        "business_id": "bus_H4ekzPSlcg",
        "type": event_type,
        "timestamp": "2026-12-31T10:00:05.123456Z",
        "data": data,
    }


def restated(event_type: str, data: dict[str, Any], *, signed: bool = True) -> dict[str, Any]:
    return dodo_events.envelope("msg_1", body(event_type, data), signed=lambda _: signed)


# ---------------------------------------------------------------- the envelope ---


def test_the_envelope_is_the_stored_shape_with_dodos_body_beside_it() -> None:
    """The delivery's `webhook-id` is the event id — Dodo repeats it on every retry, so the
    primary key refuses a duplicate — the instant is whole unix seconds, as Stripe states one,
    and what Dodo sent is kept under `dodo` (§19.2 asks for the envelope as sent)."""
    sent = body("subscription.active", subscription())

    envelope = dodo_events.envelope("msg_1", sent, signed=lambda _: True)

    assert envelope["id"] == "msg_1"
    assert envelope["type"] == SUBSCRIPTION_CREATED
    assert envelope["created"] == 1798711205
    assert envelope["dodo"] == sent


def test_an_erased_persons_event_keeps_everything_the_processor_reads() -> None:
    """`accounts.payment_events` keeps a listed set of fields and drops the rest. Everything
    this translation writes for a subscription is on that list, so an erased account's event
    still says which plan moved and when — and Dodo's own body, which holds the name, the email
    and the address, is not."""
    envelope = restated("subscription.active", subscription())

    kept = without_person(envelope)

    assert "dodo" not in kept
    assert kept["data"]["object"]["metadata"] == {
        "eulen_user_id": USER_ID,
        "eulen_purpose": "subscription",
    }
    expected = dict(envelope["data"]["object"], metadata=kept["data"]["object"]["metadata"])
    assert kept["data"]["object"] == expected
    assert {key: kept[key] for key in ("id", "type", "created")} == {
        key: envelope[key] for key in ("id", "type", "created")
    }


@pytest.mark.parametrize(
    "sent",
    [
        {"type": "subscription.active"},
        {"type": "subscription.active", "data": "not an object"},
        {"data": subscription()},
        {},
    ],
)
def test_a_body_without_a_type_or_an_object_is_stored_without_action(sent: dict[str, Any]) -> None:
    envelope = dodo_events.envelope("msg_1", sent, signed=lambda _: True)

    assert envelope["type"].startswith(dodo_events.UNTRANSLATED_PREFIX)
    assert envelope["type"] not in HANDLED_EVENT_TYPES
    assert envelope["data"] == {"object": {}}


@pytest.mark.parametrize(
    "event_type",
    [
        "invoice.paid",
        "invoice.payment_failed",
        "payment.failed",
        "payment.processing",
        "refund.failed",
        "dispute.challenged",
        "dispute.expired",
        "dunning.started",
        "customer.created",
    ],
)
def test_an_event_nothing_acts_on_never_takes_a_handled_name(event_type: str) -> None:
    """Dodo names two of its events exactly as Stripe names two of its own — `invoice.paid` and
    `invoice.payment_failed` — and they mean something else. Stored under `dodo.`, none of
    them can reach a handler written for Stripe's."""
    envelope = restated(event_type, {"payload_type": "Invoice", "metadata": dict(SIGNED)})

    assert envelope["type"] == f"dodo.{event_type}"
    assert envelope["type"] not in HANDLED_EVENT_TYPES


# -------------------------------------------------------------- subscriptions ---


def test_an_activation_is_the_subscriptions_creation() -> None:
    """`subscription.active` is the first event of a paid subscription, and the one event that
    may replace the subscription on file. Its product id stands where a price id does, its
    next billing date is the period's end, and the customer is named by id alone."""
    envelope = restated("subscription.active", subscription())

    assert envelope["type"] == SUBSCRIPTION_CREATED
    assert envelope["data"]["object"] == {
        "object": "subscription",
        "id": "sub_Iuaq622bbmmfOGrVTqdXv",
        "customer": "cus_TV52uJWWXt2yIoBBxpjaa",
        "status": "active",
        "metadata": SIGNED,
        "items": {"data": [{"price": {"id": "pdt_plus_month"}, "current_period_end": 1801389600}]},
        "cancel_at_period_end": False,
    }


@pytest.mark.parametrize(
    ("event_type", "status", "stated"),
    [
        ("subscription.renewed", "active", "active"),
        ("subscription.updated", "active", "active"),
        ("subscription.plan_changed", "active", "active"),
        ("subscription.past_due", "past_due", "past_due"),
        ("subscription.on_hold", "on_hold", "unpaid"),
        ("subscription.paused", "paused", "paused"),
        ("subscription.updated", "a_status_dodo_adds_later", "a_status_dodo_adds_later"),
    ],
)
def test_every_other_subscription_event_is_an_update_in_stripes_words(
    event_type: str, status: str, stated: str
) -> None:
    """`on_hold` — renewals stopped, access over — is Stripe's `unpaid`, which §19.5 pauses on.
    `past_due` is Dodo's grace period and stays `past_due`, which keeps a student entitled. A
    status this does not know is passed through, and `billing.service` pauses on one."""
    envelope = restated(event_type, subscription(status))

    assert envelope["type"] == SUBSCRIPTION_UPDATED
    assert envelope["data"]["object"]["status"] == stated


@pytest.mark.parametrize("status", ["cancelled", "expired"])
@pytest.mark.parametrize(
    "event_type", ["subscription.cancelled", "subscription.expired", "subscription.updated"]
)
def test_an_ended_subscription_is_a_deletion_whichever_event_says_so(
    event_type: str, status: str
) -> None:
    """Every Dodo subscription event carries the subscription as it is now, so its status
    decides: one that has ended is a deletion even when the event reporting it is an update."""
    envelope = restated(event_type, subscription(status))

    assert envelope["type"] == SUBSCRIPTION_DELETED
    assert envelope["data"]["object"]["status"] == "canceled"


@pytest.mark.parametrize(
    ("event_type", "status"),
    [("subscription.failed", "failed"), ("subscription.updated", "pending")],
)
def test_a_subscription_never_paid_for_is_stored_without_action(
    event_type: str, status: str
) -> None:
    """A `pending` or `failed` subscription never was a plan. Nothing is noted for it: its
    first paid event is `subscription.active`, which starts it by itself."""
    envelope = restated(event_type, subscription(status))

    assert envelope["type"] == f"dodo.{event_type}"
    assert envelope["data"] == {"object": {}}


def test_a_subscription_set_to_cancel_is_set_to_end_at_its_period_end() -> None:
    envelope = restated("subscription.updated", subscription(cancel_at_next_billing_date=True))

    assert envelope["data"]["object"]["status"] == "active"
    assert envelope["data"]["object"]["cancel_at_period_end"] is True


def test_a_subscription_eulen_did_not_sign_is_stored_without_action() -> None:
    """Every Dodo product has a public payment link that takes metadata from its address, so
    the account a subscription names can be typed by whoever pays. One whose metadata Eulen
    did not sign moves nobody's plan."""
    envelope = restated("subscription.active", subscription(), signed=False)

    assert envelope["type"] == "dodo.subscription.active"
    assert envelope["data"] == {"object": {}}


@pytest.mark.parametrize("purpose", ["overage", "seat_fallback", None])
def test_a_subscription_signed_for_another_purpose_is_stored_without_action(
    purpose: str | None,
) -> None:
    """The signature covers the purpose, and the purpose has to be the event's own. Metadata
    Eulen signed for an overage purchase, typed into a plan's payment link, starts no plan."""
    metadata = {**SIGNED, "eulen_purpose": purpose}

    envelope = restated("subscription.active", subscription(metadata=metadata))

    assert envelope["type"] == "dodo.subscription.active"
    assert envelope["data"] == {"object": {}}


def test_a_subscription_with_no_metadata_is_stored_without_action() -> None:
    envelope = restated("subscription.active", subscription(metadata=None))

    assert envelope["type"] == "dodo.subscription.active"


# ------------------------------------------------------------------- payments ---


def payment(**changes: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "payload_type": "Payment",
        "payment_id": "pay_gr4RizvMOXFJ6xca3y2tU",
        "status": "succeeded",
        "total_amount": 1160,
        "currency": "EUR",
        "settlement_amount": 1200,
        "settlement_currency": "USD",
        "settlement_tax": 200,
        "settlement_fee": None,
        "customer": {"customer_id": "cus_TV52uJWWXt2yIoBBxpjaa", "email": "s@example.edu.jo"},
        "metadata": {"eulen_user_id": USER_ID, "eulen_purpose": "overage", "eulen_signature": "s"},
    }
    data.update(changes)
    return data


def test_a_paid_overage_purchase_is_a_completed_paid_checkout() -> None:
    """§18.7. The payment stands as both the session and its payment, since a Dodo payment is
    what its refunds and disputes name. The amount is what **settled**, in the settlement
    currency, so a purchase paid in euros is granted from the dollars Eulen was credited."""
    envelope = restated("payment.succeeded", payment())

    assert envelope["type"] == CHECKOUT_COMPLETED
    assert envelope["data"]["object"] == {
        "object": "checkout.session",
        "id": "pay_gr4RizvMOXFJ6xca3y2tU",
        "payment_intent": "pay_gr4RizvMOXFJ6xca3y2tU",
        "payment_status": "paid",
        "amount_total": 1200,
        "currency": "USD",
        "metadata": {"eulen_user_id": USER_ID, "eulen_purpose": "overage", "eulen_signature": "s"},
        "customer": "cus_TV52uJWWXt2yIoBBxpjaa",
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"metadata": dict(SIGNED)},
        {"status": "processing"},
    ],
)
def test_any_other_payment_moves_no_credits(changes: dict[str, Any]) -> None:
    """A plan's charge is not an overage purchase — the subscription's own events move the
    plan — and a payment that has not succeeded has paid for nothing."""
    envelope = restated("payment.succeeded", payment(**changes))

    assert envelope["type"] == "dodo.payment.succeeded"


@pytest.mark.parametrize(
    "charged_for",
    [
        {"subscription_id": "sub_1"},
        {"subscription_id": None, "subscription_ids": ["sub_1", "sub_2"]},
    ],
)
def test_a_plans_charge_grants_no_credits_whatever_it_is_signed_as(
    charged_for: dict[str, Any],
) -> None:
    """Credits are bought by a one-off payment. A subscription's charge carrying metadata
    signed for overage — a plan bought through its payment link under it — would otherwise be
    granted its whole price in credits, at every renewal, on top of the plan."""
    envelope = restated("payment.succeeded", payment(**charged_for))

    assert envelope["type"] == "dodo.payment.succeeded"
    assert envelope["data"] == {"object": {}}


def test_an_overage_payment_eulen_did_not_sign_grants_nothing() -> None:
    envelope = restated("payment.succeeded", payment(), signed=False)

    assert envelope["type"] == "dodo.payment.succeeded"
    assert envelope["data"] == {"object": {}}


def test_a_refund_names_the_payment_it_refunds() -> None:
    """The amounts are not here: a Dodo refund event states one refund, and the total so far
    is read from the payment when the event is applied (`DodoGateway.refund_totals`). It needs
    no signature — it names a payment, and only a purchase already on file is acted on."""
    envelope = restated(
        "refund.succeeded",
        {"payload_type": "Refund", "refund_id": "ref_1", "payment_id": "pay_1", "amount": 400},
        signed=False,
    )

    assert envelope["type"] == CHARGE_REFUNDED
    assert envelope["data"]["object"] == {
        "object": "charge",
        "id": "pay_1",
        "payment_intent": "pay_1",
    }


# ------------------------------------------------------------------- disputes ---


def dispute(amount: Any = "400") -> dict[str, Any]:
    return {
        "payload_type": "Dispute",
        "dispute_id": "dp_1",
        "payment_id": "pay_1",
        "amount": amount,
        "currency": "USD",
        "dispute_status": "dispute_opened",
    }


@pytest.mark.parametrize(("sent", "held"), [("400", 400), (400, 400), ("0", 0)])
def test_an_opened_dispute_states_its_amount_in_minor_units(sent: Any, held: int) -> None:
    """Dodo's schema types the amount a string and its own tooling sends a number. Written as a
    whole number, either is read as the currency's smallest unit."""
    envelope = restated("dispute.opened", dispute(sent), signed=False)

    assert envelope["type"] == DISPUTE_CREATED
    assert envelope["data"]["object"] == {
        "object": "dispute",
        "id": "dp_1",
        "payment_intent": "pay_1",
        "charge": "pay_1",
        "amount": held,
        "currency": "USD",
    }


@pytest.mark.parametrize("sent", ["4.50", "12.00", "four", "", "-4", -4, None, True, 4.5, "NaN"])
def test_an_amount_that_is_not_whole_minor_units_is_left_out(sent: Any) -> None:
    """Not guessed at — one written with a decimal point is in some other unit, and `"12.00"`
    read as twelve cents would hold a hundredth of the purchase. `billing.service` holds all
    the purchase has left for a dispute with no amount."""
    envelope = restated("dispute.opened", dispute(sent), signed=False)

    assert envelope["data"]["object"]["amount"] is None


@pytest.mark.parametrize(
    ("event_type", "status"),
    [
        ("dispute.won", "won"),
        ("dispute.cancelled", "won"),
        ("dispute.lost", "lost"),
        ("dispute.accepted", "lost"),
    ],
)
def test_a_decided_dispute_closes_with_where_the_money_went(event_type: str, status: str) -> None:
    """Won or withdrawn, the money stayed and the held credits are returned; lost or accepted,
    it went back to the cardholder."""
    envelope = restated(event_type, dispute(), signed=False)

    assert envelope["type"] == DISPUTE_CLOSED
    assert envelope["data"]["object"]["status"] == status
    assert envelope["data"]["object"]["id"] == "dp_1"
    assert envelope["data"]["object"]["payment_intent"] == "pay_1"
