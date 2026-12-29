"""The Stripe boundary: signature verification, price reads, and session creation
(§19.1, §19.2, §19.3).

**Stripe is the sole processor and the sole source of truth for money** (§19.1, §19.2).
This module is the only place in the backend that talks to it, which is what makes that
claim checkable rather than aspirational: nothing else imports `stripe`, and nothing
else holds an amount.

**Prices are read from Stripe, and sold only at the configured amount** (§19.3, §32.107).
The backend's part is "exposing prices, intervals and the daily-equivalent as computed
values rather than hardcoded client strings, so a price change never requires a client
release" — so what is shown is Stripe's own figure, on a cached read. But each plan's
windows and its ceiling are sized from the configured plan price (`plan_price_*`), so a
price id is sold only while Stripe bills it as that plan: that amount, in dollars, once per
the plan's interval, and still active (`sellable_price`). A price changed in the Stripe
dashboard is withheld from every pricing surface, checkout and fallback charge until the
configuration says the same — a plan sold at a price nobody sized is a cost bound nobody
computed.

**Configuration is not availability** (§32.44). An unconfigured Stripe makes this
gateway `is_configured is False`, and every billing route refuses honestly rather than
raising a five-hundred out of an SDK. That is the same four-state honesty §10.11 applies
to retrieval, applied to the payment processor.

**The SDK is synchronous by default and is used through its async methods.** Every call
that crosses the network uses `*_async`; `construct_event` does not cross the network at
all — it is an HMAC comparison and a JSON parse — so it stays inline on the request
path, which is exactly where §19.2 requires verification to happen before anything else.
"""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Any, Final, cast

import stripe

from eulen.accounts.subscriptions import BillingInterval, Tier
from eulen.data.redis import BROKER_UNAVAILABLE, Cache

logger = logging.getLogger(__name__)

SIGNATURE_HEADER: Final = "Stripe-Signature"
"""The header `construct_event` verifies. Named here so the route reads the same
constant the verification uses."""

ANSWER_SECONDS: Final = 20.0
"""How long one request waits for Stripe. The SDK's own limit is eighty seconds, and it sends an
unanswered request twice more: a silent Stripe held a student's checkout, or an event's transaction
with their account's lock, for four minutes. A request sent again carries the key of the first, so
one that Stripe did carry out is answered and not repeated."""

PRICE_CACHE_SEGMENT: Final = "stripe_price_terms"
"""Cache key segment for a fetched price's terms — amount, currency, whether it is active,
and how it bills. Named apart from the segment that held amount and currency alone, so no
entry cached in that shape is ever read as this one."""

SALE_CURRENCY: Final = "USD"
"""The currency every plan and purchased credit is priced in (§19.2, §18.7): the plan prices
the windows are sized from are dollars, and an overage grant is computed in them."""

DAYS_PER_MONTH: Final = Decimal(30)
DAYS_PER_YEAR: Final = Decimal(365)
"""Divisors for §19.3's daily-equivalent figure.

A calendar month rather than 365/12, because the number is read by a person deciding
whether ten dollars a month is worth it — "about 33 cents a day" is the honest answer to
that question, and 30 is the month a person means. It is a **unit conversion, not a
discount framing** (`EULEN_UX_BLUEPRINT.md` §10.1), and it is computed rather than
authored so it cannot drift from the price it describes.
"""

MONTHS_PER_YEAR: Final = Decimal(12)
"""The divisor for §19.3's monthly-equivalent figure of a yearly price: the twelve months a
yearly plan pays for."""

_CENTS: Final = Decimal(100)


class StripeNotConfiguredError(RuntimeError):
    """A Stripe operation was attempted with no secret key set.

    Reachable only in `local` and `test`; production narrows `stripe_secret_key` to
    required and exits during settings construction (§30.3). Routes check
    `is_configured` and refuse honestly before reaching this.
    """

    def __init__(self) -> None:
        super().__init__(
            "STRIPE_SECRET_KEY is not set, so there is no processor to reach. Set it in "
            "the environment, or run only the paths that do not need one."
        )


class Cadence(StrEnum):
    """How a Stripe price bills, as far as selling it needs to know."""

    ONE_TIME = "one_time"
    MONTH = "month"
    YEAR = "year"
    OTHER = "other"
    """Every few periods, daily or weekly, or by metered usage: nothing Eulen sells."""


@dataclass(frozen=True, slots=True)
class PriceRef:
    """One configured price id, what plan it stands for, and what it must charge."""

    tier: Tier
    interval: BillingInterval
    price_id: str
    amount_usd: Decimal
    """The configured plan price (`plan_price_*`) — the figure the plan's windows and
    ceiling are sized from (§32.107), and so the only amount this id may be sold at."""


