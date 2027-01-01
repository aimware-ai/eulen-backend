"""The Dodo Payments boundary: signature verification, price reads, and session creation
(§19.1, §19.2, §19.3).

One of the two processors behind `gateway.PaymentGateway`, and the one in use where
`BILLING_PROVIDER` is `dodo`. This module and `dodo_events` are the only places in the backend
that know Dodo Payments' shapes; everything else sees `PaymentGateway` and the stored event
vocabulary.

**A Dodo product carries its one price**, so a product id stands wherever `PaymentGateway`
says "price id": `DODO_PRODUCT_*` name products, and a plan is sold only while its product
bills the configured amount, in dollars, once per the plan's interval (`sellable_price`,
§32.107).

**What Dodo Payments does differently, and what follows from it:**

- *It is the merchant of record.* It collects the tax on a payment and keeps it, so what
  reaches Eulen is the settled amount less that tax and Dodo's fee (`settled_charge`).
- *It saves no card without a purchase.* §19.6's personal-card fallback has nothing to charge,
  so `saved_cards` is `None` here and a seat that ends takes §19.5's pause.
- *Its portal opens whole.* There is no link to one subscription's cancellation, so
  `portal_session` opens the portal, where cancelling is one of the things a person can do.
- *Every product has a public payment link that accepts metadata.* The account a checkout is
  for is therefore signed (`_signature`), and `dodo_events` acts only on what carries it.
"""

from __future__ import annotations

import hmac
import logging
from collections.abc import Mapping
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from typing import Any, ClassVar, Final, Literal

import dodopayments
from standardwebhooks import Webhook, WebhookVerificationError

from eulen.billing import dodo_events
from eulen.billing.gateway import (
    CENTS,
    Cadence,
    PaymentGateway,
    PriceRef,
    ProcessorNotConfiguredError,
    ProcessorUnavailableError,
    SettledCharge,
    Terms,
    WebhookEvent,
    WebhookRejectedError,
)
from eulen.billing.service import METADATA_PURPOSE, METADATA_USER_ID
from eulen.data.redis import Cache

logger = logging.getLogger(__name__)

EVENT_ID_HEADER: Final = "webhook-id"
"""The Standard Webhooks header naming a delivery. Dodo repeats it on every retry of one."""

ANSWER_SECONDS: Final = 20.0
"""How long one request waits for Dodo Payments, as `stripe_gateway.ANSWER_SECONDS` is for
Stripe and for its reason: a request holds a student's checkout, or an event's transaction
with their account's lock. The SDK sends an unanswered request twice more, under the
idempotency key of the first."""

METADATA_SIGNATURE: Final = "eulen_signature"
"""The metadata key holding Eulen's signature over the purpose and the account beside it."""

LISTED: Final = 100
"""How many of a customer's subscriptions are asked for at once. No customer of Eulen's has
that many, so a full page is treated as an answer this code cannot read rather than paged."""

NOT_CHARGING: Final = frozenset({"cancelled", "expired", "failed", "pending"})
"""The subscription statuses that never charge again, or have not charged yet: ended, never
started, and a checkout not yet paid for. `on_hold`, `paused` and `past_due` all still stand
at Dodo Payments and can charge once a payment clears, so they count as live."""

OVER: Final = frozenset({"cancelled", "expired", "failed"})

CADENCES: Final[dict[tuple[int, str], Cadence]] = {
    (1, "Month"): Cadence.MONTH,
    (1, "Year"): Cadence.YEAR,
}


def _signature(secret: str, metadata: Mapping[str, Any]) -> str:
    """What only Eulen can write beside an account id: an HMAC over the purpose and the
    account, so neither can be changed and the pair cannot be typed into a payment link."""
    signed = f"{metadata.get(METADATA_PURPOSE)}:{metadata.get(METADATA_USER_ID)}"
    return hmac.new(secret.encode(), signed.encode(), sha256).hexdigest()


