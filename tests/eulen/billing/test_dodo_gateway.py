"""The Dodo Payments boundary (§19.1, §19.3, `billing.dodo_gateway`).

**Dodo Payments is never called**, for `test_stripe_gateway.py`'s reason: the SDK client is
replaced by stubs answering in the SDK's own shapes, and everything this module decides —
what a product's price amounts to, what a payment settled, how a checkout is assembled and
signed, which refusals are final — runs as written. The webhook signature is real: Standard
Webhooks' own library signs what these tests send.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import dodopayments
import httpx
import pytest
from standardwebhooks import Webhook

from config import Environment, load_settings
from eulen.accounts.subscriptions import BillingInterval, Tier
from eulen.billing import dodo_gateway
from eulen.billing.dodo_gateway import METADATA_SIGNATURE, DodoGateway
from eulen.billing.factories import build_gateway
from eulen.billing.gateway import (
    Cadence,
    PriceRef,
    ProcessorNotConfiguredError,
    ProcessorUnavailableError,
    Terms,
    UnsellablePriceError,
    WebhookRejectedError,
)
from eulen.billing.service import SUBSCRIPTION_CREATED
from eulen.billing.stripe_gateway import StripeGateway
from eulen.data.redis import Cache, RedisConnection

WEBHOOK_KEY = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
SECRET = "a-long-random-signing-secret"
USER_ID = "7f0c1f0e-3a55-4f0e-9d0a-2f1f6f3f4a11"


class NoCache:
    """A cache that is never reachable, so a price read here is always a read of the stub
    (`PaymentGateway._terms` loses only the saving)."""

    async def get(self, _key: str) -> None:
        raise ConnectionError

    async def set(self, _key: str, _value: str, **_expiry: object) -> None:
        raise ConnectionError


def gateway(**overrides: object) -> DodoGateway:
    defaults: dict[str, object] = {
        "api_key": None,
        "webhook_key": None,
        "metadata_secrets": (),
        "environment": "test_mode",
        "cache": Cache(cast(RedisConnection, SimpleNamespace(client=NoCache()))),
        "cache_ttl": timedelta(hours=1),
        "prices": (),
        "overage_price_id": None,
        "checkout_success_url": None,
        "checkout_cancel_url": None,
        "portal_return_url": None,
    }
    defaults.update(overrides)
    return DodoGateway(**defaults)  # type: ignore[arg-type]


def refused(status: int, code: str = "SOME_CODE") -> dodopayments.APIStatusError:
    """Dodo answering with an HTTP status, as the SDK raises one."""
    response = httpx.Response(status, request=httpx.Request("POST", "https://test.dodo/x"))
    kinds: dict[int, type[dodopayments.APIStatusError]] = {
        400: dodopayments.BadRequestError,
        404: dodopayments.NotFoundError,
        409: dodopayments.ConflictError,
        410: dodopayments.APIStatusError,
        422: dodopayments.UnprocessableEntityError,
        429: dodopayments.RateLimitError,
        500: dodopayments.InternalServerError,
    }
    return kinds[status]("refused", response=response, body={"code": code, "message": "no"})


def unreachable() -> dodopayments.APIConnectionError:
    return dodopayments.APIConnectionError(request=httpx.Request("POST", "https://test.dodo/x"))


class Stub:
    """One SDK resource method: answers from a queue, the last answer repeating, and keeps
    every call it was sent."""

    def __init__(self, *answers: object) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


def configured(**stubs: Stub) -> DodoGateway:
    """A gateway that can do everything, with the SDK client replaced by `stubs`, each named
    for the SDK call it stands in for."""
    built = gateway(
        api_key="dodo_test_unreachable",
        webhook_key=WEBHOOK_KEY,
        metadata_secrets=(SECRET,),
        checkout_success_url="https://app.eulen.ai/billing/done",
        checkout_cancel_url="https://app.eulen.ai/billing/cancelled",
        portal_return_url="https://app.eulen.ai/settings/billing",
    )
    nothing = Stub(unreachable())
    built._client = cast(
        dodopayments.AsyncDodoPayments,
        SimpleNamespace(
            products=SimpleNamespace(retrieve=stubs.get("product", nothing)),
            payments=SimpleNamespace(retrieve=stubs.get("payment", nothing)),
            checkout_sessions=SimpleNamespace(create=stubs.get("checkout", nothing)),
            customers=SimpleNamespace(
                customer_portal=SimpleNamespace(create=stubs.get("portal", nothing))
            ),
            subscriptions=SimpleNamespace(
                list=stubs.get("listed", nothing),
                update=stubs.get("update", nothing),
                retrieve=stubs.get("subscription", nothing),
            ),
        ),
    )
    return built


# ------------------------------------------------- configuration is not availability ---


def test_an_unconfigured_gateway_says_so_rather_than_raising() -> None:
    built = gateway()

    assert built.is_configured is False
    assert built.can_verify_webhooks is False
    assert built.can_checkout is False
    assert built.can_open_portal is False


async def test_an_unconfigured_gateway_opens_nothing_and_says_none_only_through_dodo() -> None:
    built = gateway()

    assert (
        await built.checkout_session(
            price_id="pdt_x",
            mode="subscription",
            client_reference_id=USER_ID,
            customer_id=None,
            customer_email=None,
            metadata={},
        )
        is None
    )
    assert await built.portal_session("cus_x") is None
    with pytest.raises(ProcessorNotConfiguredError):
        await built.live_subscriptions("cus_x")
    with pytest.raises(ProcessorNotConfiguredError):
        await built.end_at_period_end("sub_x", idempotency_key="k")
    with pytest.raises(ProcessorNotConfiguredError):
        built.verify_webhook(b"{}", {})


def test_a_checkout_needs_a_secret_to_sign_the_account_with() -> None:
    """A checkout whose metadata is not signed would be paid for and then acted on by nothing
    (`dodo_events`), so without the secret none is opened."""
    urls = {
        "api_key": "dodo_test_unreachable",
        "checkout_success_url": "https://app.eulen.ai/done",
        "checkout_cancel_url": "https://app.eulen.ai/cancelled",
    }

    assert gateway(**urls).can_checkout is False
    assert gateway(**urls, metadata_secrets=(SECRET,)).can_checkout is True


def test_dodo_saves_no_card_so_it_offers_no_fallback() -> None:
    """§19.6's fallback charges a card saved without a purchase (§32.101), which Dodo Payments
    does not have. `None` is what makes the consent route refuse and a seat that ends pause."""
    assert configured().saved_cards is None


def test_the_processor_in_use_is_chosen_by_one_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """`BILLING_PROVIDER` alone decides (§19.1): both processors' variables stay set, and the
    one named is built from its own."""
    monkeypatch.setenv("STRIPE_PRICE_PLUS_MONTH", "price_plus_month")
    monkeypatch.setenv("DODO_PRODUCT_PLUS_MONTH", "pdt_plus_month")
    monkeypatch.setenv("DODO_PRODUCT_OVERAGE_CREDITS", "pdt_overage")

    stripe_settings = load_settings(Environment.TEST)
    by_default = build_gateway(stripe_settings, RedisConnection(stripe_settings))
    monkeypatch.setenv("BILLING_PROVIDER", "dodo")
    dodo_settings = load_settings(Environment.TEST)
    switched = build_gateway(dodo_settings, RedisConnection(dodo_settings))

    assert isinstance(by_default, StripeGateway)
    assert [reference.price_id for reference in by_default.catalogue] == ["price_plus_month"]
    assert isinstance(switched, DodoGateway)
    assert switched.catalogue == (
        PriceRef(
            tier=Tier.PLUS,
            interval=BillingInterval.MONTH,
            price_id="pdt_plus_month",
            amount_usd=Decimal("9.00"),
        ),
    )
    assert switched.overage_price_id == "pdt_overage"
    assert (by_default.WEBHOOK_PATH, switched.WEBHOOK_PATH) == (
        "/webhooks/stripe",
        "/webhooks/dodo",
    )


# ------------------------------------------------------------------ the signature ---


def test_only_metadata_eulen_signed_is_its_own() -> None:
    """The signature covers the purpose and the account, so neither can be changed and the
    pair cannot be typed into a product's public payment link."""
    built = gateway(metadata_secrets=(SECRET,))
    metadata = {"eulen_user_id": USER_ID, "eulen_purpose": "subscription"}
    signed = {**metadata, METADATA_SIGNATURE: dodo_gateway._signature(SECRET, metadata)}

    assert built.wrote(signed) is True
    assert built.wrote(metadata) is False
    assert built.wrote({**signed, "eulen_user_id": str(uuid.uuid4())}) is False
    assert built.wrote({**signed, "eulen_purpose": "overage"}) is False
    assert built.wrote({**signed, METADATA_SIGNATURE: 7}) is False
    assert gateway().wrote(signed) is False