@dataclass(frozen=True, slots=True)
class Price:
    """A price as Stripe reports it, plus §19.3's computed daily and monthly equivalents."""

    price_id: str
    tier: Tier
    interval: BillingInterval
    amount_usd: Decimal
    currency: str
    active: bool
    """Whether Stripe will still sell it: an archived price cannot start a subscription."""

    cadence: Cadence
    """How it bills. A plan price bills once per its plan's interval."""

    @property
    def daily_equivalent_usd(self) -> Decimal:
        """The sticker price restated per day (§19.3, `EULEN_UX_BLUEPRINT.md` §10.1).

        Rounded to the cent and **half-up**, so the figure a student is shown is never
        rounded down into a claim that the plan costs less than it does.
        """
        days = DAYS_PER_MONTH if self.interval is BillingInterval.MONTH else DAYS_PER_YEAR
        return (self.amount_usd / days).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    @property
    def monthly_equivalent_usd(self) -> Decimal:
        """The sticker price restated per month: a yearly price over twelve months, a monthly
        price as itself (§19.3).

        Rounded to the cent and **half-up**, as `daily_equivalent_usd` is, so "about $X a month"
        is never rounded down into a claim that the plan costs less than it does. A unit
        conversion, not a discount.
        """
        months = Decimal(1) if self.interval is BillingInterval.MONTH else MONTHS_PER_YEAR
        return (self.amount_usd / months).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass(frozen=True, slots=True)
class SettledCharge:
    """A settled charge, as far as an overage grant needs one (§18.7)."""

    charge_id: str
    net_ratio: Decimal
    """What reached Eulen after Stripe's fee, as a share of what the buyer paid —
    `net / amount` on the charge's balance transaction. A ratio rather than an amount, so it
    holds whatever currency the account settles in."""


SETUP_CURRENCY: Final = "usd"
"""The currency a card is saved against in Checkout's setup mode, which requires one.

Eulen's plans are priced in US dollars (§19.2), and the fallback charges the
seat's tier at one of them, so a card saved for it is saved for dollars."""


class UnsellablePriceError(RuntimeError):
    """Stripe answered, and its price is not one Eulen may sell (`sellable_price`).

    Not transient, and so never `StripeUnavailableError`: asking again returns the same price
    until someone corrects Stripe or the configuration. Every surface that would sell it
    refuses instead — the pricing view leaves the plan out, a checkout is not opened, and a
    seat's fallback charge is not made (§32.107).
    """

    def __init__(self, price_id: str, problems: tuple[str, ...]) -> None:
        super().__init__(f"Price {price_id} is not sold: {'; '.join(problems)}.")
        self.price_id = price_id
        self.problems = problems


class StripeUnavailableError(RuntimeError):
    """Stripe could not be asked, or did not answer. Transient, and never a refusal: the
    caller retries rather than treating the student as having no card (§32.101)."""


class FallbackOutcome(StrEnum):
    """How Stripe answered one off-session fallback charge (§32.101)."""

    CHARGED = "charged"
    """The subscription exists and its first invoice was paid."""

    REFUSED = "refused"
    """A decline, an authentication the student was not present to give, or a request
    Stripe refused. Final: the seat pauses (founder, 2026-10-22)."""

    UNAVAILABLE = "unavailable"
    """No usable answer — a connection that failed, a rate limit, a concurrent use of the key,
    or Stripe's own error. Retried; `FallbackAttempt.key_spent` says whether under the same
    key or, after a search, a new one."""


@dataclass(frozen=True, slots=True)
class FallbackAttempt:
    """Stripe's answer to one fallback charge, as far as the seat sweep needs it."""

    outcome: FallbackOutcome
    subscription_id: str | None = None
    status: str | None = None
    """Stripe's subscription status, for the plan transition the charge causes."""

    period_end: datetime | None = None
    """The first period's end, read from the subscription's item — where the pinned API
    version reports it."""

    failure: str | None = None
    """Stripe's error class and code, never its message (`SeatFallbackCharge.failure`)."""

    key_spent: bool = False
    """Whether Stripe saved this answer against the idempotency key, so a retry under the same
    key would only be told it again: its own 5xx, or a key it will not accept again. A failed
    connection or a rate limit reaches no saved result and leaves the key usable."""


