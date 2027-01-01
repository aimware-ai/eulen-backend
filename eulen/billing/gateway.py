"""The payment processor boundary: what billing asks of a processor, whichever one it is
(§19.1, §19.3).

**Two processors are supported and exactly one is in use** (founder, 2026-12-31): Stripe
(`stripe_gateway`) and Dodo Payments (`dodo_gateway`), chosen per deployment by
`BILLING_PROVIDER` (`factories.build_gateway`). Everything else in this package talks to
`PaymentGateway` and never to either SDK, so which one is behind it changes no route, no
handler and no sweep.

**What is shared lives here, once.** A plan is sold only at the configured amount, in
dollars, once per its interval, while the processor still sells it (`sellable_price`,
§32.107) — a rule about Eulen's plans, not about a processor, so both gateways inherit it and
each supplies only how its own price is read (`_read_terms`).

**The stored event vocabulary is Stripe's.** `billing.service` applies events in the shape
Stripe sends them, which is the shape every stored event already has. A second processor
states its events in that vocabulary at the boundary (`dodo_events`) rather than growing a
second state machine beside the first: one set of rules decides what a payment does to a
plan, whoever took it.

**Configuration is not availability** (§32.44). An unconfigured gateway is
`is_configured is False`, and every billing route refuses honestly rather than raising a
five-hundred out of an SDK.
"""

from __future__ import annotations

import contextlib
import logging
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Any, ClassVar, Final, Protocol

from eulen.accounts.subscriptions import BillingInterval, Tier
from eulen.data.redis import BROKER_UNAVAILABLE, Cache

logger = logging.getLogger(__name__)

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

CENTS: Final = Decimal(100)


class ProcessorNotConfiguredError(RuntimeError):
    """A processor operation was attempted with no API key set.

    Reachable only in `local` and `test`; production requires the key of the processor in
    use and exits during settings construction (§30.3). Routes check `is_configured` and
    refuse honestly before reaching this.
    """

    def __init__(self, variable: str) -> None:
        super().__init__(
            f"{variable} is not set, so there is no processor to reach. Set it in "
            "the environment, or run only the paths that do not need one."
        )


class ProcessorUnavailableError(RuntimeError):
    """The processor could not be asked, or did not answer. Transient, and never a refusal:
    the caller retries rather than treating the student as having no card (§32.101)."""


class WebhookRejectedError(RuntimeError):
    """A webhook's signature did not verify, or its body was not the processor's.

    One error for a forged signature and for a malformed body: neither came from the
    processor, and telling them apart would only help whoever sent them (§19.2).
    """


class Cadence(StrEnum):
    """How a price bills, as far as selling it needs to know."""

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
    """A price as the processor reports it, plus §19.3's computed daily and monthly
    equivalents."""

    price_id: str
    tier: Tier
    interval: BillingInterval
    amount_usd: Decimal
    currency: str
    active: bool
    """Whether the processor will still sell it: an archived price cannot start a
    subscription."""

    cadence: Cadence
    """How it bills. A plan price bills once per its plan's interval."""

    problems: tuple[str, ...] = ()
    """Whatever else about it means Eulen must not sell it, in the processor's own terms
    (`Terms.problems`)."""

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
    """What reached Eulen after the processor's fee, as a share of what the checkout reported
    paid. A ratio rather than an amount, so it holds whatever currency the account settles
    in."""


class UnsellablePriceError(RuntimeError):
    """The processor answered, and its price is not one Eulen may sell (`sellable_price`).

    Not transient, and so never `ProcessorUnavailableError`: asking again returns the same
    price until someone corrects the processor or the configuration. Every surface that would
    sell it refuses instead — the pricing view leaves the plan out, a checkout is not opened,
    and a seat's fallback charge is not made (§32.107).
    """

    def __init__(self, price_id: str, problems: tuple[str, ...]) -> None:
        super().__init__(f"Price {price_id} is not sold: {'; '.join(problems)}.")
        self.price_id = price_id
        self.problems = problems


