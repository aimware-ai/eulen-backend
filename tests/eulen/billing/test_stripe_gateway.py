"""The processor boundary: prices, daily equivalents, and honest unavailability
(§19.1, §19.3, §32.44).

**Stripe is never called.** The gateway is built with no secret key, which is exactly
the state a fresh checkout and a CI run are in — and the assertions are that it says so
rather than raising an SDK error out of a route. Real signature verification is exercised
in `test_webhook.py`, against real payloads.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import pytest
import stripe

from config import Environment, load_settings
from eulen.accounts.subscriptions import BillingInterval, Tier
from eulen.billing.factories import build_overage_rate, build_stripe_gateway
from eulen.billing.service import OverageRate
from eulen.billing.stripe_gateway import Price, PriceRef, StripeGateway, StripeNotConfiguredError
from eulen.data.redis import Cache, RedisConnection


def gateway(**overrides: object) -> StripeGateway:
    defaults: dict[str, object] = {
        "secret_key": None,
        "webhook_secret": None,
        "cache": Cache(RedisConnection(load_settings(Environment.TEST))),
        "cache_ttl": timedelta(hours=1),
        "prices": (),
        "overage_price_id": None,
        "checkout_success_url": None,
        "checkout_cancel_url": None,
        "portal_return_url": None,
    }
    defaults.update(overrides)
    return StripeGateway(**defaults)  # type: ignore[arg-type]


# ------------------------------------------------------- the daily equivalent ---


def test_a_monthly_price_is_restated_per_day_over_thirty_days() -> None:
    """§19.3 and `EULEN_UX_BLUEPRINT.md` §10.1: an honest unit conversion beneath the
    sticker price, not a discount framing.

    Thirty days rather than 365/12, because the number is read by a person deciding
    whether ten dollars a month is worth it, and 30 is the month a person means.
    """
    price = Price(
        price_id="price_mach_month",
        tier=Tier.MACH,
        interval=BillingInterval.MONTH,
        amount_usd=Decimal("10.00"),
        currency="USD",
    )
    assert price.daily_equivalent_usd == Decimal("0.33")


def test_an_annual_price_is_restated_over_a_year() -> None:
    price = Price(
        price_id="price_escape_year",
        tier=Tier.ESCAPE,
        interval=BillingInterval.YEAR,
        amount_usd=Decimal("288.00"),
        currency="USD",
    )
    assert price.daily_equivalent_usd == Decimal("0.79")


def test_the_daily_equivalent_never_rounds_down_into_a_cheaper_claim() -> None:
    """Half-up, so the figure a student is shown is never rounded down into a claim that
    the plan costs less than it does. $30/30 days is exactly a dollar; $30.15 is not, and
    must not present as one."""
    price = Price(
        price_id="price_escape_month",
        tier=Tier.ESCAPE,
        interval=BillingInterval.MONTH,
        amount_usd=Decimal("30.15"),
        currency="USD",
    )
    assert price.daily_equivalent_usd == Decimal("1.01")


# ---------------------------------------------------------------- availability ---


def test_an_unconfigured_gateway_says_so_rather_than_raising() -> None:
    """§32.44: configuration is not availability. Routes check this and refuse honestly
    before an SDK error can reach a student."""
    unconfigured = gateway()
    assert unconfigured.is_configured is False
    assert unconfigured.can_verify_webhooks is False
    assert unconfigured.can_checkout is False
    assert unconfigured.can_open_portal is False


def test_the_two_stripe_secrets_are_checked_separately() -> None:
    """They are different failures: without an API key the backend cannot *call* Stripe,
    and without a signing secret it cannot *trust* what Stripe calls it with. §19.2 makes
    the second an unauthenticated write to entitlement state, which is the more dangerous
    absence."""
    verify_only = gateway(webhook_secret="whsec_x")
    assert verify_only.is_configured is False
    assert verify_only.can_verify_webhooks is True


def test_checkout_needs_both_return_urls() -> None:
    """A client-supplied return URL is an open redirect wearing a checkout flow's
    clothes, so they are server configuration — and a half-configured deployment must
    refuse rather than send a student to `None`."""
    half = gateway(secret_key="sk_test_x", checkout_success_url="https://eulen.ai/done")
    assert half.can_checkout is False

    whole = gateway(
        secret_key="sk_test_x",
        checkout_success_url="https://eulen.ai/done",
        checkout_cancel_url="https://eulen.ai/cancelled",
    )
    assert whole.can_checkout is True


async def test_an_unconfigured_gateway_opens_no_session() -> None:
    unconfigured = gateway()
    assert (
        await unconfigured.checkout_session(
            price_id="price_x",
            mode="subscription",
            client_reference_id="user",
            customer_id=None,
            customer_email=None,
            metadata={},
        )
        is None
    )
    assert await unconfigured.portal_session("cus_x") is None


def test_verifying_a_webhook_without_a_secret_refuses() -> None:
    """Accepting unverified writes to entitlement state would be worse than being
    unavailable (§19.2, §21.1)."""
    with pytest.raises(StripeNotConfiguredError):
        gateway().construct_event(b"{}", "t=1,v1=deadbeef")


# ------------------------------------------------------------- the catalogue ---


def test_only_configured_prices_appear_in_the_catalogue() -> None:
    """A deployment that has created only monthly prices advertises only monthly, and one
    with no Stripe at all advertises nothing — the honest state rather than an error."""
    settings = load_settings(Environment.TEST).model_copy(
        update={
            "stripe_price_mach_month": "price_mm",
            "stripe_price_escape_year": "price_ey",
        }
    )
    built = build_stripe_gateway(settings, RedisConnection(settings))

    assert set(built.catalogue) == {
        PriceRef(tier=Tier.MACH, interval=BillingInterval.MONTH, price_id="price_mm"),
        PriceRef(tier=Tier.ESCAPE, interval=BillingInterval.YEAR, price_id="price_ey"),
    }
    assert built.price_ref_for(Tier.MACH, BillingInterval.MONTH) is not None
    assert built.price_ref_for(Tier.MACH, BillingInterval.YEAR) is None


def test_idle_has_no_price() -> None:
    """Idle is free, so there is nothing to configure and nothing to sell. A price id for
    it would be a checkout that charges zero, which is a confusing way to say "you
    already have this"."""
    settings = load_settings(Environment.TEST).model_copy(
        update={
            "stripe_price_mach_month": "price_mm",
            "stripe_price_mach_year": "price_my",
            "stripe_price_escape_month": "price_em",
            "stripe_price_escape_year": "price_ey",
        }
    )
    built = build_stripe_gateway(settings, RedisConnection(settings))

    assert all(reference.tier is not Tier.IDLE for reference in built.catalogue)
    for interval in BillingInterval:
        assert built.price_ref_for(Tier.IDLE, interval) is None