def test_a_replaced_secret_still_verifies_what_it_signed() -> None:
    """A subscription carries its signature for as long as it lives, so the secret before
    stays listed while anything signed with it still renews: the first signs, every one
    verifies."""
    metadata = {"eulen_user_id": USER_ID, "eulen_purpose": "subscription"}
    old = {**metadata, METADATA_SIGNATURE: dodo_gateway._signature("the-old-secret", metadata)}

    assert gateway(metadata_secrets=(SECRET, "the-old-secret")).wrote(old) is True
    assert gateway(metadata_secrets=(SECRET,)).wrote(old) is False


# ----------------------------------------------------------------------- webhooks ---


def delivery(sent: dict[str, Any], *, at: datetime | None = None) -> tuple[bytes, dict[str, str]]:
    """A delivery as Dodo signs one: Standard Webhooks' three headers over the raw body."""
    payload = json.dumps(sent).encode()
    stamp = at or datetime.now(UTC)
    headers = {
        "webhook-id": "msg_2KWPBgLlAfxdpx2AI54pPJ85f4W",
        "webhook-timestamp": str(int(stamp.timestamp())),
        "webhook-signature": Webhook(WEBHOOK_KEY).sign(
            "msg_2KWPBgLlAfxdpx2AI54pPJ85f4W", stamp, payload.decode()
        ),
    }
    return payload, headers


