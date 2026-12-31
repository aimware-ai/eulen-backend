"""The Stripe boundary: signature verification, price reads, and session creation
(§19.1, §19.2, §19.3).

One of the two processors behind `gateway.PaymentGateway`, and the one in use where
`BILLING_PROVIDER` is `stripe`. This module is the only place in the backend that talks to
Stripe, which is what makes "the processor is the sole source of truth for money" checkable
rather than aspirational: nothing else imports `stripe`, and nothing else holds an amount.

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

**The SDK is synchronous by default and is used through its async methods.** Every call
that crosses the network uses `*_async`; `construct_event` does not cross the network at
all — it is an HMAC comparison and a JSON parse — so it stays inline on the request
path, which is exactly where §19.2 requires verification to happen before anything else.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar, Final, cast

import stripe

from eulen.billing.gateway import (
    CENTS,
    Cadence,
    FallbackAttempt,
    FallbackOutcome,
    PaymentGateway,
    PriceRef,
    ProcessorNotConfiguredError,
    ProcessorUnavailableError,
    SavedCards,
    SettledCharge,
    Terms,
    WebhookEvent,
    WebhookRejectedError,
)
from eulen.data.redis import Cache

logger = logging.getLogger(__name__)

SIGNATURE_HEADER: Final = "Stripe-Signature"
"""The header `construct_event` verifies. Named here so the route reads the same
constant the verification uses."""

ANSWER_SECONDS: Final = 20.0
"""How long one request waits for Stripe. The SDK's own limit is eighty seconds, and it sends an
unanswered request twice more: a silent Stripe held a student's checkout, or an event's transaction
with their account's lock, for four minutes. A request sent again carries the key of the first, so
one that Stripe did carry out is answered and not repeated."""

SETUP_CURRENCY: Final = "usd"
"""The currency a card is saved against in Checkout's setup mode, which requires one.

Eulen's plans are priced in US dollars (§19.2), and the fallback charges the
seat's tier at one of them, so a card saved for it is saved for dollars."""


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