# ------------------------------------------------------------- the overage rate ---


def test_the_overage_rate_is_the_credits_value_at_the_decided_markup() -> None:
    """§18.7: 1.4x the credit's fixed dollar value. A price written down separately would be
    a number that can disagree with the two it is the product of."""
    from config import Environment, load_settings
    from eulen.accounts.pricing.units import CREDIT_USD

    settings = load_settings(Environment.TEST)

    rate = build_overage_rate(settings)

    assert rate.credit_cost_usd == CREDIT_USD
    assert rate.multiplier == Decimal(str(settings.overage_price_multiplier))
    assert rate.price_per_credit_usd == Decimal("0.0014")


@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        ("5.00", "3571.428571"),
        ("2.00", "1428.571428"),
        ("10.00", "7142.857142"),
    ],
)
def test_a_purchase_buys_credits_at_that_rate(amount: str, expected: str) -> None:
    """The pack size is whatever price exists in Stripe, divided by the decided rate.

    Nothing in this backend holds a "credits per pack" constant that could drift out of
    agreement with what a student actually paid — changing the pack is a Stripe dashboard
    edit rather than a deploy (§18.7, §19.2).
    """
    rate = OverageRate(credit_cost_usd=Decimal("0.001"), multiplier=Decimal("1.4"))
    assert rate.credits_for(Decimal(amount)) == Decimal(expected)


def test_credits_are_rounded_down() -> None:
    """A grant that rounded up would hand out credits nobody paid for. Rounding down at
    the sixth decimal place costs a student less than a millionth of one message."""
    rate = OverageRate(credit_cost_usd=Decimal("1"), multiplier=Decimal("3"))
    assert rate.credits_for(Decimal("1")) == Decimal("0.333333")