def _code(error: dodopayments.APIError) -> str:
    """An error's class and Dodo's own code, for a log that must not carry a message."""
    body = error.body
    code = body.get("code") if isinstance(body, dict) else None
    return f"{type(error).__name__}:{code}" if isinstance(code, str) else type(error).__name__


def _recurring_problems(price: Any) -> tuple[str, ...]:
    """What keeps a recurring product from being a plan sold as configured, beyond its amount,
    currency and cadence."""
    problems: list[str] = []
    if (price.discount_bps or 0) > 0 or (price.discount or 0) > 0:
        problems.append("discounts its own price")
    if price.purchasing_power_parity:
        problems.append("charges less by country")
    period = (price.subscription_period_count, price.subscription_period_interval)
    if period == (price.payment_frequency_count, price.payment_frequency_interval):
        # Dodo ends a subscription when its period does, and a period of one billing cycle
        # is a plan that expires after its first payment.
        problems.append("ends after one payment")
    if (price.trial_period_days or 0) > 0:
        # A trial starts the subscription, and so the plan, before the configured amount
        # has been charged.
        problems.append("starts with a trial")
    return tuple(problems)


class DodoGateway(PaymentGateway):
    """Everything this backend does with Dodo Payments, and nothing more.

    Verify a webhook, read a product's price, read what a payment settled and what was
    refunded of it, open a checkout, open the customer portal, list a customer's live
    subscriptions, and set one to end at its next billing date.
    """

    NAME: ClassVar[str] = "dodo"
    WEBHOOK_PATH: ClassVar[str] = "/webhooks/dodo"
    PRICE_CACHE_SEGMENT: ClassVar[str] = "dodo_product_terms"

    def __init__(
        self,
        *,
        api_key: str | None,
        webhook_key: str | None,
        metadata_secrets: tuple[str, ...],
        environment: Literal["live_mode", "test_mode"],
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
        # `base_url=None` beside the environment, so the address is the environment's own
        # and never the `DODO_PAYMENTS_BASE_URL` the SDK would otherwise read from the
        # process environment itself (§30.3: only `config/` reads it).
        self._client = (
            dodopayments.AsyncDodoPayments(
                bearer_token=api_key,
                environment=environment,
                base_url=None,
                timeout=ANSWER_SECONDS,
            )
            if api_key
            else None
        )
        self._webhook = Webhook(webhook_key) if webhook_key else None
        self._metadata_secrets = metadata_secrets

    @property
    def is_configured(self) -> bool:
        return self._client is not None

    @property
    def can_verify_webhooks(self) -> bool:
        return self._webhook is not None

    @property
    def can_checkout(self) -> bool:
        """A key, both return URLs, and a secret to sign the account with: a checkout whose
        metadata is not signed would be paid for and then acted on by nothing."""
        return super().can_checkout and bool(self._metadata_secrets)

    def _require(self) -> dodopayments.AsyncDodoPayments:
        if self._client is None:
            raise ProcessorNotConfiguredError("DODO_PAYMENTS_API_KEY")
        return self._client

    # ---------------------------------------------------------------------- metadata ---

    def wrote(self, metadata: Mapping[str, Any]) -> bool:
        """Whether `metadata` carries Eulen's signature over its own purpose and account,
        under any configured secret: the first signs, every one verifies, so a secret can be
        replaced without disowning the subscriptions signed with the one before."""
        given = metadata.get(METADATA_SIGNATURE)
        return isinstance(given, str) and any(
            hmac.compare_digest(given, _signature(secret, metadata))
            for secret in self._metadata_secrets
        )

    # ---------------------------------------------------------------------- webhooks ---

    def verify_webhook(self, payload: bytes, headers: Mapping[str, str]) -> WebhookEvent:
        """Verify a Standard Webhooks delivery and restate it in the stored vocabulary
        (`dodo_events`).

        The library refuses a signature that does not match and a delivery more than five
        minutes from now either way; Dodo retries with a fresh timestamp, so a stale one is
        not a retry.
        """
        if self._webhook is None:
            raise ProcessorNotConfiguredError("DODO_PAYMENTS_WEBHOOK_KEY")
        try:
            body = self._webhook.verify(payload, dict(headers))
        except (WebhookVerificationError, ValueError) as error:
            raise WebhookRejectedError(type(error).__name__) from error
        event_id = headers.get(EVENT_ID_HEADER)
        if not isinstance(body, dict) or not event_id:
            raise WebhookRejectedError("not an event")
        envelope = dodo_events.envelope(event_id, body, signed=self.wrote)
        return WebhookEvent(event_id=event_id, event_type=envelope["type"], envelope=envelope)

    # ------------------------------------------------------------------------ prices ---

    async def _read_terms(self, price_id: str) -> Terms | None:
        try:
            product = await self._require().products.retrieve(price_id)
        except dodopayments.APIError as error:
            logger.warning(
                "Product lookup failed", extra={"dodo_error": _code(error), "price_id": price_id}
            )
            return None

        price = product.price
        problems: tuple[str, ...] = ()
        if product.pricing_mode is not None:
            problems = ("prices by country or currency",)
        if price.type == "usage_based_price":
            amount_minor = price.fixed_price
            cadence = Cadence.OTHER
        elif price.type == "one_time_price":
            amount_minor = price.price
            cadence = Cadence.ONE_TIME
        else:
            amount_minor = price.price
            cadence = CADENCES.get(
                (price.payment_frequency_count, price.payment_frequency_interval), Cadence.OTHER
            )
            problems += _recurring_problems(price)
        return Terms(
            amount_usd=(Decimal(amount_minor) / CENTS).quantize(Decimal("0.01")),
            currency=price.currency.upper(),
            # Dodo's product has no archived state to read. Its documentation does not say
            # whether an archived product is still returned; its own tooling expects `404` or
            # `410`, which is `None` above. One that is returned is listed, and the checkout
            # Dodo refuses it is `None` too (§32.165).
            active=True,
            cadence=cadence,
            problems=problems,
        )

    # ---------------------------------------------------------------- what was paid ---

    async def _payment(self, payment_id: str) -> dodopayments.types.Payment | None:
        try:
            return await self._require().payments.retrieve(payment_id)
        except dodopayments.APIError as error:
            logger.warning("Payment lookup failed", extra={"dodo_error": _code(error)})
            return None

    async def settled_charge(self, payment_id: str) -> SettledCharge | None:
        """The share of a payment that reached Eulen: what settled, less the tax Dodo collected
        on it and Dodo's fee (§18.7).

        `None` until the fee is posted, which follows the payment — at its settlement, on
        some pricing; the grant is retried until it is.
        """
        payment = await self._payment(payment_id)
        if payment is None or payment.settlement_fee is None or payment.settlement_amount <= 0:
            return None
        net = payment.settlement_amount - (payment.settlement_tax or 0) - payment.settlement_fee
        return SettledCharge(
            charge_id=payment.payment_id,
            net_ratio=Decimal(net) / Decimal(payment.settlement_amount),
        )

    async def charge_amount_minor(self, charge_id: str, currency: str | None) -> int | None:
        """What a payment was for in the currency a dispute of it is stated in.

        A Dodo payment has two amounts: what its customer was charged, in the currency they
        paid in, and what settled, in the settlement currency. Dodo's documentation does not
        say which a dispute is stated in, so the one in the dispute's own currency is used —
        and where it is in neither, the share cannot be worked out and is `None` rather than
        a ratio of two currencies.
        """
        payment = await self._payment(charge_id)
        if payment is None:
            raise ProcessorUnavailableError("The disputed payment could not be read.")
        stated = (currency or "").upper()
        if stated == str(payment.currency).upper():
            amount = payment.total_amount
        elif stated == str(payment.settlement_currency).upper():
            amount = payment.settlement_amount
        else:
            logger.error("A Dodo Payments dispute is in neither currency of its payment")
            return None
        return amount if amount > 0 else None

    async def refund_totals(self, charge: dict[str, Any]) -> tuple[int, int] | None:
        """Read from the payment: a Dodo refund event states one refund, and the payment
        lists every refund made of it.

        The refunds are in the settlement currency unless they say otherwise, where a
        payment's refunds add up to its settled amount; refunds stated in the currency the
        customer paid in are measured against what they paid. Refunds in any other mix of
        currencies cannot be added up, and are `None`.
        """
        payment_id = charge.get("id")
        if not isinstance(payment_id, str):
            return None
        try:
            payment = await self._require().payments.retrieve(payment_id)
        except dodopayments.APIError as error:
            raise ProcessorUnavailableError(_code(error)) from error
        refunds = [
            refund
            for refund in payment.refunds
            if refund.status == "succeeded" and refund.amount is not None
        ]
        if not refunds:
            # The event says a refund succeeded, so a payment that lists none has not caught
            # up with it yet. Asked again rather than recorded as nothing refunded.
            raise ProcessorUnavailableError("RefundNotListed")
        currencies = {refund.currency or payment.settlement_currency for refund in refunds}
        if currencies == {payment.settlement_currency}:
            whole = payment.settlement_amount
        elif currencies == {payment.currency}:
            whole = payment.total_amount
        else:
            logger.warning("A payment's refunds are in currencies that cannot be added up")
            return None
        if whole <= 0:
            return None
        return whole, sum(refund.amount or 0 for refund in refunds)

    # ------------------------------------------------------------------ what it opens ---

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
        """Open a checkout session for one product and return its URL (§19.2).

        The product decides whether it is a subscription or a one-off, so `mode` changes
        nothing here, and neither does `allow_quantity`: Dodo's checkout page has its own
        quantity control and no setting for it. The account travels in `metadata`, signed.
        Dodo's documentation says a session's metadata is stored on its payment and shows it
        on its subscription, which is where every later webhook reads it; an event without
        it is stored and moves nothing (`dodo_events`).

        Discount codes are off: a plan is sold at the amount its windows were sized from
        (§32.107).

        **A customer is the account's own or a new one, never one found by email.** Left to
        its default, Dodo attaches a session to an existing customer with the same email
        address, and the customer an event names is the one whose portal the account is then
        given. `users.email` is not unique (§4.2), so that would be another account's billing.
        """
        if not self.can_checkout:
            return None
        parameters: dict[str, Any] = {
            "product_cart": [{"product_id": price_id, "quantity": 1}],
            "metadata": {
                **metadata,
                METADATA_SIGNATURE: _signature(self._metadata_secrets[0], metadata),
            },
            "return_url": self._checkout_success_url,
            "cancel_url": self._checkout_cancel_url,
        }
        new_customer: dict[str, Any] = {
            "feature_flags": {"allow_discount_code": False, "always_create_new_customer": True}
        }
        if customer_email is not None:
            new_customer["customer"] = {"email": customer_email}
        known_customer = {
            "feature_flags": {"allow_discount_code": False},
            "customer": {"customer_id": customer_id},
        }

        try:
            session = await self._open_checkout(
                parameters | (new_customer if customer_id is None else known_customer),
                idempotency_key,
            )
        except dodopayments.APIStatusError as error:
            if customer_id is None or error.status_code not in (400, 404, 409, 422):
                logger.warning(
                    "Checkout session creation failed", extra={"dodo_error": _code(error)}
                )
                return None
            # Dodo refused a request that named the customer on file. It may not know them:
            # one the other processor created before `BILLING_PROVIDER` changed, or one since
            # deleted. Dodo does not say which refusal that is, so the checkout is tried once
            # more for the student as a new customer — under a key of its own, since the
            # refusal is saved against the first — and a request refused for any other reason
            # is refused again. The subscription it creates replaces the identifiers on file
            # (`record_identity`).
            try:
                session = await self._open_checkout(
                    parameters | new_customer,
                    f"{idempotency_key}:new-customer" if idempotency_key else None,
                )
            except dodopayments.APIError as retried:
                logger.warning(
                    "Checkout session creation failed", extra={"dodo_error": _code(retried)}
                )
                return None
        except dodopayments.APIError as error:
            logger.warning("Checkout session creation failed", extra={"dodo_error": _code(error)})
            return None
        return session.checkout_url

    async def _open_checkout(
        self, parameters: dict[str, Any], idempotency_key: str | None
    ) -> dodopayments.types.CheckoutSessionResponse:
        # §26.3's idempotency key is passed straight through, as it is to Stripe: Dodo
        # dedupes it natively. With none, the SDK sends one of its own per request.
        return await self._require().checkout_sessions.create(
            **parameters, idempotency_key=idempotency_key
        )

    async def portal_session(
        self, customer_id: str, *, cancelling: str | None = None
    ) -> str | None:
        """Open Dodo's customer portal and return its link (§19.2).

        `cancelling` opens the same portal: Dodo has no link to one subscription's
        cancellation, and cancelling is among what its portal offers. A customer Dodo does
        not know — one the other processor created — is `None`, and the route says billing is
        unavailable rather than opening someone else's portal.
        """
        return_url = self._portal_return_url
        if not self.is_configured or return_url is None:
            return None
        try:
            session = await self._require().customers.customer_portal.create(
                customer_id, return_url=return_url
            )
        except dodopayments.APIError as error:
            logger.warning("Portal session creation failed", extra={"dodo_error": _code(error)})
            return None
        return session.link

    # ----------------------------------------------------------------- subscriptions ---

    async def live_subscriptions(self, customer_id: str) -> tuple[str, ...]:
        """The customer's subscriptions that are charging, or will charge again, by id (§19.7).

        **Live** is every status outside `NOT_CHARGING` — and so is one this code has never
        heard of. A customer Dodo does not have is no subscriptions. Raises
        `ProcessorUnavailableError` where Dodo cannot say — unreachable, refusing, or holding
        a full page of subscriptions — and `ProcessorNotConfiguredError` where this deployment
        has no Dodo key.
        """
        try:
            page = await self._require().subscriptions.list(
                customer_id=customer_id, page_size=LISTED
            )
        except dodopayments.NotFoundError:
            return ()
        except dodopayments.APIError as error:
            raise ProcessorUnavailableError(_code(error)) from error
        if len(page.items) >= LISTED:
            raise ProcessorUnavailableError("TooManySubscriptions")
        return tuple(
            subscription.subscription_id
            for subscription in page.items
            if subscription.status not in NOT_CHARGING
        )

    async def end_at_period_end(self, subscription_id: str, *, idempotency_key: str) -> bool:
        """Set a subscription to cancel at its next billing date (`PaymentGateway`).

        A subscription Dodo does not have, or one already over, is `True`. Any other refusal
        is `False`, and the caller's sweep asks again.
        """
        try:
            await self._require().subscriptions.update(
                subscription_id, cancel_at_next_billing_date=True, idempotency_key=idempotency_key
            )
        except dodopayments.NotFoundError as error:
            logger.warning(
                "A subscription had nothing left to end", extra={"dodo_error": _code(error)}
            )
            return True
        except dodopayments.APIError as error:
            refused = isinstance(error, dodopayments.APIStatusError) and error.status_code in (
                400,
                409,
                422,
            )
            if not refused:
                logger.warning(
                    "Ending a subscription at its period end failed",
                    extra={"dodo_error": _code(error)},
                )
                return False
            if not await self._is_over(subscription_id):
                logger.error(
                    "Dodo Payments refused to end a subscription that still runs",
                    extra={"dodo_error": _code(error), "subscription_id": subscription_id},
                )
                return False
            logger.warning(
                "A subscription had nothing left to end", extra={"dodo_error": _code(error)}
            )
            return True
        return True

    async def _is_over(self, subscription_id: str) -> bool:
        """Whether Dodo says a subscription will never charge again; `False` where it cannot
        say."""
        try:
            found = await self._require().subscriptions.retrieve(subscription_id)
        except dodopayments.APIError:
            return False
        return found.status in OVER