class StripeGateway(PaymentGateway):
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

    NAME: ClassVar[str] = "stripe"
    WEBHOOK_PATH: ClassVar[str] = "/webhooks/stripe"
    PRICE_CACHE_SEGMENT: ClassVar[str] = "stripe_price_terms"
    """Named apart from the segment that held amount and currency alone, so no entry cached
    in that shape is ever read as this one."""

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
        super().__init__(
            cache=cache,
            cache_ttl=cache_ttl,
            prices=prices,
            overage_price_id=overage_price_id,
            checkout_success_url=checkout_success_url,
            checkout_cancel_url=checkout_cancel_url,
            portal_return_url=portal_return_url,
        )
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

    @property
    def is_configured(self) -> bool:
        return self._client is not None

    @property
    def can_verify_webhooks(self) -> bool:
        return self._webhook_secret is not None

    @property
    def saved_cards(self) -> SavedCards:
        """Stripe saves a card in Checkout's setup mode and charges it off-session, so the
        fallback is this gateway's own."""
        return self

    def _require(self) -> stripe.StripeClient:
        if self._client is None:
            raise ProcessorNotConfiguredError("STRIPE_SECRET_KEY")
        return self._client

    def construct_event(self, payload: bytes, signature: str) -> stripe.Event:
        """Verify a webhook and return the event (§19.2).

        **Over the raw request bytes**, never a re-serialization: the signature is
        computed against exactly what Stripe sent, and a body that has been parsed and
        re-encoded can differ in key order or whitespace and fail against a payload that
        was genuinely authentic.

        Raises `stripe.SignatureVerificationError` on a bad signature. It also raises on a
        replayed delivery outside the default 300-second tolerance, which is the intended
        behaviour: Stripe retries with a fresh signature, so a stale one is not a retry.
        """
        if self._webhook_secret is None:
            raise ProcessorNotConfiguredError("STRIPE_WEBHOOK_SECRET")
        # `cast` because `stripe.Webhook.construct_event` carries no return annotation
        # in the SDK, and `mypy --strict` reads an unannotated return as `Any` — which
        # is the one thing --strict exists to refuse. The runtime type is `Event`; the
        # cast records that rather than widening every caller.
        return cast(
            stripe.Event,
            stripe.Webhook.construct_event(payload, signature, self._webhook_secret),
        )

    def verify_webhook(self, payload: bytes, headers: Mapping[str, str]) -> WebhookEvent:
        signature = headers.get(SIGNATURE_HEADER)
        if signature is None:
            raise WebhookRejectedError("no signature")
        try:
            event = self.construct_event(payload, signature)
        except (stripe.SignatureVerificationError, ValueError) as error:
            raise WebhookRejectedError(type(error).__name__) from error
        # The raw verified bytes, parsed once. Not `dict(event)`: the SDK wraps nested
        # objects in its own types, which do not serialise to JSONB cleanly and would store
        # the SDK's shape rather than Stripe's. §19.2 asks for the envelope as sent.
        return WebhookEvent(event_id=event.id, event_type=event.type, envelope=json.loads(payload))

    async def _read_terms(self, price_id: str) -> Terms | None:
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

        return Terms(
            amount_usd=(Decimal(amount_minor) / CENTS).quantize(Decimal("0.01")),
            currency=(fetched.currency or "usd").upper(),
            active=bool(fetched.active),
            cadence=_cadence(fetched),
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

    async def charge_amount_minor(self, charge_id: str, currency: str | None) -> int | None:
        """What a charge was for, in minor units, or `None` where it was for nothing.

        Used to size a partial dispute against the purchase it disputes: a dispute reports
        its own amount, not the amount of the charge it is about. A Stripe charge has one
        amount, so `currency` selects nothing.
        """
        try:
            charge = await self._require().v1.charges.retrieve_async(charge_id)
        except stripe.StripeError as error:
            logger.warning("Charge lookup failed", extra={"stripe_error": type(error).__name__})
            raise ProcessorUnavailableError(type(error).__name__) from error
        return charge.amount if charge.amount > 0 else None

    async def refund_totals(self, charge: dict[str, Any]) -> tuple[int, int] | None:
        """Read from the event itself: Stripe's `charge.refunded` reports the charge's amount
        and the total refunded so far."""
        amount = charge.get("amount")
        refunded = charge.get("amount_refunded")
        if not isinstance(amount, int) or amount <= 0 or not isinstance(refunded, int):
            return None
        return amount, refunded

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
            session = await self._create_checkout(parameters, idempotency_key)
        except stripe.InvalidRequestError as error:
            if customer_id is None or error.code != "resource_missing" or error.param != "customer":
                logger.warning(
                    "Checkout session creation failed",
                    extra={"stripe_error": type(error).__name__},
                )
                return None
            # Stripe does not know the customer on file: one the other processor created
            # before `BILLING_PROVIDER` changed, or one deleted in the dashboard. The checkout
            # is opened for the student as a new customer, and the subscription it creates
            # replaces the identifiers on file (`record_identity`). Under a key of its own:
            # Stripe has saved the refusal against the first.
            del parameters["customer"]
            if customer_email is not None:
                parameters["customer_email"] = customer_email
            try:
                session = await self._create_checkout(
                    parameters, f"{idempotency_key}:new-customer" if idempotency_key else None
                )
            except stripe.StripeError as retried:
                logger.warning(
                    "Checkout session creation failed",
                    extra={"stripe_error": type(retried).__name__},
                )
                return None
        except stripe.StripeError as error:
            logger.warning(
                "Checkout session creation failed",
                extra={"stripe_error": type(error).__name__},
            )
            return None
        return session.url

    async def _create_checkout(
        self, parameters: dict[str, Any], idempotency_key: str | None
    ) -> stripe.checkout.Session:
        # §26.3 accepts an idempotency key on every mutating, cost-incurring
        # endpoint. It is passed straight through rather than stored here: Stripe
        # dedupes it natively, and a second copy of that bookkeeping in this backend
        # would be a second answer to "has this already happened" that can disagree
        # with the processor's own.
        options = {"idempotency_key": idempotency_key} if idempotency_key else None
        # The SDK types both arguments as TypedDicts. Building them as plain dicts
        # is deliberate — half the keys are conditional — so the cast is where that
        # shape is asserted, once, rather than at four call sites.
        return await self._require().v1.checkout.sessions.create_async(
            cast(Any, parameters), cast(Any, options)
        )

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
        one that saved no card to a customer. Raises `ProcessorUnavailableError` where Stripe
        could not be read or written, so the webhook that called this is retried.
        """
        client = self._require()
        try:
            intent = await client.v1.setup_intents.retrieve_async(setup_intent_id)
        except stripe.StripeError as error:
            raise ProcessorUnavailableError(type(error).__name__) from error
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
            raise ProcessorUnavailableError(type(error).__name__) from error
        return True

    async def default_payment_method(self, customer_id: str) -> str | None:
        """The card a customer's invoices are paid with, or `None` if there is none.

        Raises `ProcessorUnavailableError` where Stripe cannot say, which is a different fact
        from "no card": a student who consented must not be paused because Stripe was down.
        """
        try:
            customer = await self._require().v1.customers.retrieve_async(customer_id)
        except stripe.StripeError as error:
            raise ProcessorUnavailableError(type(error).__name__) from error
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
        matched on the metadata the attempt was sent with. Raises `ProcessorUnavailableError`
        where Stripe cannot say; "not found" is only ever said by Stripe.
        """
        try:
            listed = await self._require().v1.subscriptions.list_async(
                cast(Any, {"customer": customer_id, "status": "all", "limit": 100})
            )
        except stripe.StripeError as error:
            raise ProcessorUnavailableError(type(error).__name__) from error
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
        Stripe no longer has is no subscriptions. Raises `ProcessorUnavailableError` where Stripe
        cannot say — unreachable, refusing, or holding more subscriptions than one page, which
        no customer of Eulen's has — and `ProcessorNotConfiguredError` where this deployment has no
        Stripe key: "none" is only ever said by Stripe.
        """
        try:
            listed = await self._require().v1.subscriptions.list_async(
                cast(Any, {"customer": customer_id, "limit": 100})
            )
        except stripe.InvalidRequestError as error:
            if error.code == "resource_missing":
                return ()
            raise ProcessorUnavailableError(type(error).__name__) from error
        except stripe.StripeError as error:
            raise ProcessorUnavailableError(type(error).__name__) from error
        if listed.has_more:
            raise ProcessorUnavailableError("TooManySubscriptions")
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
        Raises `ProcessorNotConfiguredError` where this deployment has no Stripe key.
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