class FallbackOutcome(StrEnum):
    """How the processor answered one off-session fallback charge (§32.101)."""

    CHARGED = "charged"
    """The subscription exists and its first invoice was paid."""

    REFUSED = "refused"
    """A decline, an authentication the student was not present to give, or a request
    the processor refused. Final: the seat pauses (founder, 2026-10-22)."""

    UNAVAILABLE = "unavailable"
    """No usable answer — a connection that failed, a rate limit, a concurrent use of the key,
    or the processor's own error. Retried; `FallbackAttempt.key_spent` says whether under the
    same key or, after a search, a new one."""


@dataclass(frozen=True, slots=True)
class FallbackAttempt:
    """The processor's answer to one fallback charge, as far as the seat sweep needs it."""

    outcome: FallbackOutcome
    subscription_id: str | None = None
    status: str | None = None
    """The processor's subscription status, for the plan transition the charge causes."""

    period_end: datetime | None = None
    """The first period's end."""

    failure: str | None = None
    """The processor's error class and code, never its message
    (`SeatFallbackCharge.failure`)."""

    key_spent: bool = False
    """Whether the processor saved this answer against the idempotency key, so a retry under
    the same key would only be told it again: its own 5xx, or a key it will not accept again.
    A failed connection or a rate limit reaches no saved result and leaves the key usable."""


@dataclass(frozen=True, slots=True)
class WebhookEvent:
    """One verified webhook delivery, as it is stored (§19.2)."""

    event_id: str
    """The processor's own id for the delivery — the same on every redelivery, so the stored
    row's primary key is what makes a duplicate safe."""

    event_type: str
    envelope: dict[str, Any]
    """What is persisted: the event in the stored vocabulary (the module docstring), with the
    processor's own body kept inside it wherever the two differ."""


@dataclass(frozen=True, slots=True)
class Terms:
    """What a processor's price charges and how, as far as selling it needs to know."""

    amount_usd: Decimal
    currency: str
    active: bool
    cadence: Cadence
    problems: tuple[str, ...] = ()
    """Anything else about the price that keeps it from being sold as configured, in the
    processor's own terms — a discount built into it, say. Empty where there is nothing."""


def _plan_price_problems(price: Price, reference: PriceRef) -> tuple[str, ...]:
    """Every way the processor's price differs from the plan it is configured as; none if it
    is it."""
    problems: list[str] = []
    if price.currency != SALE_CURRENCY:
        problems.append(f"charges in {price.currency}, not {SALE_CURRENCY}")
    if price.amount_usd != reference.amount_usd:
        problems.append(f"charges {price.amount_usd}, not the configured {reference.amount_usd}")
    if price.cadence.value != reference.interval.value:
        problems.append(f"bills {price.cadence.value}, not once a {reference.interval.value}")
    if not price.active:
        problems.append("is archived")
    problems.extend(price.problems)
    return tuple(problems)


def _overage_price_problems(terms: Terms) -> tuple[str, ...]:
    """Every way the overage price differs from a one-off dollar charge the processor will
    still take."""
    problems: list[str] = []
    if terms.currency != SALE_CURRENCY:
        problems.append(f"charges in {terms.currency}, not {SALE_CURRENCY}")
    if terms.amount_usd <= 0:
        problems.append("charges nothing")
    if terms.cadence is not Cadence.ONE_TIME:
        problems.append(f"bills {terms.cadence.value}, not once")
    if not terms.active:
        problems.append("is archived")
    problems.extend(terms.problems)
    return tuple(problems)