def activation() -> dict[str, Any]:
    metadata = {"eulen_user_id": USER_ID, "eulen_purpose": "subscription"}
    return {
        "business_id": "bus_1",
        "type": "subscription.active",
        "timestamp": "2026-12-31T10:00:05Z",
        "data": {
            "payload_type": "Subscription",
            "subscription_id": "sub_1",
            "product_id": "pdt_plus_month",
            "status": "active",
            "customer": {"customer_id": "cus_1", "email": "s@example.edu.jo"},
            "metadata": {**metadata, METADATA_SIGNATURE: dodo_gateway._signature(SECRET, metadata)},
            "next_billing_date": "2027-01-31T10:00:00Z",
            "cancel_at_next_billing_date": False,
        },
    }


def test_a_verified_delivery_is_the_event_to_store() -> None:
    """The id is the delivery's `webhook-id`, the type and the object are Stripe's words for
    it, and the metadata it carries is checked against Eulen's own signature on the way."""
    built = configured()
    payload, headers = delivery(activation())

    event = built.verify_webhook(payload, headers)

    assert event.event_id == "msg_2KWPBgLlAfxdpx2AI54pPJ85f4W"
    assert event.event_type == SUBSCRIPTION_CREATED
    assert event.envelope["id"] == event.event_id
    assert event.envelope["data"]["object"]["id"] == "sub_1"
    assert event.envelope["dodo"] == json.loads(payload)


def test_a_delivery_naming_an_account_eulen_did_not_sign_is_stored_without_action() -> None:
    built = configured()
    sent = activation()
    sent["data"]["metadata"]["eulen_user_id"] = str(uuid.uuid4())
    payload, headers = delivery(sent)

    event = built.verify_webhook(payload, headers)

    assert event.event_type == "dodo.subscription.active"
    assert "metadata" not in event.envelope["data"]["object"]