# ------------------------------------------ the four calls that cross the wire ---
#
# §29.3 exercises Stripe against recorded fixtures rather than a live sandbox: a test that
# could reach the processor is a test that can charge someone. The stubs below stand in
# for the SDK client and record what was sent, so what is asserted is the part the
# processor cannot tell us — the parameters this backend composes, the rounding it applies
# to what comes back, and that a Stripe failure becomes an honest `None` rather than an
# exception surfacing in a route.


def unreachable() -> stripe.StripeError:
    """A transport failure, as the SDK raises one.

    The SDK's exception constructors carry no annotations, so the one narrowing lives
    here rather than at each of the four call sites.
    """
    return stripe.APIConnectionError("unreachable")  # type: ignore[no-untyped-call]


class StubPrices:
    """`client.v1.prices`, answering from a recorded response."""

    def __init__(self, answer: object) -> None:
        self.answer = answer
        self.calls: list[str] = []

    async def retrieve_async(self, price_id: str) -> Any:
        self.calls.append(price_id)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class StubSessions:
    """`client.v1.checkout.sessions` and `client.v1.billing_portal.sessions`."""

    def __init__(
        self,
        url: str | None = "https://stripe.test/session",
        error: Exception | None = None,
    ) -> None:
        self.url = url
        self.error = error
        self.calls: list[tuple[Any, Any]] = []

    async def create_async(self, parameters: Any, options: Any = None) -> Any:
        self.calls.append((parameters, options))
        if self.error is not None:
            raise self.error
        return SimpleNamespace(url=self.url)


def configured(
    redis: RedisConnection,
    *,
    prices: StubPrices | None = None,
    checkout: StubSessions | None = None,
    portal: StubSessions | None = None,
) -> tuple[StripeGateway, StubPrices, StubSessions, StubSessions]:
    """A gateway that can do everything, with the SDK client replaced by the stubs.

    Everything this module decides — the cache, the rounding, the parameter assembly, the
    error handling — runs as written; only the one collaborator that reaches the network
    is replaced.
    """
    price_stub = (
        prices
        if prices is not None
        else StubPrices(SimpleNamespace(unit_amount=9600, currency="usd"))
    )
    checkout_stub = checkout if checkout is not None else StubSessions()
    portal_stub = portal if portal is not None else StubSessions()

    built = gateway(
        secret_key="sk_test_unreachable",
        cache=Cache(redis),
        checkout_success_url="https://eulen.ai/billing/done",
        checkout_cancel_url="https://eulen.ai/billing/cancelled",
        portal_return_url="https://eulen.ai/settings/billing",
    )
    client = SimpleNamespace(
        v1=SimpleNamespace(
            prices=price_stub,
            checkout=SimpleNamespace(sessions=checkout_stub),
            billing_portal=SimpleNamespace(sessions=portal_stub),
        )
    )
    built._client = cast(stripe.StripeClient, client)
    return built, price_stub, checkout_stub, portal_stub


def unique_ref() -> PriceRef:
    """A price id no other run has cached.

    §19.3's cache is keyed on the price id, and the suite's Redis is shared and never
    flushed — so a fixed id would serve a later run the amount an earlier one recorded.
    """
    return PriceRef(
        tier=Tier.MACH,
        interval=BillingInterval.YEAR,
        price_id=f"price_{uuid.uuid4().hex}",
    )


async def test_a_price_is_read_from_stripe_and_restated_in_dollars(
    redis: RedisConnection,
) -> None:
    """§19.3: the amount is Stripe's, in minor units. This backend's part is the
    conversion and the daily equivalent — never a number of its own."""
    built, prices, _, _ = configured(redis)
    reference = unique_ref()

    price = await built.price(reference)

    assert price is not None
    assert price.amount_usd == Decimal("96.00")
    assert price.currency == "USD"
    assert price.daily_equivalent_usd == Decimal("0.26")
    assert prices.calls == [reference.price_id]


async def test_a_second_read_is_served_from_the_cache(redis: RedisConnection) -> None:
    """The pricing view is read far more often than a price changes, so a miss is a
    Stripe read and everything after it is not (§4.4's explicit TTL)."""
    built, prices, _, _ = configured(redis)
    reference = unique_ref()

    first = await built.price(reference)
    second = await built.price(reference)

    assert first == second
    assert prices.calls == [reference.price_id]


async def test_a_stripe_failure_reports_no_price_rather_than_inventing_one(
    redis: RedisConnection,
) -> None:
    """A wrong price shown to a student is worse than no price shown (§32.44)."""
    built, _, _, _ = configured(redis, prices=StubPrices(unreachable()))

    assert await built.price(unique_ref()) is None