class SavedCards(Protocol):
    """What §19.6's personal-card fallback asks of a processor (§32.101): save a card while the
    student is present, and later start the one subscription they consented to on it while
    they are not.

    A capability rather than part of `PaymentGateway`, because not every processor has it
    (`PaymentGateway.saved_cards`): a processor that cannot save a card without a purchase
    offers no fallback, and every seat that ends there takes §19.5's pause.
    """

    async def create_customer(
        self, *, email: str | None, metadata: dict[str, str], idempotency_key: str
    ) -> str | None: ...

    async def setup_session(self, *, customer_id: str, metadata: dict[str, str]) -> str | None: ...

    async def adopt_setup(self, setup_intent_id: str) -> bool: ...

    async def default_payment_method(self, customer_id: str) -> str | None: ...

    async def start_fallback_subscription(
        self,
        *,
        customer_id: str,
        price_id: str,
        payment_method_id: str,
        metadata: dict[str, str],
        idempotency_key: str,
    ) -> FallbackAttempt: ...

    async def find_fallback_subscription(
        self, *, customer_id: str, metadata_key: str, metadata_value: str
    ) -> FallbackAttempt | None: ...


class PaymentGateway(ABC):
    """Everything this backend does with its payment processor, and nothing more.

    Verify a webhook, read a price, read what a payment settled and what was refunded of it,
    open a checkout, open the billing portal, list a customer's live subscriptions, and set
    one to end at its period end. Every other plan change is the student's own action in the
    processor's portal (§19.2), and arrives back as a webhook.
    """

    NAME: ClassVar[str]
    """Which processor this is, as `BILLING_PROVIDER` names it."""

    WEBHOOK_PATH: ClassVar[str]
    """The route this processor's webhooks arrive on."""

    PRICE_CACHE_SEGMENT: ClassVar[str]
    """Cache key segment for a fetched price's terms. One per processor, so no entry one
    cached is ever read as the other's."""

    def __init__(
        self,
        *,
        cache: Cache,
        cache_ttl: timedelta,
        prices: tuple[PriceRef, ...],
        overage_price_id: str | None,
        checkout_success_url: str | None,
        checkout_cancel_url: str | None,
        portal_return_url: str | None,
    ) -> None:
        self._cache = cache
        self._cache_ttl = cache_ttl
        self._prices = prices
        self._overage_price_id = overage_price_id
        self._checkout_success_url = checkout_success_url
        self._checkout_cancel_url = checkout_cancel_url
        self._portal_return_url = portal_return_url

    # ---------------------------------------------------------------- what it can do ---

    @property
    @abstractmethod
    def is_configured(self) -> bool:
        """Whether an API key was supplied. No I/O, and no claim about reachability."""

    @property
    @abstractmethod
    def can_verify_webhooks(self) -> bool:
        """Whether a signing secret was supplied.

        Separate from `is_configured`, because the two failures are different: without an
        API key the backend cannot *call* the processor, and without a signing secret it
        cannot *trust* what the processor calls it with. §19.2 makes an unverified webhook an
        unauthenticated write to entitlement state, so the second is the more dangerous
        absence and is checked on its own.
        """

    @property
    def can_checkout(self) -> bool:
        """Whether a checkout can be opened — a key plus both return URLs."""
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
    def saved_cards(self) -> SavedCards | None:
        """§19.6's personal-card fallback on this processor, or `None` where it has none."""
        return None

    @property
    def overage_price_id(self) -> str | None:
        """The configured overage price, or `None` if overage is not for sale here."""
        return self._overage_price_id

    @property
    def catalogue(self) -> tuple[PriceRef, ...]:
        """Every configured plan price. Absent ids are simply not in the tuple, so a
        deployment that has created only monthly prices advertises only monthly."""
        return self._prices

    def price_ref_for(self, tier: Tier, interval: BillingInterval) -> PriceRef | None:
        """The configured price for one plan, or `None` if it has no price id."""
        for reference in self._prices:
            if reference.tier is tier and reference.interval is interval:
                return reference
        return None

    # ------------------------------------------------------------------------ prices ---

    async def price(self, reference: PriceRef) -> Price | None:
        """Read one price from the processor, through the cache (§19.3).

        Cached because the pricing view is read far more often than a price changes, and
        every cached value carries an explicit TTL (§4.4). A cache miss is a processor read;
        a processor failure is `None`, and the caller reports the plan as unavailable rather
        than inventing an amount — a wrong price shown to a student is worse than no
        price shown.

        What the processor says and nothing more: whether Eulen may sell it is
        `sellable_price`'s question, and every sale asks it.
        """
        terms = await self._terms(reference.price_id)
        if terms is None:
            return None
        return _priced(reference, terms)

    async def sellable_price(self, reference: PriceRef) -> Price | None:
        """`price`, provided the processor bills it as the plan Eulen sized (§32.107).

        The one door every sale of a plan goes through — the pricing view, a checkout, a
        seat's consent wording and its fallback charge — so no surface can sell a price
        another would withhold. The processor must charge the configured amount (`PriceRef`),
        in dollars, once per the plan's interval, at a price that is still active.

        `None` where the processor could not be read: `price`'s transient answer, which a
        caller retries or reports as unavailable. Raises `UnsellablePriceError` where it
        answered with anything else — logged at error, because only a person correcting the
        processor or the configuration ends it.
        """
        price = await self.price(reference)
        if price is None:
            return None
        problems = _plan_price_problems(price, reference)
        if problems:
            logger.error(
                "A processor price is not the plan it is configured as; it is not sold",
                extra={
                    "price_id": reference.price_id,
                    "tier": reference.tier.value,
                    "interval": reference.interval.value,
                    "processor_amount": str(price.amount_usd),
                    "processor_currency": price.currency,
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
        (`UnpriceableOverageError`). `False` where none is configured, the processor cannot
        be read, or the price is not that — so the checkout is refused rather than taken.
        """
        if self._overage_price_id is None:
            return False
        terms = await self._terms(self._overage_price_id)
        if terms is None:
            return False
        problems = _overage_price_problems(terms)
        if problems:
            logger.error(
                "The processor's overage price cannot be sold",
                extra={"price_id": self._overage_price_id, "problems": list(problems)},
            )
            return False
        return True

    async def _terms(self, price_id: str) -> Terms | None:
        """One price's terms as the processor states them, through the cache (§19.3, §4.4).

        Unreachable, the cache saves nothing: the processor is asked, and its answer is not
        kept.
        """
        cached: str | None = None
        with contextlib.suppress(*BROKER_UNAVAILABLE):
            cached = await self._cache.get(self.PRICE_CACHE_SEGMENT, price_id)
        if cached is not None:
            amount, currency, active, cadence, *problems = cached.split("|")
            return Terms(
                amount_usd=Decimal(amount),
                currency=currency,
                active=active == "1",
                cadence=Cadence(cadence),
                problems=tuple(problems),
            )

        terms = await self._read_terms(price_id)
        if terms is None:
            return None
        with contextlib.suppress(*BROKER_UNAVAILABLE):
            await self._cache.set(
                self.PRICE_CACHE_SEGMENT,
                price_id,
                value="|".join(
                    (
                        str(terms.amount_usd),
                        terms.currency,
                        "1" if terms.active else "0",
                        terms.cadence.value,
                        *terms.problems,
                    )
                ),
                ttl=self._cache_ttl,
            )
        return terms

    @abstractmethod
    async def _read_terms(self, price_id: str) -> Terms | None:
        """One price's terms, read from the processor; `None` where it could not be read or
        states no amount."""

    # ---------------------------------------------------------------------- webhooks ---

    @abstractmethod
    def verify_webhook(self, payload: bytes, headers: Mapping[str, str]) -> WebhookEvent:
        """Verify a webhook and return the event to store (§19.2).

        **Over the raw request bytes**, never a re-serialization: the signature is computed
        against exactly what the processor sent, and a body that has been parsed and
        re-encoded can differ in key order or whitespace and fail against a payload that was
        genuinely authentic.

        Raises `WebhookRejectedError` on a missing or bad signature, a delivery outside the
        processor's replay tolerance, or a body that is not its own; and
        `ProcessorNotConfiguredError` where no signing secret is set.
        """

    # ---------------------------------------------------------------- what was paid ---

    @abstractmethod
    async def settled_charge(self, payment_id: str) -> SettledCharge | None:
        """The charge behind a payment and the share of it that reached Eulen (§18.7).

        Uncached: an overage grant is money changing hands, and it is computed from what the
        processor actually settled. `None` where the charge has not settled yet or the
        processor could not be read; the grant is retried until it has.
        """

    @abstractmethod
    async def charge_amount_minor(self, charge_id: str, currency: str | None) -> int | None:
        """What a charge was for, in minor units, in the currency a dispute of it is stated in.

        Used to size a partial dispute against the purchase it disputes: a dispute reports
        its own amount, not the amount of the charge it is about. `None` where the charge has
        no amount in that currency, so the share cannot be worked out however often it is
        asked. Raises `ProcessorUnavailableError` where the charge could not be read, so the
        dispute is retried.
        """

    @abstractmethod
    async def refund_totals(self, charge: dict[str, Any]) -> tuple[int, int] | None:
        """What a refunded charge was for and how much of it has been refunded so far, in
        minor units — cumulative, so a second partial refund reports both (§18.7).

        `charge` is the stored `charge.refunded` object. `None` where it states no usable
        amounts. Raises `ProcessorUnavailableError` where the processor has to be asked and
        cannot be, so the refund is retried rather than applied at a guess.
        """

    # ------------------------------------------------------------------ what it opens ---

    @abstractmethod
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
        """Open a checkout and return its URL, or `None` where it could not be opened (§19.2).

        `metadata` carries what the resulting webhook needs in order to act — the student,
        what the payment is for, and a plan's tier and interval. The webhook must never have
        to infer which student a payment belongs to from an email address.
        """

    @abstractmethod
    async def portal_session(
        self, customer_id: str, *, cancelling: str | None = None
    ) -> str | None:
        """Open a billing-portal session and return its URL (§19.2).

        The portal is where a student changes or cancels a plan and manages their card. Every
        change they make there arrives back as a webhook, which is what keeps the processor
        the single source of truth rather than one of two.

        `cancelling` names a subscription whose cancellation alone should be opened, where
        the processor's portal can be opened on one.
        """

    # ----------------------------------------------------------------- subscriptions ---

    @abstractmethod
    async def live_subscriptions(self, customer_id: str) -> tuple[str, ...]:
        """The customer's subscriptions that are charging, or will charge again, by id (§19.7).

        Asked before staff give an account a free plan: a subscription the processor still
        runs that this backend's row does not show as in force would keep charging a card
        beside the free plan. A customer the processor no longer has is no subscriptions.
        Raises `ProcessorUnavailableError` where it cannot say, and
        `ProcessorNotConfiguredError` where this deployment has no key: "none" is only ever
        said by the processor.
        """

    @abstractmethod
    async def end_at_period_end(self, subscription_id: str, *, idempotency_key: str) -> bool:
        """Set a subscription to end when its paid period does.

        Three callers: a seat fallback once it has become redundant (§32.101), the plan of an
        account that was deleted (`billing.departures`), and a card plan whose renewal staff
        were asked to stop (§19.7). In each the student keeps the period they paid for and
        nothing is refunded or prorated (founder, 2026-10-22). A subscription that is gone or
        already over is `True`: there is nothing left to end, and asking again forever would
        not change that. `False` where the processor could not be reached, or refused for any
        other reason — the subscription still charges its student — and the caller's sweep
        asks again. Raises `ProcessorNotConfiguredError` where this deployment has no key.
        """


def _priced(reference: PriceRef, terms: Terms) -> Price:
    return Price(
        price_id=reference.price_id,
        tier=reference.tier,
        interval=reference.interval,
        amount_usd=terms.amount_usd,
        currency=terms.currency,
        active=terms.active,
        cadence=terms.cadence,
        problems=terms.problems,
    )