def test_a_forged_stale_or_unsigned_delivery_is_rejected() -> None:
    """One error for each (§19.2): none of them came from Dodo as sent, and the route answers
    `400` without saying which it was."""
    built = configured()
    payload, headers = delivery(activation())

    with pytest.raises(WebhookRejectedError):
        built.verify_webhook(payload + b" ", headers)
    with pytest.raises(WebhookRejectedError):
        built.verify_webhook(payload, {**headers, "webhook-signature": "v1,AAAA"})
    with pytest.raises(WebhookRejectedError):
        built.verify_webhook(payload, {})
    stale = delivery(activation(), at=datetime.now(UTC) - timedelta(minutes=6))
    with pytest.raises(WebhookRejectedError):
        built.verify_webhook(*stale)


def test_a_signed_body_that_is_not_an_event_is_rejected() -> None:
    payload = b"[]"
    stamp = datetime.now(UTC)
    headers = {
        "webhook-id": "msg_1",
        "webhook-timestamp": str(int(stamp.timestamp())),
        "webhook-signature": Webhook(WEBHOOK_KEY).sign("msg_1", stamp, payload.decode()),
    }

    with pytest.raises(WebhookRejectedError):
        configured().verify_webhook(payload, headers)


# ------------------------------------------------------------------------- prices ---


def product(price: SimpleNamespace, *, pricing_mode: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(price=price, pricing_mode=pricing_mode)


def recurring(**changes: Any) -> SimpleNamespace:
    """A recurring price as the SDK returns one: by default $9.00 a month, renewing until the
    customer cancels (Dodo's recommended twenty-year period)."""
    fields: dict[str, Any] = {
        "type": "recurring_price",
        "price": 900,
        "currency": "USD",
        "payment_frequency_count": 1,
        "payment_frequency_interval": "Month",
        "subscription_period_count": 20,
        "subscription_period_interval": "Year",
        "discount": 0,
        "discount_bps": None,
        "purchasing_power_parity": False,
        "trial_period_days": 0,
    }
    fields.update(changes)
    return SimpleNamespace(**fields)


def one_time(**changes: Any) -> SimpleNamespace:
    fields: dict[str, Any] = {"type": "one_time_price", "price": 500, "currency": "USD"}
    fields.update(changes)
    return SimpleNamespace(**fields)


async def test_a_monthly_product_is_read_as_its_plans_terms() -> None:
    """A Dodo product carries its one price, so a product id stands where a price id does.
    The amount is Dodo's, in minor units."""
    built = configured(product=Stub(product(recurring())))

    assert await built._read_terms("pdt_plus_month") == Terms(
        amount_usd=Decimal("9.00"), currency="USD", active=True, cadence=Cadence.MONTH
    )


@pytest.mark.parametrize(
    ("price", "cadence"),
    [
        (recurring(payment_frequency_interval="Year"), Cadence.YEAR),
        (recurring(payment_frequency_count=3), Cadence.OTHER),
        (recurring(payment_frequency_interval="Week"), Cadence.OTHER),
        (one_time(), Cadence.ONE_TIME),
        (
            SimpleNamespace(type="usage_based_price", fixed_price=900, currency="USD"),
            Cadence.OTHER,
        ),
    ],
)
async def test_how_a_product_bills_is_once_monthly_yearly_or_nothing_eulen_sells(
    price: SimpleNamespace, cadence: Cadence
) -> None:
    terms = await configured(product=Stub(product(price)))._read_terms("pdt_x")

    assert terms is not None
    assert terms.cadence is cadence
    assert terms.problems == ()


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        (product(recurring(discount_bps=1250)), "discounts its own price"),
        (product(recurring(discount=10)), "discounts its own price"),
        (product(recurring(purchasing_power_parity=True)), "charges less by country"),
        (
            product(recurring(subscription_period_count=1, subscription_period_interval="Month")),
            "ends after one payment",
        ),
        (product(recurring(trial_period_days=14)), "starts with a trial"),
        (product(recurring(), pricing_mode="by_country"), "prices by country or currency"),
    ],
)
async def test_a_product_that_would_not_charge_the_configured_plan_is_never_sold(
    answer: SimpleNamespace, problem: str
) -> None:
    """§32.107: a plan is sold only at the amount its windows were sized from, for as long as
    the student pays. A product that discounts itself, prices by country, or — its
    subscription period being one billing cycle — expires after its first payment is none of
    that, whatever its sticker price says — and neither is one with a trial, which starts the
    plan before anything is charged."""
    reference = PriceRef(
        tier=Tier.PLUS,
        interval=BillingInterval.MONTH,
        price_id=f"pdt_{uuid.uuid4().hex}",
        amount_usd=Decimal("9.00"),
    )
    built = configured(product=Stub(answer))

    with pytest.raises(UnsellablePriceError) as refusal:
        await built.sellable_price(reference)

    assert refusal.value.problems == (problem,)