def _attempt(subscription: stripe.Subscription) -> FallbackAttempt:
    """What a fallback subscription Stripe reports amounts to: charged if it is paid and live,
    refused otherwise — unreachable from a creation under `error_if_incomplete`, and refused
    if it is ever reached, because a subscription nobody has paid for is not a plan carrying
    on. The period end is read from the first item, where the pinned API version reports it."""
    items = subscription.items.data
    period_end = datetime.fromtimestamp(items[0].current_period_end, tz=UTC) if items else None
    if subscription.status not in ("active", "trialing"):
        return FallbackAttempt(
            outcome=FallbackOutcome.REFUSED,
            subscription_id=subscription.id,
            status=subscription.status,
            failure=f"status:{subscription.status}",
        )
    return FallbackAttempt(
        outcome=FallbackOutcome.CHARGED,
        subscription_id=subscription.id,
        status=subscription.status,
        period_end=period_end,
    )


def _code(error: stripe.StripeError) -> str:
    """An error's class and code, for a record that must not carry card details."""
    return f"{type(error).__name__}:{error.code}" if error.code else type(error).__name__


@dataclass(frozen=True, slots=True)
class _Terms:
    """What a Stripe price charges and how, as far as selling it needs to know."""

    amount_usd: Decimal
    currency: str
    active: bool
    cadence: Cadence


def _cadence(fetched: stripe.Price) -> Cadence:
    """How a price bills: once, once a month, once a year — or some way Eulen sells nothing."""
    if fetched.type == "one_time":
        return Cadence.ONE_TIME
    recurring = fetched.recurring
    if (
        recurring is not None
        and recurring.interval in ("month", "year")
        and recurring.interval_count == 1
        and recurring.usage_type == "licensed"
    ):
        return Cadence(recurring.interval)
    return Cadence.OTHER


def _plan_price_problems(price: Price, reference: PriceRef) -> tuple[str, ...]:
    """Every way Stripe's price differs from the plan it is configured as; none if it is it."""
    problems: list[str] = []
    if price.currency != SALE_CURRENCY:
        problems.append(f"charges in {price.currency}, not {SALE_CURRENCY}")
    if price.amount_usd != reference.amount_usd:
        problems.append(f"charges {price.amount_usd}, not the configured {reference.amount_usd}")
    if price.cadence.value != reference.interval.value:
        problems.append(f"bills {price.cadence.value}, not once a {reference.interval.value}")
    if not price.active:
        problems.append("is archived")
    return tuple(problems)


def _overage_price_problems(terms: _Terms) -> tuple[str, ...]:
    """Every way the overage price differs from a one-off dollar charge Stripe will still take."""
    problems: list[str] = []
    if terms.currency != SALE_CURRENCY:
        problems.append(f"charges in {terms.currency}, not {SALE_CURRENCY}")
    if terms.amount_usd <= 0:
        problems.append("charges nothing")
    if terms.cadence is not Cadence.ONE_TIME:
        problems.append(f"bills {terms.cadence.value}, not once")
    if not terms.active:
        problems.append("is archived")
    return tuple(problems)


