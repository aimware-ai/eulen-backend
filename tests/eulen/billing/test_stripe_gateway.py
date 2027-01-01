"""The processor boundary: prices, daily equivalents, and honest unavailability
(§19.1, §19.3, §32.44).

**Stripe is never called.** The gateway is built with no secret key, which is exactly
the state a fresh checkout and a CI run are in — and the assertions are that it says so
rather than raising an SDK error out of a route. Real signature verification is exercised
in `test_webhook.py`, against real payloads.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import pytest
import stripe

from config import Environment, load_settings
from eulen.accounts.subscriptions import PLANS_REUSE, BillingInterval, Tier, plan_price_usd
from eulen.billing import stripe_gateway
from eulen.billing.catalogue import PlanCatalogue
from eulen.billing.factories import build_overage_rate, build_stripe_gateway
from eulen.billing.gateway import (
    Cadence,
    Price,
    PriceRef,
    ProcessorNotConfiguredError,
    ProcessorUnavailableError,
    UnsellablePriceError,
    WebhookRejectedError,
)
from eulen.billing.service import OverageRate
from eulen.billing.stripe_gateway import StripeGateway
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
        price_id="price_plus_month",
        tier=Tier.PLUS,
        interval=BillingInterval.MONTH,
        amount_usd=Decimal("10.00"),
        currency="USD",
        active=True,
        cadence=Cadence.MONTH,
    )
    assert price.daily_equivalent_usd == Decimal("0.33")


def test_an_annual_price_is_restated_over_a_year() -> None:
    price = Price(
        price_id="price_pro_year",
        tier=Tier.MAX,
        interval=BillingInterval.YEAR,
        amount_usd=Decimal("288.00"),
        currency="USD",
        active=True,
        cadence=Cadence.YEAR,
    )
    assert price.daily_equivalent_usd == Decimal("0.79")


def test_the_daily_equivalent_never_rounds_down_into_a_cheaper_claim() -> None:
    """Half-up, so the figure a student is shown is never rounded down into a claim that
    the plan costs less than it does. $30/30 days is exactly a dollar; $30.15 is not, and
    must not present as one."""
    price = Price(
        price_id="price_pro_month",
        tier=Tier.MAX,
        interval=BillingInterval.MONTH,
        amount_usd=Decimal("30.15"),
        currency="USD",
        active=True,
        cadence=Cadence.MONTH,
    )
    assert price.daily_equivalent_usd == Decimal("1.01")


# ----------------------------------------------------- the monthly equivalent ---


@pytest.mark.parametrize(
    ("tier", "interval", "amount", "monthly"),
    [
        (Tier.PLUS, BillingInterval.YEAR, "89.00", "7.42"),
        (Tier.PRO, BillingInterval.YEAR, "179.00", "14.92"),
        (Tier.MAX, BillingInterval.YEAR, "359.00", "29.92"),
        (Tier.PLUS, BillingInterval.MONTH, "9.00", "9.00"),
        (Tier.PRO, BillingInterval.MONTH, "19.00", "19.00"),
        (Tier.MAX, BillingInterval.MONTH, "39.00", "39.00"),
    ],
)
def test_every_plan_is_restated_per_month(
    tier: Tier, interval: BillingInterval, amount: str, monthly: str
) -> None:
    """§19.3: "about $X a month" is the backend's figure, so no client does money arithmetic.
    A yearly price over twelve months, rounded half-up ($89 is 7.4166… and shows as 7.42); a
    monthly price is itself. Every configured plan price, at both intervals."""
    assert plan_price_usd(load_settings(Environment.TEST), tier, interval) == Decimal(amount)
    price = Price(
        price_id=f"price_{tier}_{interval}",
        tier=tier,
        interval=interval,
        amount_usd=Decimal(amount),
        currency="USD",
        active=True,
        cadence=Cadence.YEAR if interval is BillingInterval.YEAR else Cadence.MONTH,
    )
    assert price.monthly_equivalent_usd == Decimal(monthly)


def test_the_monthly_equivalent_never_rounds_down_into_a_cheaper_claim() -> None:
    """Half-up, as the daily figure is: $100.14 a year is exactly 8.345 a month, which shows as
    8.35 — never the 8.34 that rounding half to even would claim."""
    price = Price(
        price_id="price_plus_year",
        tier=Tier.PLUS,
        interval=BillingInterval.YEAR,
        amount_usd=Decimal("100.14"),
        currency="USD",
        active=True,
        cadence=Cadence.YEAR,
    )
    assert price.monthly_equivalent_usd == Decimal("8.35")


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
    half = gateway(secret_key="sk_test_x", checkout_success_url="https://app.eulen.ai/done")
    assert half.can_checkout is False

    whole = gateway(
        secret_key="sk_test_x",
        checkout_success_url="https://app.eulen.ai/done",
        checkout_cancel_url="https://app.eulen.ai/cancelled",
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
    with pytest.raises(ProcessorNotConfiguredError):
        gateway().construct_event(b"{}", "t=1,v1=deadbeef")


# ------------------------------------------------------------- the catalogue ---


def test_only_configured_prices_appear_in_the_catalogue() -> None:
    """A deployment that has created only monthly prices advertises only monthly, and one
    with no Stripe at all advertises nothing — the honest state rather than an error."""
    settings = load_settings(Environment.TEST).model_copy(
        update={
            "stripe_price_plus_month": "price_mm",
            "stripe_price_max_year": "price_ey",
        }
    )
    built = build_stripe_gateway(settings, RedisConnection(settings))

    assert set(built.catalogue) == {
        PriceRef(
            tier=Tier.PLUS,
            interval=BillingInterval.MONTH,
            price_id="price_mm",
            amount_usd=plan_price_usd(settings, Tier.PLUS, BillingInterval.MONTH),
        ),
        PriceRef(
            tier=Tier.MAX,
            interval=BillingInterval.YEAR,
            price_id="price_ey",
            amount_usd=plan_price_usd(settings, Tier.MAX, BillingInterval.YEAR),
        ),
    }
    assert built.price_ref_for(Tier.PLUS, BillingInterval.MONTH) is not None
    assert built.price_ref_for(Tier.PLUS, BillingInterval.YEAR) is None


def test_idle_has_no_price() -> None:
    """Idle is free, so there is nothing to configure and nothing to sell. A price id for
    it would be a checkout that charges zero, which is a confusing way to say "you
    already have this"."""
    settings = load_settings(Environment.TEST).model_copy(
        update={
            "stripe_price_plus_month": "price_mm",
            "stripe_price_plus_year": "price_my",
            "stripe_price_max_month": "price_em",
            "stripe_price_max_year": "price_ey",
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


def stripe_price(
    *,
    amount_minor: int | None = 9600,
    currency: str = "usd",
    active: bool = True,
    recurring: bool = True,
    interval: str = "year",
    interval_count: int = 1,
    usage_type: str = "licensed",
) -> SimpleNamespace:
    """A price as the SDK returns one, by default a $96.00 licensed yearly price."""
    return SimpleNamespace(
        unit_amount=amount_minor,
        currency=currency,
        active=active,
        type="recurring" if recurring else "one_time",
        recurring=SimpleNamespace(
            interval=interval, interval_count=interval_count, usage_type=usage_type
        )
        if recurring
        else None,
    )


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
    price_stub = prices if prices is not None else StubPrices(stripe_price())
    checkout_stub = checkout if checkout is not None else StubSessions()
    portal_stub = portal if portal is not None else StubSessions()

    built = gateway(
        secret_key="sk_test_unreachable",
        cache=Cache(redis),
        checkout_success_url="https://app.eulen.ai/billing/done",
        checkout_cancel_url="https://app.eulen.ai/billing/cancelled",
        portal_return_url="https://app.eulen.ai/settings/billing",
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


def unique_ref(amount: str = "96.00", interval: BillingInterval = BillingInterval.YEAR) -> PriceRef:
    """A price id no other run has cached, configured at `amount`.

    §19.3's cache is keyed on the price id, and the suite's Redis is shared and never
    flushed — so a fixed id would serve a later run the amount an earlier one recorded.
    """
    return PriceRef(
        tier=Tier.PLUS,
        interval=interval,
        price_id=f"price_{uuid.uuid4().hex}",
        amount_usd=Decimal(amount),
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


async def test_a_price_is_read_from_stripe_while_the_cache_is_unreachable() -> None:
    """The cache only saves asking: losing it loses the saving, not the plans or a checkout."""

    class Unreachable:
        async def get(self, _key: str) -> None:
            raise ConnectionError

        async def set(self, _key: str, _value: str, **_expiry: object) -> None:
            raise ConnectionError

    built, prices, _, _ = configured(cast(RedisConnection, SimpleNamespace(client=Unreachable())))
    reference = unique_ref()

    for _ in range(2):
        price = await built.price(reference)
        assert price is not None
        assert price.amount_usd == Decimal("96.00")
    assert len(prices.calls) == 2


async def test_a_price_with_no_amount_cannot_be_presented(redis: RedisConnection) -> None:
    """A metered or tiered price carries no `unit_amount`, and a pricing page cannot
    render one as a sticker figure. Reported as absent rather than as zero."""
    built, _, _, _ = configured(
        redis, prices=StubPrices(SimpleNamespace(unit_amount=None, currency="usd"))
    )

    assert await built.price(unique_ref()) is None


# ------------------------------------------------- what may be sold (§32.107) ---


async def test_a_price_billed_as_its_plan_is_sold(redis: RedisConnection) -> None:
    built, _, _, _ = configured(redis)
    reference = unique_ref("96.00")

    price = await built.sellable_price(reference)

    assert price is not None
    assert (price.amount_usd, price.currency) == (Decimal("96.00"), "USD")
    assert (price.active, price.cadence) == (True, Cadence.YEAR)


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        (stripe_price(amount_minor=10000), "charges 100.00, not the configured 96.00"),
        (stripe_price(currency="jod"), "charges in JOD, not USD"),
        (stripe_price(interval="month"), "bills month, not once a year"),
        (stripe_price(interval_count=2), "bills other, not once a year"),
        (stripe_price(usage_type="metered"), "bills other, not once a year"),
        (stripe_price(recurring=False), "bills one_time, not once a year"),
        (stripe_price(active=False), "is archived"),
    ],
)
async def test_a_price_stripe_bills_otherwise_is_never_sold(
    redis: RedisConnection, answer: SimpleNamespace, problem: str
) -> None:
    """The windows and the ceiling are sized from the configured price, so a price that
    charges anything else, in any other way, has a cost bound nobody computed."""
    built, _, _, _ = configured(redis, prices=StubPrices(answer))
    reference = unique_ref("96.00")

    with pytest.raises(UnsellablePriceError) as raised:
        await built.sellable_price(reference)

    assert problem in raised.value.problems
    assert raised.value.price_id == reference.price_id


async def test_an_unreadable_price_is_unavailable_not_unsellable(redis: RedisConnection) -> None:
    """Stripe being down is a reason to wait, not a verdict on the price."""
    built, _, _, _ = configured(redis, prices=StubPrices(unreachable()))

    assert await built.sellable_price(unique_ref()) is None


async def test_the_cached_terms_still_decide_the_sale(redis: RedisConnection) -> None:
    """A cache hit answers with what Stripe said, archived and cadence included, so a cached
    price cannot be sold where a fresh read would not be."""
    built, prices, _, _ = configured(redis, prices=StubPrices(stripe_price(active=False)))
    reference = unique_ref("96.00")

    for _ in range(2):
        with pytest.raises(UnsellablePriceError):
            await built.sellable_price(reference)

    assert prices.calls == [reference.price_id]


async def test_the_catalogue_offers_only_what_may_be_sold(redis: RedisConnection) -> None:
    """The pricing view asks the question a checkout asks, so it cannot offer what the
    checkout would refuse."""
    built, _, _, _ = configured(redis, prices=StubPrices(stripe_price(amount_minor=9600)))
    sold, withheld = unique_ref("96.00"), unique_ref("89.00")
    built._prices = (sold, withheld)

    offers = await PlanCatalogue(built).offers()

    assert [(offer.tier, offer.interval, offer.amount_usd) for offer in offers] == [
        (Tier.PLUS, BillingInterval.YEAR, Decimal("96.00"))
    ]


class Clock:
    """A monotonic clock a test moves by hand."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


async def test_the_catalogue_asks_stripe_once_per_interval_however_many_ask(
    redis: RedisConnection,
) -> None:
    """`GET /v1/plans` reads no credential, so its traffic must not become Stripe traffic.

    A failed read is not cached by the gateway, so without the catalogue's reuse every request
    during an outage would be a Stripe call per configured price. Fifty requests arriving at once
    are one read; the next read happens only once `PLANS_REUSE` has passed."""
    built, prices, _, _ = configured(redis, prices=StubPrices(unreachable()))
    reference = unique_ref()
    built._prices = (reference,)
    clock = Clock()
    catalogue = PlanCatalogue(built, clock=clock)

    answers = await asyncio.gather(*(catalogue.offers() for _ in range(50)))

    assert answers == [()] * 50
    assert prices.calls == [reference.price_id]

    clock.now += PLANS_REUSE.total_seconds() - 1
    assert await catalogue.offers() == ()
    assert prices.calls == [reference.price_id]

    clock.now += 1
    assert await catalogue.offers() == ()
    assert prices.calls == [reference.price_id] * 2


async def test_the_catalogue_reuses_a_priced_answer_and_then_reads_it_again(
    redis: RedisConnection,
) -> None:
    """A price is reused for the interval, and the read after it goes through the gateway's
    cache again — so a price change shows within the cache's TTL plus `PLANS_REUSE`."""
    built, prices, _, _ = configured(redis, prices=StubPrices(stripe_price(amount_minor=9600)))
    reference = unique_ref("96.00")
    built._prices = (reference,)
    clock = Clock()
    catalogue = PlanCatalogue(built, clock=clock)
    read_terms = 0
    original = built._terms

    async def counted(price_id: str) -> Any:
        nonlocal read_terms
        read_terms += 1
        return await original(price_id)

    built._terms = counted  # type: ignore[method-assign]

    first = await catalogue.offers()
    again = await catalogue.offers()
    clock.now += PLANS_REUSE.total_seconds()
    later = await catalogue.offers()

    assert [offer.amount_usd for offer in first] == [Decimal("96.00")]
    assert first == again == later
    assert read_terms == 2
    assert prices.calls == [reference.price_id]


@pytest.mark.parametrize(("amount_minor", "offered"), [(8900, 1), (9600, 0)])
async def test_a_plan_priced_differently_in_stripe_is_withheld(
    redis: RedisConnection, amount_minor: int, offered: int
) -> None:
    """Against the configured plan prices themselves (§32.107): Plus is $89 a year."""
    settings = load_settings(Environment.TEST).model_copy(
        update={
            "stripe_secret_key": "sk_test_unreachable",
            "stripe_price_plus_year": f"price_{uuid.uuid4().hex}",
        }
    )
    built = build_stripe_gateway(settings, redis)
    built._client = cast(
        stripe.StripeClient,
        SimpleNamespace(
            v1=SimpleNamespace(prices=StubPrices(stripe_price(amount_minor=amount_minor)))
        ),
    )

    assert plan_price_usd(settings, Tier.PLUS, BillingInterval.YEAR) == Decimal(89)
    assert len(await PlanCatalogue(built).offers()) == offered


@pytest.mark.parametrize(
    ("answer", "sellable"),
    [
        (stripe_price(amount_minor=500, recurring=False), True),
        (stripe_price(amount_minor=500), False),
        (stripe_price(amount_minor=500, recurring=False, currency="eur"), False),
        (stripe_price(amount_minor=500, recurring=False, active=False), False),
        (stripe_price(amount_minor=0, recurring=False), False),
        (unreachable(), False),
    ],
)
async def test_overage_is_sold_only_as_a_one_off_dollar_price(
    redis: RedisConnection, answer: object, sellable: bool
) -> None:
    """A grant is computed in dollars from what was paid, so any amount buys what it paid for
    — but a purchase in another currency would be paid and never granted."""
    built, _, _, _ = configured(redis, prices=StubPrices(answer))
    built._overage_price_id = f"price_{uuid.uuid4().hex}"

    assert await built.can_sell_overage() is sellable


async def test_no_overage_price_sells_no_overage(redis: RedisConnection) -> None:
    built, prices, _, _ = configured(redis)

    assert await built.can_sell_overage() is False
    assert prices.calls == []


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

    assert await built.charge_amount_minor("ch_1", "usd") == 1000

    client.v1.charges = StubPrices(unreachable())
    with pytest.raises(ProcessorUnavailableError):
        await built.charge_amount_minor("ch_1", "usd")


async def test_a_checkout_session_carries_the_plan_and_the_servers_return_urls(
    redis: RedisConnection,
) -> None:
    """The return URLs are server configuration, never client-supplied: a client-supplied
    return URL is an open redirect wearing a checkout flow's clothes."""
    built, _, checkout, _ = configured(redis)

    url = await built.checkout_session(
        price_id="price_plus_year",
        mode="subscription",
        client_reference_id="user-1",
        customer_id=None,
        customer_email="student@example.edu.jo",
        metadata={"eulen_user_id": "user-1"},
    )

    assert url == "https://stripe.test/session"
    parameters, _ = checkout.calls[0]
    assert parameters["mode"] == "subscription"
    assert parameters["line_items"] == [{"price": "price_plus_year", "quantity": 1}]
    assert parameters["success_url"] == "https://app.eulen.ai/billing/done"
    assert parameters["cancel_url"] == "https://app.eulen.ai/billing/cancelled"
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
    metadata = {"eulen_user_id": "user-1", "eulen_tier": "plus"}

    await built.checkout_session(
        price_id="price_plus_year",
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
        price_id="price_plus_year",
        mode="subscription",
        client_reference_id="user-1",
        customer_id="cus_known",
        customer_email="student@example.edu.jo",
        metadata={},
    )
    await built.checkout_session(
        price_id="price_plus_year",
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
        price_id="price_plus_year",
        mode="subscription",
        client_reference_id="user-1",
        customer_id=None,
        customer_email=None,
        metadata={},
        idempotency_key="idem-1",
    )
    await built.checkout_session(
        price_id="price_plus_year",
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
            price_id="price_plus_year",
            mode="subscription",
            client_reference_id="user-1",
            customer_id=None,
            customer_email=None,
            metadata={},
        )
        is None
    )


class ForgetfulSessions(StubSessions):
    """`client.v1.checkout.sessions` at a Stripe that does not know the customer it is given."""

    async def create_async(self, parameters: Any, options: Any = None) -> Any:
        self.calls.append((dict(parameters), options))
        if "customer" in parameters:
            raise stripe.InvalidRequestError(  # type: ignore[no-untyped-call]
                "No such customer", "customer", code="resource_missing"
            )
        return SimpleNamespace(url=self.url)


def offline() -> RedisConnection:
    """A connection nothing here opens: a checkout reads no cache, so these run with no
    Redis at all."""
    return RedisConnection(load_settings(Environment.TEST))


async def test_a_customer_stripe_does_not_know_checks_out_as_a_new_one() -> None:
    """The customer on file may be one the other processor created before `BILLING_PROVIDER`
    changed (§19.1). Stripe refuses it by name, and the student is not left unable to pay: the
    checkout is opened for them as a new customer, under a key of its own — Stripe saved the
    refusal against the first."""
    built, _, checkout, _ = configured(offline(), checkout=ForgetfulSessions())

    url = await built.checkout_session(
        price_id="price_plus_year",
        mode="subscription",
        client_reference_id="user-1",
        customer_id="cus_from_the_other_processor",
        customer_email="student@example.edu.jo",
        metadata={},
        idempotency_key="idem-1",
    )

    assert url == "https://stripe.test/session"
    (first, first_options), (second, second_options) = checkout.calls
    assert first["customer"] == "cus_from_the_other_processor"
    assert "customer" not in second
    assert second["customer_email"] == "student@example.edu.jo"
    assert first_options == {"idempotency_key": "idem-1"}
    assert second_options == {"idempotency_key": "idem-1:new-customer"}


async def test_any_other_refusal_is_not_tried_again() -> None:
    """Only "no such customer" is answered by a second request. A refusal of anything else
    would be refused again, and a card declined is not a reason to open a second session."""
    refusal = stripe.InvalidRequestError(  # type: ignore[no-untyped-call]
        "No such price", "line_items[0][price]", code="resource_missing"
    )
    built, _, checkout, _ = configured(offline(), checkout=StubSessions(error=refusal))

    url = await built.checkout_session(
        price_id="price_gone",
        mode="subscription",
        client_reference_id="user-1",
        customer_id="cus_known",
        customer_email="student@example.edu.jo",
        metadata={},
    )

    assert url is None
    assert len(checkout.calls) == 1


async def test_a_refund_is_sized_from_the_event_itself() -> None:
    """Stripe's `charge.refunded` states the charge and the total refunded so far, so nothing
    is fetched; an object stating neither is no usable amounts (`PaymentGateway.refund_totals`)."""
    built = gateway()

    assert await built.refund_totals({"amount": 1000, "amount_refunded": 400}) == (1000, 400)
    assert await built.refund_totals({"amount": 0, "amount_refunded": 0}) is None
    assert await built.refund_totals({"id": "ch_1"}) is None


def test_a_webhook_with_no_signature_or_a_forged_one_is_rejected() -> None:
    """One error for both (§19.2): neither came from Stripe, and the route answers `400` to
    each without saying which it was."""
    built = gateway(webhook_secret="whsec_test")

    with pytest.raises(WebhookRejectedError):
        built.verify_webhook(b"{}", {})
    with pytest.raises(WebhookRejectedError):
        built.verify_webhook(b"{}", {stripe_gateway.SIGNATURE_HEADER: "t=1,v1=deadbeef"})


def test_only_stripe_saves_a_card() -> None:
    """§19.6's fallback needs a card saved without a purchase (§32.101). Stripe has that, so
    its gateway is its own `SavedCards`."""
    built = gateway()

    assert built.saved_cards is built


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
        "return_url": "https://app.eulen.ai/settings/billing",
    }