async def test_a_product_billed_as_its_plan_is_sold() -> None:
    reference = PriceRef(
        tier=Tier.PLUS,
        interval=BillingInterval.MONTH,
        price_id=f"pdt_{uuid.uuid4().hex}",
        amount_usd=Decimal("9.00"),
    )
    built = configured(product=Stub(product(recurring())))

    price = await built.sellable_price(reference)

    assert price is not None
    assert price.amount_usd == Decimal("9.00")
    assert price.daily_equivalent_usd == Decimal("0.30")


async def test_overage_is_sold_only_as_a_one_off_dollar_product() -> None:
    selling = configured(product=Stub(product(one_time())))
    selling._overage_price_id = "pdt_overage"
    monthly = configured(product=Stub(product(recurring())))
    monthly._overage_price_id = "pdt_overage"

    assert await selling.can_sell_overage() is True
    assert await monthly.can_sell_overage() is False


@pytest.mark.parametrize("status", [404, 410])
async def test_a_product_dodo_will_not_return_is_no_price(status: int) -> None:
    """A product has no archived state to read. `410` is Dodo's answer for what is "already
    deleted or archived" and `404` for what does not exist; its documentation does not say which
    an archived product's read gets, if either (§32.165). Whichever it is, no price is shown
    rather than one invented (§32.44)."""
    built = configured(product=Stub(refused(status)))

    assert await built._read_terms("pdt_gone") is None


# ------------------------------------------------------------------ what was paid ---


def paid(**changes: Any) -> SimpleNamespace:
    """A payment as the SDK returns one: $12.00 charged, of which $2.00 is tax Dodo keeps and
    $0.95 its fee."""
    fields: dict[str, Any] = {
        "payment_id": "pay_1",
        "total_amount": 1200,
        "currency": "USD",
        "settlement_amount": 1200,
        "settlement_currency": "USD",
        "settlement_tax": 200,
        "settlement_fee": 95,
        "refunds": [],
    }
    fields.update(changes)
    return SimpleNamespace(**fields)


async def test_what_reached_eulen_is_the_settlement_less_tax_and_fee() -> None:
    """Dodo is the merchant of record: it keeps the tax it collected as well as its fee, so the
    grant is sized from what is left of the settled amount (§18.7)."""
    built = configured(payment=Stub(paid()))

    settled = await built.settled_charge("pay_1")

    assert settled is not None
    assert settled.charge_id == "pay_1"
    assert settled.net_ratio == Decimal(905) / Decimal(1200)


@pytest.mark.parametrize(
    "answer",
    [paid(settlement_fee=None), paid(settlement_amount=0), unreachable(), refused(500)],
)
async def test_a_payment_whose_fee_is_not_posted_yet_grants_nothing_yet(answer: object) -> None:
    """Dodo posts the fee after the payment succeeds — when its processor settles it, on some
    pricing. Until then the share is not known, and the grant is retried rather than made at a
    guessed fee."""
    assert await configured(payment=Stub(answer)).settled_charge("pay_1") is None


async def test_a_payments_amount_is_read_for_a_partial_dispute() -> None:
    assert await configured(payment=Stub(paid())).charge_amount_minor("pay_1", "USD") == 1200
    with pytest.raises(ProcessorUnavailableError):
        await configured(payment=Stub(unreachable())).charge_amount_minor("pay_1", "USD")


