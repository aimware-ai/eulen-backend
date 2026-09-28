"""The Stripe boundary: signature verification, price reads, and session creation
(§19.1, §19.2, §19.3).

**Stripe is the sole processor and the sole source of truth for money** (§19.1, §19.2).
This module is the only place in the backend that talks to it, which is what makes that
claim checkable rather than aspirational: nothing else imports `stripe`, and nothing
else holds an amount.

**Prices are read from Stripe, never configured** (§19.3). The backend's part is
"exposing prices, intervals and the daily-equivalent as computed values rather than
hardcoded client strings, so a price change never requires a client release" — so what
is configured is a set of *price ids*, and the amounts behind them come from Stripe on a
cached read. A price changed in the Stripe dashboard is live within
`BILLING_PRICE_CACHE_SECONDS` and needs no deploy on either side.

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

import logging
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final, cast

import stripe

from eulen.accounts.subscriptions import BillingInterval, Tier
from eulen.data.redis import Cache

logger = logging.getLogger(__name__)

SIGNATURE_HEADER: Final = "Stripe-Signature"
"""The header `construct_event` verifies. Named here so the route reads the same
constant the verification uses."""

PRICE_CACHE_SEGMENT: Final = "stripe_price"
"""Cache key segment for a fetched price."""

DAYS_PER_MONTH: Final = Decimal(30)
DAYS_PER_YEAR: Final = Decimal(365)
"""Divisors for §19.3's daily-equivalent figure.

A calendar month rather than 365/12, because the number is read by a person deciding
whether ten dollars a month is worth it — "about 33 cents a day" is the honest answer to
that question, and 30 is the month a person means. It is a **unit conversion, not a
discount framing** (`EULEN_UX_BLUEPRINT.md` §10.1), and it is computed rather than
authored so it cannot drift from the price it describes.
"""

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


@dataclass(frozen=True, slots=True)
class PriceRef:
    """One configured price id, and what plan it stands for."""

    tier: Tier
    interval: BillingInterval
    price_id: str


@dataclass(frozen=True, slots=True)
class Price:
    """A price as Stripe reports it, plus §19.3's computed daily equivalent."""

    price_id: str
    tier: Tier
    interval: BillingInterval
    amount_usd: Decimal
    currency: str

    @property
    def daily_equivalent_usd(self) -> Decimal:
        """The sticker price restated per day (§19.3, `EULEN_UX_BLUEPRINT.md` §10.1).

        Rounded to the cent and **half-up**, so the figure a student is shown is never
        rounded down into a claim that the plan costs less than it does.
        """
        days = DAYS_PER_MONTH if self.interval is BillingInterval.MONTH else DAYS_PER_YEAR
        return (self.amount_usd / days).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass(frozen=True, slots=True)
class SettledCharge:
    """A settled charge, as far as an overage grant needs one (§18.7)."""

    charge_id: str
    net_ratio: Decimal
    """What reached Eulen after Stripe's fee, as a share of what the buyer paid —
    `net / amount` on the charge's balance transaction. A ratio rather than an amount, so it
    holds whatever currency the account settles in."""


class StripeGateway:
    """Everything this backend does with Stripe, and nothing more.

    Verify a webhook, read a price, read what a payment settled, open a Checkout session,
    open a billing-portal session. There is deliberately no method that creates, cancels or
    modifies a subscription — those are the student's own actions through the portal
    (§19.2), and a backend that could mutate a subscription directly would be a second
    place plan state can change without a webhook to record it.
    """

    def __init__(
        self,
        *,
        secret_key: str | None,
        webhook_secret: str | None,
        cache: Cache,
        cache_ttl: timedelta,
        prices: tuple[PriceRef, ...],
        overage_price_id: str | None,
        checkout_success_url: str | None,
        checkout_cancel_url: str | None,
        portal_return_url: str | None,
    ) -> None:
        self._client = stripe.StripeClient(secret_key) if secret_key else None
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
        """
        cached = await self._cache.get(PRICE_CACHE_SEGMENT, reference.price_id)
        if cached is not None:
            amount, currency = cached.split("|", 1)
            return Price(
                price_id=reference.price_id,
                tier=reference.tier,
                interval=reference.interval,
                amount_usd=Decimal(amount),
                currency=currency,
            )

        try:
            fetched = await self._require().v1.prices.retrieve_async(reference.price_id)
        except stripe.StripeError as error:
            logger.warning(
                "Price lookup failed",
                extra={"stripe_error": type(error).__name__, "price_id": reference.price_id},
            )
            return None

        amount_minor = fetched.unit_amount
        if amount_minor is None:
            logger.warning(
                "Price has no unit amount and cannot be presented",
                extra={"price_id": reference.price_id},
            )
            return None

        amount_usd = (Decimal(amount_minor) / _CENTS).quantize(Decimal("0.01"))
        currency = (fetched.currency or "usd").upper()
        await self._cache.set(
            PRICE_CACHE_SEGMENT,
            reference.price_id,
            value=f"{amount_usd}|{currency}",
            ttl=self._cache_ttl,
        )
        return Price(
            price_id=reference.price_id,
            tier=reference.tier,
            interval=reference.interval,
            amount_usd=amount_usd,
            currency=currency,
        )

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
        the resulting webhook needs in order to act — the tier, the interval, and for an
        overage purchase the price it was bought at. The webhook must never have to infer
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

    async def portal_session(self, customer_id: str) -> str | None:
        """Open a billing-portal session and return its URL (§19.2).

        The portal is where a student changes or cancels a plan and manages their card,
        including the standing personal card an institutional student may add (§19.6).
        Every change they make there arrives back as a webhook, which is what keeps
        Stripe the single source of truth rather than one of two.
        """
        if not self.can_open_portal:
            return None
        try:
            session = await self._require().v1.billing_portal.sessions.create_async(
                cast(Any, {"customer": customer_id, "return_url": self._portal_return_url})
            )
        except stripe.StripeError as error:
            logger.warning(
                "Portal session creation failed",
                extra={"stripe_error": type(error).__name__},
            )
            return None
        return session.url