class StripeGateway:
    """Everything this backend does with Stripe, and nothing more.

    Verify a webhook, read a price, read what a payment settled, open a Checkout session,
    open a billing-portal session — and, for §19.6's personal-card fallback alone, save a
    card, start the one subscription a student consented to, and end it at its period end.

    **Those last two are the only subscription mutations here, and both are narrow by
    decision** (founder, 2026-10-22, §32.101). Every other plan change is the student's own
    action through the portal (§19.2). The fallback creates a subscription only on a live
    consent, only at the consented price, and ends one only when the student's institution
    has renewed the seat it stood in for; the webhook for each still arrives and is recorded
    like any other, so no plan state changes here without Stripe saying so.
    """

    def __init__(
        self,
        *,
        secret_key: str | None,
        webhook_secret: str | None,
        api_base: str | None = None,
        cache: Cache,
        cache_ttl: timedelta,
        prices: tuple[PriceRef, ...],
        overage_price_id: str | None,
        checkout_success_url: str | None,
        checkout_cancel_url: str | None,
        portal_return_url: str | None,
    ) -> None:
        # `api_base` replaces Stripe's own API address for a test stand-in only; production
        # refuses to start with one (`config/production.py`).
        self._client = (
            stripe.StripeClient(
                secret_key,
                base_addresses={"api": api_base} if api_base is not None else None,
                http_client=stripe.HTTPXClient(timeout=ANSWER_SECONDS),
            )
            if secret_key
            else None
        )
        self._webhook_secret = webhook_secret
        self._cache = cache
        self._cache_ttl = cache_ttl
        self._prices = prices
        self._overage_price_id = overage_price_id
        self._checkout_success_url = checkout_success_url
        self._checkout_cancel_url = checkout_cancel_url
        self._portal_return_url = portal_return_url

    @property
    def is_configured(self) -> bool:
        """Whether a secret key was supplied. No I/O, and no claim about reachability."""
        return self._client is not None

    @property
    def can_verify_webhooks(self) -> bool:
        """Whether a signing secret was supplied.

        Separate from `is_configured`, because the two failures are different: without a
        secret key the backend cannot *call* Stripe, and without a signing secret it
        cannot *trust* what Stripe calls it with. §19.2 makes an unverified webhook an
        unauthenticated write to entitlement state, so the second is the more dangerous
        absence and is checked on its own.
        """
        return self._webhook_secret is not None

    @property
    def can_checkout(self) -> bool:
        """Whether a Checkout session can be opened — a key plus both return URLs."""
        return (
            self.is_configured
            and self._checkout_success_url is not None
            and self._checkout_cancel_url is not None
        )

    @property
    def can_open_portal(self) -> bool:
        """Whether a billing-portal session can be opened."""
        return self.is_configured and self._portal_return_url is not None

    @property
    def overage_price_id(self) -> str | None:
        """The configured overage price, or `None` if overage is not for sale here."""
        return self._overage_price_id

    @property
    def catalogue(self) -> tuple[PriceRef, ...]:
        """Every configured plan price. Absent ids are simply not in the tuple, so a
        deployment that has created only monthly prices advertises only monthly."""
        return self._prices

    def _require(self) -> stripe.StripeClient:
        if self._client is None:
            raise StripeNotConfiguredError
        return self._client

    def price_ref_for(self, tier: Tier, interval: BillingInterval) -> PriceRef | None:
        """The configured price for one plan, or `None` if it has no price id."""
        for reference in self._prices:
            if reference.tier is tier and reference.interval is interval:
                return reference
        return None

    def construct_event(self, payload: bytes, signature: str) -> stripe.Event:
        """Verify a webhook and return the event (§19.2).

        **Over the raw request bytes**, never a re-serialization: the signature is
        computed against exactly what Stripe sent, and a body that has been parsed and
        re-encoded can differ in key order or whitespace and fail against a payload that
        was genuinely authentic.

        Raises `stripe.SignatureVerificationError` on a bad signature, which the route
        turns into a `400`. It also raises on a replayed delivery outside the default
        300-second tolerance, which is the intended behaviour: Stripe retries with a
        fresh signature, so a stale one is not a retry.
        """
        if self._webhook_secret is None:
            raise StripeNotConfiguredError
        # `cast` because `stripe.Webhook.construct_event` carries no return annotation
        # in the SDK, and `mypy --strict` reads an unannotated return as `Any` — which
        # is the one thing --strict exists to refuse. The runtime type is `Event`; the
        # cast records that rather than widening every caller.
        return cast(
            stripe.Event,
            stripe.Webhook.construct_event(payload, signature, self._webhook_secret),
        )

    async def price(self, reference: PriceRef) -> Price | None:
        """Read one price from Stripe, through the cache (§19.3).

        Cached because the pricing view is read far more often than a price changes, and
        every cached value carries an explicit TTL (§4.4). A cache miss is a Stripe read;
        a Stripe failure is `None`, and the caller reports the plan as unavailable rather
        than inventing an amount — a wrong price shown to a student is worse than no
        price shown.

        What Stripe says and nothing more: whether Eulen may sell it is `sellable_price`'s
        question, and every sale asks it.
        """
        terms = await self._terms(reference.price_id)
        if terms is None:
            return None
        return Price(
            price_id=reference.price_id,
            tier=reference.tier,
            interval=reference.interval,
            amount_usd=terms.amount_usd,
            currency=terms.currency,
            active=terms.active,
            cadence=terms.cadence,
        )

    async def sellable_price(self, reference: PriceRef) -> Price | None:
        """`price`, provided Stripe bills it as the plan Eulen sized (§32.107).

        The one door every sale of a plan goes through — the pricing view, a checkout, a
        seat's consent wording and its fallback charge — so no surface can sell a price
        another would withhold. Stripe must charge the configured amount (`PriceRef`), in
        dollars, once per the plan's interval, at a price that is still active.

        `None` where Stripe could not be read: `price`'s transient answer, which a caller
        retries or reports as unavailable. Raises `UnsellablePriceError` where Stripe answered
        with anything else — logged at error, because only a person correcting Stripe or the
        configuration ends it.
        """
        price = await self.price(reference)
        if price is None:
            return None
        problems = _plan_price_problems(price, reference)
        if problems:
            logger.error(
                "A Stripe price is not the plan it is configured as; it is not sold",
                extra={
                    "price_id": reference.price_id,
                    "tier": reference.tier.value,
                    "interval": reference.interval.value,
                    "stripe_amount": str(price.amount_usd),
                    "stripe_currency": price.currency,
                    "configured_usd": str(reference.amount_usd),
                    "problems": list(problems),
                },
            )
            raise UnsellablePriceError(reference.price_id, problems)
        return price

    async def can_sell_overage(self) -> bool:
        """Whether purchased credits can be sold right now (§18.7).

        Their price must be active, a one-off charge, in dollars: a grant is computed from
        what the buyer paid at the dollar overage rate, so any amount buys exactly what it
        paid for, and a purchase in another currency would be paid and never granted
        (`UnpriceableOverageError`). `False` where none is configured, Stripe cannot be
        read, or the price is not that — so the checkout is refused rather than taken.
        """
        if self._overage_price_id is None:
            return False
        terms = await self._terms(self._overage_price_id)
        if terms is None:
            return False
        problems = _overage_price_problems(terms)
        if problems:
            logger.error(
                "The Stripe overage price cannot be sold",
                extra={"price_id": self._overage_price_id, "problems": list(problems)},
            )
            return False
        return True

    async def _terms(self, price_id: str) -> _Terms | None:
        """One price's terms as Stripe states them, through the cache (§19.3, §4.4).

        Unreachable, the cache saves nothing: Stripe is asked, and its answer is not kept.
        """
        cached: str | None = None
        with contextlib.suppress(*BROKER_UNAVAILABLE):
            cached = await self._cache.get(PRICE_CACHE_SEGMENT, price_id)
        if cached is not None:
            amount, currency, active, cadence = cached.split("|")
            return _Terms(
                amount_usd=Decimal(amount),
                currency=currency,
                active=active == "1",
                cadence=Cadence(cadence),
            )

        try:
            fetched = await self._require().v1.prices.retrieve_async(price_id)
        except stripe.StripeError as error:
            logger.warning(
                "Price lookup failed",
                extra={"stripe_error": type(error).__name__, "price_id": price_id},
            )
            return None

        amount_minor = fetched.unit_amount
        if amount_minor is None:
            logger.warning(
                "Price has no unit amount and cannot be presented",
                extra={"price_id": price_id},
            )
            return None

        terms = _Terms(
            amount_usd=(Decimal(amount_minor) / _CENTS).quantize(Decimal("0.01")),
            currency=(fetched.currency or "usd").upper(),
            active=bool(fetched.active),
            cadence=_cadence(fetched),
        )
        with contextlib.suppress(*BROKER_UNAVAILABLE):
            await self._cache.set(
                PRICE_CACHE_SEGMENT,
                price_id,
                value=(
                    f"{terms.amount_usd}|{terms.currency}|{'1' if terms.active else '0'}"
                    f"|{terms.cadence.value}"
                ),
                ttl=self._cache_ttl,
            )
        return terms

    async def settled_charge(self, payment_intent_id: str) -> SettledCharge | None:
        """The charge behind a payment and the share of it that reached Eulen (§18.7).

        Read from the charge's balance transaction, uncached: an overage grant is money
        changing hands, and it is computed from what Stripe actually settled. `None` where
        the charge has not settled yet — the balance transaction of an asynchronous method
        can lag the payment — or Stripe could not be read; the grant is retried until it
        has.
        """
        try:
            intent = await self._require().v1.payment_intents.retrieve_async(
                payment_intent_id, {"expand": ["latest_charge.balance_transaction"]}
            )
        except stripe.StripeError as error:
            logger.warning("Payment lookup failed", extra={"stripe_error": type(error).__name__})
            return None
        charge = intent.latest_charge
        if not isinstance(charge, stripe.Charge):
            return None
        transaction = charge.balance_transaction
        if not isinstance(transaction, stripe.BalanceTransaction) or transaction.amount <= 0:
            return None
        return SettledCharge(
            charge_id=charge.id,
            net_ratio=Decimal(transaction.net) / Decimal(transaction.amount),
        )

    async def charge_amount_minor(self, charge_id: str) -> int | None:
        """What a charge was for, in minor units, or `None` where Stripe cannot say.

        Used to size a partial dispute against the purchase it disputes: a dispute reports
        its own amount, not the amount of the charge it is about.
        """
        try:
            charge = await self._require().v1.charges.retrieve_async(charge_id)
        except stripe.StripeError as error:
            logger.warning("Charge lookup failed", extra={"stripe_error": type(error).__name__})
            return None
        return charge.amount if charge.amount > 0 else None

    async def checkout_session(
        self,
        *,
        price_id: str,
        mode: str,
        client_reference_id: str,
        customer_id: str | None,
        customer_email: str | None,
        metadata: dict[str, str],
        allow_quantity: bool = False,
        idempotency_key: str | None = None,
    ) -> str | None:
        """Open a Checkout session and return its URL (§19.2).

        `client_reference_id` carries Eulen's own user id, and `metadata` carries what
        the resulting webhook needs in order to act — the student, what the payment is for,
        and a plan's tier and interval. The webhook must never have to infer
        which student a payment belongs to from an email address.
        """
        if not self.can_checkout:
            return None
        item: dict[str, Any] = {"price": price_id, "quantity": 1}
        if allow_quantity:
            item["adjustable_quantity"] = {"enabled": True, "minimum": 1}

        parameters: dict[str, Any] = {
            "mode": mode,
            "line_items": [item],
            "success_url": self._checkout_success_url,
            "cancel_url": self._checkout_cancel_url,
            "client_reference_id": client_reference_id,
            "metadata": metadata,
        }
        if mode == "subscription":
            # Session metadata does **not** propagate to the subscription Stripe creates
            # from it, and the subscription is what every later `customer.subscription.*`
            # event carries. Without this the webhook that actually moves a student's
            # plan would arrive with no way to say whose plan it is — matching on an
            # email address is not an option, because `users.email` is deliberately not
            # unique (§4.2).
            parameters["subscription_data"] = {"metadata": metadata}
        if customer_id is not None:
            parameters["customer"] = customer_id
        elif customer_email is not None:
            parameters["customer_email"] = customer_email

        try:
            # §26.3 accepts an idempotency key on every mutating, cost-incurring
            # endpoint. It is passed straight through rather than stored here: Stripe
            # dedupes it natively, and a second copy of that bookkeeping in this backend
            # would be a second answer to "has this already happened" that can disagree
            # with the processor's own.
            options = {"idempotency_key": idempotency_key} if idempotency_key else None
            # The SDK types both arguments as TypedDicts. Building them as plain dicts
            # is deliberate — half the keys are conditional — so the cast is where that
            # shape is asserted, once, rather than at four call sites.
            session = await self._require().v1.checkout.sessions.create_async(
                cast(Any, parameters), cast(Any, options)
            )
        except stripe.StripeError as error:
            logger.warning(
                "Checkout session creation failed",
                extra={"stripe_error": type(error).__name__},
            )
            return None
        return session.url

    async def portal_session(
        self, customer_id: str, *, cancelling: str | None = None
    ) -> str | None:
        """Open a billing-portal session and return its URL (§19.2).

        The portal is where a student changes or cancels a plan and manages their card,
        including the standing personal card an institutional student may add (§19.6).
        Every change they make there arrives back as a webhook, which is what keeps
        Stripe the single source of truth rather than one of two.

        `cancelling` names a subscription and opens that subscription's cancellation alone: Stripe
        hides the rest of the portal, and sends the person back here once it is done.
        """
        if not self.can_open_portal:
            return None
        parameters: dict[str, Any] = {
            "customer": customer_id,
            "return_url": self._portal_return_url,
        }
        if cancelling is not None:
            parameters["flow_data"] = {
                "type": "subscription_cancel",
                "subscription_cancel": {"subscription": cancelling},
                "after_completion": {
                    "type": "redirect",
                    "redirect": {"return_url": self._portal_return_url},
                },
            }
        try:
            session = await self._require().v1.billing_portal.sessions.create_async(
                cast(Any, parameters)
            )
        except stripe.StripeError as error:
            logger.warning(
                "Portal session creation failed",
                extra={"stripe_error": type(error).__name__},
            )
            return None
        return session.url

    async def create_customer(
        self, *, email: str | None, metadata: dict[str, str], idempotency_key: str
    ) -> str | None:
        """Create the Stripe customer a student who has never transacted saves a card to.

        Needed by §19.6's standing fallback: a seat holder pays nothing, so they have no
        customer until they choose to keep a card on file. `idempotency_key` is per account,
        so two requests racing to give consent create one customer between them. `None`
        where Stripe could not be reached.
        """
        parameters: dict[str, Any] = {"metadata": metadata}
        if email is not None:
            parameters["email"] = email
        try:
            customer = await self._require().v1.customers.create_async(
                cast(Any, parameters), cast(Any, {"idempotency_key": idempotency_key})
            )
        except stripe.StripeError as error:
            logger.warning("Customer creation failed", extra={"stripe_error": type(error).__name__})
            return None
        return customer.id

    async def setup_session(self, *, customer_id: str, metadata: dict[str, str]) -> str | None:
        """Open Checkout in setup mode, so the student saves a card for later off-session use.

        Setup mode is what makes the fallback charge an honest one (§32.101): the student is
        present, the bank's authentication happens now rather than at a charge they are not
        there for, and the card is saved against their own customer. The completed session's
        webhook makes it the customer's default (`adopt_setup`).
        """
        if not self.can_checkout:
            return None
        parameters: dict[str, Any] = {
            "mode": "setup",
            "currency": SETUP_CURRENCY,
            "customer": customer_id,
            "success_url": self._checkout_success_url,
            "cancel_url": self._checkout_cancel_url,
            "metadata": metadata,
            "setup_intent_data": {"metadata": metadata},
        }
        try:
            session = await self._require().v1.checkout.sessions.create_async(cast(Any, parameters))
        except stripe.StripeError as error:
            logger.warning(
                "Setup session creation failed", extra={"stripe_error": type(error).__name__}
            )
            return None
        return session.url

    async def adopt_setup(self, setup_intent_id: str) -> bool:
        """Make the card a completed setup saved the customer's default for invoices.

        Returns `False` where there is nothing to adopt — a setup that did not succeed, or
        one that saved no card to a customer. Raises `StripeUnavailableError` where Stripe
        could not be read or written, so the webhook that called this is retried.
        """
        client = self._require()
        try:
            intent = await client.v1.setup_intents.retrieve_async(setup_intent_id)
        except stripe.StripeError as error:
            raise StripeUnavailableError(type(error).__name__) from error
        method = intent.payment_method
        method_id = method if isinstance(method, str) else getattr(method, "id", None)
        owner = intent.customer
        customer_id = owner if isinstance(owner, str) else getattr(owner, "id", None)
        if intent.status != "succeeded" or method_id is None or customer_id is None:
            return False
        try:
            await client.v1.customers.update_async(
                customer_id,
                cast(Any, {"invoice_settings": {"default_payment_method": method_id}}),
            )
        except stripe.StripeError as error:
            raise StripeUnavailableError(type(error).__name__) from error
        return True

    async def default_payment_method(self, customer_id: str) -> str | None:
        """The card a customer's invoices are paid with, or `None` if there is none.

        Raises `StripeUnavailableError` where Stripe cannot say, which is a different fact
        from "no card": a student who consented must not be paused because Stripe was down.
        """
        try:
            customer = await self._require().v1.customers.retrieve_async(customer_id)
        except stripe.StripeError as error:
            raise StripeUnavailableError(type(error).__name__) from error
        if getattr(customer, "deleted", False):
            return None
        settings = customer.invoice_settings
        method = settings.default_payment_method if settings is not None else None
        if isinstance(method, str):
            return method
        return getattr(method, "id", None)

    async def start_fallback_subscription(
        self,
        *,
        customer_id: str,
        price_id: str,
        payment_method_id: str,
        metadata: dict[str, str],
        idempotency_key: str,
    ) -> FallbackAttempt:
        """Start §19.6's fallback: the seat's tier, monthly, charged now to the saved card.

        **One attempt, and a decline is final** (founder, 2026-10-22). `off_session` tells
        Stripe and the card network the student is not present; `error_if_incomplete` makes
        a payment that is declined or needs authentication fail the request rather than
        leave an unpaid subscription behind, so `REFUSED` means nothing was created. An
        error that is not an answer — connection, rate limit, Stripe's own — is
        `UNAVAILABLE`, and the caller retries under the same `idempotency_key`, which
        Stripe answers with the first attempt's outcome rather than a second charge.
        """
        parameters: dict[str, Any] = {
            "customer": customer_id,
            "items": [{"price": price_id}],
            "default_payment_method": payment_method_id,
            "off_session": True,
            "payment_behavior": "error_if_incomplete",
            "metadata": metadata,
        }
        try:
            created = await self._require().v1.subscriptions.create_async(
                cast(Any, parameters), cast(Any, {"idempotency_key": idempotency_key})
            )
        except stripe.IdempotencyError as error:
            # The key was used with other parameters — the student's card changed between two
            # attempts — or is in use right now. Not a refusal of the charge, and not something
            # the same key will ever get past: retried under a new key, after a search.
            logger.warning(
                "Seat fallback charge could not use its key", extra={"stripe_error": _code(error)}
            )
            return FallbackAttempt(
                outcome=FallbackOutcome.UNAVAILABLE, failure=_code(error), key_spent=True
            )
        except (stripe.CardError, stripe.InvalidRequestError) as error:
            # A decline and an authentication request arrive as a card error; a request
            # Stripe will not accept — a detached card, a removed price — will not be accepted
            # on a retry either.
            logger.warning("Seat fallback charge refused", extra={"stripe_error": _code(error)})
            return FallbackAttempt(outcome=FallbackOutcome.REFUSED, failure=_code(error))
        except stripe.StripeError as error:
            # Stripe saves its own 5xx against the key and replays it to every retry; nothing
            # else here reached a saved result.
            spent = isinstance(error, stripe.APIError) and (error.http_status or 0) >= 500
            logger.warning(
                "Seat fallback charge could not reach Stripe", extra={"stripe_error": _code(error)}
            )
            return FallbackAttempt(
                outcome=FallbackOutcome.UNAVAILABLE, failure=_code(error), key_spent=spent
            )

        return _attempt(created)

    async def find_fallback_subscription(
        self, *, customer_id: str, metadata_key: str, metadata_value: str
    ) -> FallbackAttempt | None:
        """The subscription an earlier attempt at a fallback charge created, if Stripe has one.

        Asked before an attempt under a new idempotency key (`SeatFallbackCharge.key_generation`):
        a 5xx can hide a success, and a new key would then be a second subscription. Read from
        the customer's own subscriptions — few, and listed consistently the moment one exists —
        matched on the metadata the attempt was sent with. Raises `StripeUnavailableError`
        where Stripe cannot say; "not found" is only ever said by Stripe.
        """
        try:
            listed = await self._require().v1.subscriptions.list_async(
                cast(Any, {"customer": customer_id, "status": "all", "limit": 100})
            )
        except stripe.StripeError as error:
            raise StripeUnavailableError(type(error).__name__) from error
        for subscription in listed.data:
            # `to_dict`, because the SDK's objects are not mappings since v15.
            if subscription.metadata.to_dict().get(metadata_key) == metadata_value:
                return _attempt(subscription)
        return None

    async def live_subscriptions(self, customer_id: str) -> tuple[str, ...]:
        """The customer's subscriptions that are charging, or will charge again, by id (§19.7).

        Asked before staff give an account a free plan: a subscription Stripe still runs that
        this backend's row does not show as in force would keep charging a card beside the free
        plan. **Live** is every status but three. `canceled` and `incomplete_expired` never
        charge again, and `incomplete` is a checkout not yet paid for, which replaces the grant
        if it completes. `past_due`, `unpaid` and `paused` all still stand at Stripe and can
        charge once a payment clears, so they count, as `active` and `trialing` do — and so does
        a status this code has never heard of.

        Listed without a status filter, which is Stripe's "everything not cancelled". A customer
        Stripe no longer has is no subscriptions. Raises `StripeUnavailableError` where Stripe
        cannot say — unreachable, refusing, or holding more subscriptions than one page, which
        no customer of Eulen's has — and `StripeNotConfiguredError` where this deployment has no
        Stripe key: "none" is only ever said by Stripe.
        """
        try:
            listed = await self._require().v1.subscriptions.list_async(
                cast(Any, {"customer": customer_id, "limit": 100})
            )
        except stripe.InvalidRequestError as error:
            if error.code == "resource_missing":
                return ()
            raise StripeUnavailableError(type(error).__name__) from error
        except stripe.StripeError as error:
            raise StripeUnavailableError(type(error).__name__) from error
        if listed.has_more:
            raise StripeUnavailableError("TooManySubscriptions")
        return tuple(
            subscription.id
            for subscription in listed.data
            if subscription.status not in ("canceled", "incomplete", "incomplete_expired")
        )

    async def end_at_period_end(self, subscription_id: str, *, idempotency_key: str) -> bool:
        """Set a subscription to end when its paid period does.

        Three callers: a seat fallback once it has become redundant (§32.101) — a renewal
        outlasting it, another plan or seat covering the student, or their consent withdrawn —
        the plan of an account that was deleted (`billing.departures`), and a card plan whose
        renewal staff were asked to stop (§19.7). In each the
        student keeps the period they paid for and nothing is refunded or prorated (founder,
        2026-10-22). A subscription that is gone or already over is `True`: there is nothing
        left to end, and asking again forever would not change that. `False` where Stripe could
        not be reached, or refused for any other reason — the subscription still charges its
        student — and the caller's sweep asks again.
        Raises `StripeNotConfiguredError` where this deployment has no Stripe key.
        """
        try:
            await self._require().v1.subscriptions.update_async(
                subscription_id,
                cast(Any, {"cancel_at_period_end": True}),
                cast(Any, {"idempotency_key": idempotency_key}),
            )
        except stripe.InvalidRequestError as error:
            if error.code != "resource_missing" and not await self._is_over(subscription_id):
                logger.error(
                    "Stripe refused to end a subscription that still runs",
                    extra={"stripe_error": _code(error), "subscription_id": subscription_id},
                )
                return False
            logger.warning(
                "A subscription had nothing left to end", extra={"stripe_error": _code(error)}
            )
            return True
        except stripe.StripeError as error:
            logger.warning(
                "Ending a subscription at its period end failed",
                extra={"stripe_error": _code(error)},
            )
            return False
        return True

    async def _is_over(self, subscription_id: str) -> bool:
        """Whether Stripe says a subscription will never charge again; `False` where it cannot
        say."""
        try:
            found = await self._require().v1.subscriptions.retrieve_async(subscription_id)
        except stripe.StripeError:
            return False
        return found.status in ("canceled", "incomplete_expired")