async def test_a_price_with_no_amount_cannot_be_presented(redis: RedisConnection) -> None:
    """A metered or tiered price carries no `unit_amount`, and a pricing page cannot
    render one as a sticker figure. Reported as absent rather than as zero."""
    built, _, _, _ = configured(
        redis, prices=StubPrices(SimpleNamespace(unit_amount=None, currency="usd"))
    )

    assert await built.price(unique_ref()) is None


class StubIntents:
    """`client.v1.payment_intents`, answering one recorded intent."""

    def __init__(self, answer: object) -> None:
        self.answer = answer
        self.calls: list[tuple[str, Any]] = []

    async def retrieve_async(self, intent: str, params: Any = None) -> Any:
        self.calls.append((intent, params))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _intent(*, settled: bool = True) -> Any:
    transaction = (
        {"id": "txn_1", "object": "balance_transaction", "amount": 1000, "net": 941, "fee": 59}
        if settled
        else None
    )
    return stripe.PaymentIntent.construct_from(
        {
            "id": "pi_1",
            "object": "payment_intent",
            "latest_charge": {
                "id": "ch_1",
                "object": "charge",
                "amount": 1000,
                "balance_transaction": transaction,
            },
        },
        "sk_test_unreachable",
    )


def _with_intents(built: StripeGateway, intents: StubIntents) -> StripeGateway:
    client = cast(Any, built._client)
    client.v1.payment_intents = intents
    return built


async def test_a_settled_charge_reports_the_share_that_reached_eulen(
    redis: RedisConnection,
) -> None:
    """§18.7: an overage grant is net of Stripe's fee, read from what the charge settled —
    uncached, because a grant is money changing hands."""
    built, _, _, _ = configured(redis)
    intents = StubIntents(_intent())

    settled = await _with_intents(built, intents).settled_charge("pi_1")

    assert settled is not None
    assert settled.charge_id == "ch_1"
    assert settled.net_ratio == Decimal("0.941")
    assert intents.calls == [("pi_1", {"expand": ["latest_charge.balance_transaction"]})]


async def test_an_unsettled_or_unreadable_charge_grants_nothing_yet(
    redis: RedisConnection,
) -> None:
    """No settlement means no fee, and no fee must mean a retried grant rather than a
    guessed one."""
    built, _, _, _ = configured(redis)

    assert (
        await _with_intents(built, StubIntents(_intent(settled=False))).settled_charge("pi_1")
        is None
    )
    assert await _with_intents(built, StubIntents(unreachable())).settled_charge("pi_1") is None


async def test_a_charges_amount_is_read_for_a_partial_dispute(redis: RedisConnection) -> None:
    built, _, _, _ = configured(redis)
    client = cast(Any, built._client)
    client.v1.charges = StubPrices(SimpleNamespace(amount=1000))

    assert await built.charge_amount_minor("ch_1") == 1000

    client.v1.charges = StubPrices(unreachable())
    assert await built.charge_amount_minor("ch_1") is None


async def test_a_checkout_session_carries_the_plan_and_the_servers_return_urls(
    redis: RedisConnection,
) -> None:
    """The return URLs are server configuration, never client-supplied: a client-supplied
    return URL is an open redirect wearing a checkout flow's clothes."""
    built, _, checkout, _ = configured(redis)

    url = await built.checkout_session(
        price_id="price_mach_year",
        mode="subscription",
        client_reference_id="user-1",
        customer_id=None,
        customer_email="student@example.edu.jo",
        metadata={"eulen_user_id": "user-1"},
    )

    assert url == "https://stripe.test/session"
    parameters, _ = checkout.calls[0]
    assert parameters["mode"] == "subscription"
    assert parameters["line_items"] == [{"price": "price_mach_year", "quantity": 1}]
    assert parameters["success_url"] == "https://eulen.ai/billing/done"
    assert parameters["cancel_url"] == "https://eulen.ai/billing/cancelled"
    assert parameters["client_reference_id"] == "user-1"