async def test_a_cancellation_opens_nothing_else_and_comes_back(redis: RedisConnection) -> None:
    built, _, _, portal = configured(redis)

    await built.portal_session("cus_known", cancelling="sub_theirs")

    back = "https://app.eulen.ai/settings/billing"
    assert portal.calls[0][0] == {
        "customer": "cus_known",
        "return_url": back,
        "flow_data": {
            "type": "subscription_cancel",
            "subscription_cancel": {"subscription": "sub_theirs"},
            "after_completion": {"type": "redirect", "redirect": {"return_url": back}},
        },
    }


async def test_a_failed_portal_session_is_an_honest_none(redis: RedisConnection) -> None:
    built, _, _, _ = configured(redis, portal=StubSessions(error=unreachable()))

    assert await built.portal_session("cus_known") is None


# --------------------------------------------------- a test stand-in's address (G5) ---


async def test_an_api_base_sends_the_gateways_calls_to_that_address() -> None:
    """`STRIPE_API_BASE` is what lets the test stack stand Stripe in at its boundary: every API
    call the gateway makes goes to the configured address instead of Stripe's. Proved against
    a real HTTP server on the loopback interface, answering one call the gateway makes."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    requests: list[tuple[str, str | None]] = []

    class StandIn(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append((self.path, self.headers.get("Authorization")))
            body = json.dumps(
                {
                    "id": "cus_stand_in",
                    "object": "customer",
                    "invoice_settings": {"default_payment_method": "pm_stand_in"},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: Any) -> None:
            """Kept off the test output."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), StandIn)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        built = gateway(
            secret_key="sk_test_stand_in",
            api_base=f"http://127.0.0.1:{server.server_address[1]}",
        )
        method = await built.default_payment_method("cus_stand_in")
    finally:
        server.shutdown()
        server.server_close()

    assert method == "pm_stand_in"
    assert [path for path, _ in requests] == ["/v1/customers/cus_stand_in"]
    assert requests[0][1] == "Bearer sk_test_stand_in"


async def test_a_silent_stripe_is_given_up_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """It takes the connection and never answers. The student asking is told there is no session,
    and is not left waiting for the SDK's own limit."""
    monkeypatch.setattr(stripe_gateway, "ANSWER_SECONDS", 0.05)
    monkeypatch.setattr(stripe, "max_network_retries", 0)
    asked = asyncio.Event()

    async def silent(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        asked.set()
        await writer.wait_closed()

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    try:
        built = gateway(
            secret_key="sk_test_stand_in",
            api_base=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}",
            portal_return_url="https://app.eulen.ai/settings/billing",
        )
        async with asyncio.timeout(10):
            assert await built.portal_session("cus_1") is None
    finally:
        server.close()

    assert asked.is_set()


def test_no_api_base_leaves_stripes_own_address() -> None:
    """Unset, the client is built exactly as before: Stripe's own API address."""
    built = gateway(secret_key="sk_test_unreachable")
    client = cast(Any, built._client)

    assert client._requestor.base_addresses["api"] == stripe.DEFAULT_API_BASE