@pytest.mark.parametrize(
    ("currency", "amount"),
    [("EUR", 1100), ("eur", 1100), ("USD", 1200), ("GBP", None), (None, None)],
)
async def test_a_disputed_payments_amount_is_the_one_in_the_disputes_currency(
    currency: str | None, amount: int | None
) -> None:
    """A payment made in another currency has two amounts, and a disputed share is a ratio of
    two amounts in one currency: the dispute's. In neither, there is no share to work out, and
    asking again would not find one."""
    built = configured(payment=Stub(paid(total_amount=1100, currency="EUR")))

    assert await built.charge_amount_minor("pay_1", currency) == amount


def refund(amount: int | None, *, status: str = "succeeded", currency: str | None = "USD") -> Any:
    return SimpleNamespace(amount=amount, status=status, currency=currency)


async def test_a_refund_is_the_total_refunded_so_far_of_what_settled() -> None:
    """Cumulative (§18.7): a second partial refund reports both. Only refunds that succeeded
    count, and a refund naming no currency is in the settlement currency."""
    answer = paid(
        refunds=[
            refund(300),
            refund(100, currency=None),
            refund(500, status="pending"),
            refund(500, status="failed"),
        ]
    )
    built = configured(payment=Stub(answer))

    assert await built.refund_totals({"id": "pay_1", "payment_intent": "pay_1"}) == (1200, 400)


async def test_refunds_stated_in_the_customers_currency_are_measured_against_what_they_paid() -> (
    None
):
    answer = paid(total_amount=1100, currency="EUR", refunds=[refund(550, currency="EUR")])

    assert await configured(payment=Stub(answer)).refund_totals({"id": "pay_1"}) == (1100, 550)


async def test_refunds_that_cannot_be_added_up_take_nothing_back() -> None:
    mixed = paid(currency="EUR", refunds=[refund(100, currency="EUR"), refund(100)])
    elsewhere = paid(refunds=[refund(100, currency="GBP")])

    assert await configured(payment=Stub(mixed)).refund_totals({"id": "pay_1"}) is None
    assert await configured(payment=Stub(elsewhere)).refund_totals({"id": "pay_1"}) is None
    assert await configured().refund_totals({"payment_intent": "pay_1"}) is None


@pytest.mark.parametrize("answer", [unreachable(), refused(500), paid(refunds=[])])
async def test_a_refund_dodo_cannot_show_yet_is_asked_about_again(answer: object) -> None:
    """The event says a refund succeeded. A payment that cannot be read, or lists no refund
    yet, is retried — never recorded as nothing refunded."""
    with pytest.raises(ProcessorUnavailableError):
        await configured(payment=Stub(answer)).refund_totals({"id": "pay_1"})


# ------------------------------------------------------------------ what it opens ---


async def open_checkout(built: DodoGateway, **changes: Any) -> str | None:
    arguments: dict[str, Any] = {
        "price_id": "pdt_plus_month",
        "mode": "subscription",
        "client_reference_id": USER_ID,
        "customer_id": None,
        "customer_email": "student@example.edu.jo",
        "metadata": {"eulen_user_id": USER_ID, "eulen_purpose": "subscription"},
    }
    arguments.update(changes)
    return await built.checkout_session(**arguments)


async def test_a_checkout_names_the_product_the_urls_and_the_signed_account() -> None:
    """The account travels in the metadata, signed, because Dodo copies a session's metadata
    onto the payment and the subscription it creates — where every later webhook reads it.
    Discount codes are off: a plan is sold at the amount its windows were sized from."""
    checkout = Stub(SimpleNamespace(checkout_url="https://checkout.dodo.test/cks_1"))
    built = configured(checkout=checkout)

    url = await open_checkout(built, idempotency_key="idem-1")

    assert url == "https://checkout.dodo.test/cks_1"
    ((_, sent),) = checkout.calls
    assert sent["product_cart"] == [{"product_id": "pdt_plus_month", "quantity": 1}]
    assert sent["return_url"] == "https://app.eulen.ai/billing/done"
    assert sent["cancel_url"] == "https://app.eulen.ai/billing/cancelled"
    assert sent["feature_flags"] == {
        "allow_discount_code": False,
        "always_create_new_customer": True,
    }
    assert sent["customer"] == {"email": "student@example.edu.jo"}
    assert sent["idempotency_key"] == "idem-1"
    assert sent["metadata"]["eulen_user_id"] == USER_ID
    assert built.wrote(sent["metadata"]) is True