async def test_a_subscription_session_copies_the_metadata_onto_the_subscription(
    redis: RedisConnection,
) -> None:
    """Session metadata does **not** propagate to the subscription Stripe creates from
    it, and the subscription is what every later `customer.subscription.*` event carries.

    Without this the webhook that moves a student's plan would arrive with no way to say
    whose plan it is — and matching on an email address is not an option, because
    `users.email` is deliberately not unique (§4.2).
    """
    built, _, checkout, _ = configured(redis)
    metadata = {"eulen_user_id": "user-1", "eulen_tier": "mach"}

    await built.checkout_session(
        price_id="price_mach_year",
        mode="subscription",
        client_reference_id="user-1",
        customer_id=None,
        customer_email=None,
        metadata=metadata,
    )

    parameters, _ = checkout.calls[0]
    assert parameters["subscription_data"] == {"metadata": metadata}


async def test_a_one_off_payment_carries_no_subscription_data(
    redis: RedisConnection,
) -> None:
    """An overage purchase creates no subscription, so there is nothing to carry metadata
    forward to — and the quantity is adjustable, so two packs are one session (§18.7)."""
    built, _, checkout, _ = configured(redis)

    await built.checkout_session(
        price_id="price_overage",
        mode="payment",
        client_reference_id="user-1",
        customer_id=None,
        customer_email=None,
        metadata={},
        allow_quantity=True,
    )

    parameters, _ = checkout.calls[0]
    assert "subscription_data" not in parameters
    assert parameters["line_items"][0]["adjustable_quantity"] == {"enabled": True, "minimum": 1}


async def test_a_known_customer_is_reused_and_an_unknown_one_is_an_email(
    redis: RedisConnection,
) -> None:
    """A returning student keeps one Stripe customer and one billing history; a new one is
    identified by the address the identity provider asserted."""
    built, _, checkout, _ = configured(redis)

    await built.checkout_session(
        price_id="price_mach_year",
        mode="subscription",
        client_reference_id="user-1",
        customer_id="cus_known",
        customer_email="student@example.edu.jo",
        metadata={},
    )
    await built.checkout_session(
        price_id="price_mach_year",
        mode="subscription",
        client_reference_id="user-2",
        customer_id=None,
        customer_email="new@example.edu.jo",
        metadata={},
    )

    known, _ = checkout.calls[0]
    new = checkout.calls[1][0]
    assert known["customer"] == "cus_known"
    assert "customer_email" not in known
    assert new["customer_email"] == "new@example.edu.jo"
    assert "customer" not in new


async def test_an_idempotency_key_reaches_stripe_as_a_request_option(
    redis: RedisConnection,
) -> None:
    """§26.3's key is passed straight through rather than stored here: Stripe dedupes it
    natively, and a second copy of that bookkeeping would be a second answer to "has this
    already happened" that can disagree with the processor's own."""
    built, _, checkout, _ = configured(redis)

    await built.checkout_session(
        price_id="price_mach_year",
        mode="subscription",
        client_reference_id="user-1",
        customer_id=None,
        customer_email=None,
        metadata={},
        idempotency_key="idem-1",
    )
    await built.checkout_session(
        price_id="price_mach_year",
        mode="subscription",
        client_reference_id="user-1",
        customer_id=None,
        customer_email=None,
        metadata={},
    )

    assert checkout.calls[0][1] == {"idempotency_key": "idem-1"}
    assert checkout.calls[1][1] is None


async def test_a_failed_session_is_an_honest_none(redis: RedisConnection) -> None:
    """The route turns this into `503`. An SDK exception escaping to a student would be a
    five-hundred for a processor problem their request did not cause."""
    built, _, _, _ = configured(redis, checkout=StubSessions(error=unreachable()))

    assert (
        await built.checkout_session(
            price_id="price_mach_year",
            mode="subscription",
            client_reference_id="user-1",
            customer_id=None,
            customer_email=None,
            metadata={},
        )
        is None
    )


async def test_the_portal_names_the_customer_and_the_return_url(
    redis: RedisConnection,
) -> None:
    """Every change a student makes in the portal arrives back as a webhook, which is what
    keeps Stripe the single source of truth rather than one of two (§19.2)."""
    built, _, _, portal = configured(redis)

    url = await built.portal_session("cus_known")

    assert url == "https://stripe.test/session"
    parameters, _ = portal.calls[0]
    assert parameters == {
        "customer": "cus_known",
        "return_url": "https://eulen.ai/settings/billing",
    }


async def test_a_failed_portal_session_is_an_honest_none(redis: RedisConnection) -> None:
    built, _, _, _ = configured(redis, portal=StubSessions(error=unreachable()))

    assert await built.portal_session("cus_known") is None