async def test_a_customer_is_the_accounts_own_or_a_new_one_never_one_found_by_email() -> None:
    """Left to its default, Dodo attaches a session to an existing customer with the same
    email address — and the customer an event names is the one whose portal the account is
    given, so two accounts with one address would share a billing history. Every session that
    does not name the account's own customer therefore asks for a new one, with an address or
    without."""
    checkout = Stub(SimpleNamespace(checkout_url="https://checkout.dodo.test/cks_1"))
    built = configured(checkout=checkout)

    await open_checkout(built, customer_id="cus_known")
    await open_checkout(built)
    await open_checkout(built, customer_email=None)

    known, by_email, nobody = (sent for _, sent in checkout.calls)
    assert known["customer"] == {"customer_id": "cus_known"}
    assert known["feature_flags"] == {"allow_discount_code": False}
    assert by_email["customer"] == {"email": "student@example.edu.jo"}
    assert by_email["feature_flags"]["always_create_new_customer"] is True
    assert "customer" not in nobody
    assert nobody["feature_flags"]["always_create_new_customer"] is True
    assert nobody["idempotency_key"] is None


@pytest.mark.parametrize("status", [400, 404, 409, 422])
async def test_a_customer_dodo_refuses_checks_out_as_a_new_one(status: int) -> None:
    """The customer on file may be one Stripe created before `BILLING_PROVIDER` changed
    (§19.1). Dodo does not say which refusal is "no such customer", so a request refused with
    a customer attached is tried once more without it — under a key of its own."""
    checkout = Stub(
        refused(status), SimpleNamespace(checkout_url="https://checkout.dodo.test/cks_2")
    )
    built = configured(checkout=checkout)

    url = await open_checkout(built, customer_id="cus_from_stripe", idempotency_key="idem-1")

    assert url == "https://checkout.dodo.test/cks_2"
    first, second = (sent for _, sent in checkout.calls)
    assert first["customer"] == {"customer_id": "cus_from_stripe"}
    assert second["customer"] == {"email": "student@example.edu.jo"}
    assert second["feature_flags"]["always_create_new_customer"] is True
    assert (first["idempotency_key"], second["idempotency_key"]) == (
        "idem-1",
        "idem-1:new-customer",
    )


@pytest.mark.parametrize(
    ("answer", "customer_id", "requests"),
    [
        (refused(422), None, 1),
        (refused(422), "cus_known", 2),
        (refused(500), "cus_known", 1),
        (refused(429), "cus_known", 1),
        (unreachable(), "cus_known", 1),
    ],
)
async def test_a_checkout_dodo_will_not_open_is_an_honest_none(
    answer: Exception, customer_id: str | None, requests: int
) -> None:
    """The route turns this into `503`. Only a refusal of a request that named a customer is
    tried again, and once: an outage, a rate limit or a refusal with nobody attached is not."""
    checkout = Stub(answer)

    assert await open_checkout(configured(checkout=checkout), customer_id=customer_id) is None
    assert len(checkout.calls) == requests


async def test_a_session_with_no_address_to_send_the_student_to_is_none() -> None:
    built = configured(checkout=Stub(SimpleNamespace(checkout_url=None)))

    assert await open_checkout(built) is None


async def test_the_portal_is_opened_whole_for_the_customer() -> None:
    """Dodo has no link to one subscription's cancellation, so asking for it opens the same
    portal, where cancelling is one of the things a person can do."""
    portal = Stub(SimpleNamespace(link="https://customer.dodo.test/session/1"))
    built = configured(portal=portal)

    assert await built.portal_session("cus_1") == "https://customer.dodo.test/session/1"
    assert await built.portal_session("cus_1", cancelling="sub_1") == (
        "https://customer.dodo.test/session/1"
    )
    assert portal.calls == [
        (("cus_1",), {"return_url": "https://app.eulen.ai/settings/billing"}),
        (("cus_1",), {"return_url": "https://app.eulen.ai/settings/billing"}),
    ]


@pytest.mark.parametrize("answer", [refused(404), unreachable()])
async def test_a_portal_dodo_will_not_open_is_an_honest_none(answer: Exception) -> None:
    """A customer Dodo does not know — one the other processor created — included."""
    assert await configured(portal=Stub(answer)).portal_session("cus_from_stripe") is None


# ------------------------------------------------------------------ subscriptions ---


def listed(*statuses: str) -> SimpleNamespace:
    return SimpleNamespace(
        items=[
            SimpleNamespace(subscription_id=f"sub_{index}", status=status)
            for index, status in enumerate(statuses)
        ]
    )


async def test_live_subscriptions_are_every_one_that_can_still_charge() -> None:
    """§19.7. Ended, never started and not yet paid for cannot charge; on hold, paused and past
    due still stand at Dodo and can — and so can a status this code has never heard of."""
    answer = listed(
        "active",
        "cancelled",
        "on_hold",
        "expired",
        "paused",
        "failed",
        "past_due",
        "pending",
        "new",
    )
    asked = Stub(answer)

    live = await configured(listed=asked).live_subscriptions("cus_1")

    assert live == ("sub_0", "sub_2", "sub_4", "sub_6", "sub_8")
    assert asked.calls == [((), {"customer_id": "cus_1", "page_size": dodo_gateway.LISTED})]


async def test_a_customer_dodo_does_not_have_has_no_subscriptions() -> None:
    assert await configured(listed=Stub(refused(404))).live_subscriptions("cus_x") == ()
    assert await configured(listed=Stub(listed())).live_subscriptions("cus_x") == ()


@pytest.mark.parametrize(
    "answer", [unreachable(), refused(500), listed(*["active"] * dodo_gateway.LISTED)]
)
async def test_none_is_only_ever_said_by_dodo(answer: object) -> None:
    """Unreachable, refusing, or holding a full page this code does not read past: each is "it
    cannot say", never "no subscriptions"."""
    with pytest.raises(ProcessorUnavailableError):
        await configured(listed=Stub(answer)).live_subscriptions("cus_1")


async def test_a_subscription_is_set_to_cancel_at_its_next_billing_date() -> None:
    update = Stub(SimpleNamespace())

    assert await configured(update=update).end_at_period_end("sub_1", idempotency_key="k1") is True
    assert update.calls == [
        (("sub_1",), {"cancel_at_next_billing_date": True, "idempotency_key": "k1"})
    ]


@pytest.mark.parametrize(
    ("refusal", "status", "ended"),
    [
        (refused(404), "active", True),
        (refused(422), "cancelled", True),
        (refused(409), "expired", True),
        (refused(400), "failed", True),
        (refused(422), "active", False),
        (refused(400), "on_hold", False),
        (refused(500), "cancelled", False),
        (refused(429), "cancelled", False),
        (unreachable(), "cancelled", False),
    ],
)
async def test_only_a_subscription_that_is_gone_or_over_has_nothing_left_to_end(
    refusal: Exception, status: str, ended: bool
) -> None:
    """A subscription Dodo does not have, or one it refuses to change because it is already
    over, is done. Any other refusal leaves a subscription still charging its student, and an
    outage says nothing about it either way: the caller's sweep asks again."""
    built = configured(update=Stub(refusal), subscription=Stub(SimpleNamespace(status=status)))

    assert await built.end_at_period_end("sub_1", idempotency_key="k1") is ended


async def test_a_refusal_dodo_cannot_explain_is_not_taken_for_an_ended_plan() -> None:
    built = configured(update=Stub(refused(422)), subscription=Stub(unreachable()))

    assert await built.end_at_period_end("sub_1", idempotency_key="k1") is False
