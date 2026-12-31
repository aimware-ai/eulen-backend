"""§26.2's billing routes, and the payment processor's webhook receiver (§19.2, §19.6).

**One processor is in use per deployment** (`BILLING_PROVIDER`, `billing.gateway`), and the
routes below are the same whichever it is. Where they say "Stripe", read the processor in
use; each processor has its own webhook path, and only the one in use is answered.

**The webhook follows the Track A discipline exactly** (§19.2), and the order is the
whole point:

    verify → persist the raw envelope synchronously (one indexed insert) → 200 → dispatch

Assigning all storage to the worker would lose an event outright if Redis were
unavailable at the moment of receipt, and would remove the unique constraint that makes
duplicate delivery safe. Acknowledging before persisting would lose it if the process
died. So the insert happens on the request, and it is one insert against a primary key.

**Unknown event types are stored and acknowledged, never rejected.** Refusing an
unrecognised type converts a delivery into an infinite retry — Stripe would redeliver
forever, and the backlog would eventually delay the events that do matter.

**The webhook is the one route outside the authorization boundary** (§5.3). It is
authenticated by signature rather than by bearer token, which is why it is in
`PUBLIC_PATHS` — exempt from that dependency, and not from authentication.

**There is no institutional checkout endpoint here, and that is a decision** (§19.6).
Institutional signup is sales-assisted only. The only institutional surface a student
touches is `POST /v1/billing/redeem-key`, and the only one an operator touches is the
machine-only administrative endpoint outside `/v1`.

**Idempotency keys are accepted on the cost-incurring routes** (§26.3) and passed
through to Stripe, which dedupes them natively. Storing a second copy of that mechanism
here would be a second answer to "has this already happened" that can disagree with the
processor's own.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Final, Literal

from arq import ArqRedis
from fastapi import APIRouter, Query, Request, Response, status
from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import content_language, errors, payment_events
from eulen.accounts.buckets import overage_purchases_blocked
from eulen.accounts.copy import SEAT_FALLBACK_CONSENT, SEAT_FALLBACK_CONSENT_VERSION
from eulen.accounts.dependencies import (
    IdempotencyKey,
    Principal,
    PrincipalDep,
    SettlingPrincipalDep,
    consent_reason,
    runtime_of,
)
from eulen.accounts.events.outbox import EventType, Outbox
from eulen.accounts.institutions import HeldSeat, cover, held_seat, institution_of, redeem
from eulen.accounts.ledger import lock_account
from eulen.accounts.subscriptions import (
    BillingInterval,
    Subscription,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    personal_plan_in_force,
    record_identity,
    resolve,
)
from eulen.billing.dodo_gateway import DodoGateway
from eulen.billing.gateway import (
    PaymentGateway,
    Price,
    ProcessorUnavailableError,
    UnsellablePriceError,
    WebhookRejectedError,
)
from eulen.billing.jobs import PROCESS_STRIPE_EVENT
from eulen.billing.models import StripeEvent
from eulen.billing.runtime import billing_runtime
from eulen.billing.seats import (
    covers,
    display_price,
    end_fallback,
    fallback_in_force,
    give_consent,
    live_consent,
    monthly_price,
    withdraw_consent,
)
from eulen.billing.service import (
    METADATA_INTERVAL,
    METADATA_PURPOSE,
    METADATA_TIER,
    METADATA_USER_ID,
    PURPOSE_OVERAGE,
    PURPOSE_SEAT_FALLBACK,
    PURPOSE_SUBSCRIPTION,
)
from eulen.billing.stripe_gateway import StripeGateway
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.security.abuse import attributable_address

logger = logging.getLogger(__name__)

router = APIRouter(tags=["billing"])

REDEEM_LIMIT_PER_HOUR: Final = 10
REDEEM_WINDOW: Final = timedelta(hours=1)
"""§19.6's limit on activation-key redemption, counted per address and per account.

An activation key is a bearer credential, so an unlimited redeem endpoint is an offline
guessing attack given an online oracle. Ten an hour is far above what a student with a
real key needs — they have one, and they type it once — and far below what a search
needs to be worth attempting. It is deliberately much tighter than §6.4's general
per-user limit, because this endpoint has a completely different threat model: the
general limiter stops scripted enumeration of the API, and this one stops enumeration of
a secret.

**Two buckets, because either alone leaves a way round.** §19.6 decides the limit is per
IP, and that stops one caller guessing across many accounts — but only as good as the
address it is keyed on, and an address taken from a header the client writes is no limit
at all. So the account bucket comes with it: the principal is read from a verified token,
which no header can forge, and rotating addresses buys no second allowance. A well-behaved
student meets neither, since one key is typed once.

The key's own 150 bits of entropy is what actually makes guessing hopeless; this is the
control that stops an attacker spending Eulen's database on finding that out.
"""


class CheckoutRequest(BaseModel):
    """`POST /v1/billing/checkout` (§26.2)."""

    model_config = ConfigDict(extra="forbid")

    tier: Tier
    interval: BillingInterval = BillingInterval.YEAR
    """Annual by default, matching the toggle's own default position (§19.3). A client
    that sends nothing gets the plan the pricing page had selected."""


class RedeemRequest(BaseModel):
    """`POST /v1/billing/redeem-key` (§19.6, §26.2)."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=64)
    """The activation key as the student typed it. Case and dashes are presentation and
    are normalised server-side, so a key copied out of an email still works."""


class CheckoutResponse(BaseModel):
    """Where to send the student to pay."""

    model_config = ConfigDict(frozen=True)

    checkout_url: str


class PortalResponse(BaseModel):
    """Where to send the student to manage their billing."""

    model_config = ConfigDict(frozen=True)

    portal_url: str


class RedeemResponse(BaseModel):
    """The plan an activation key put the student on (§19.6)."""

    model_config = ConfigDict(frozen=True)

    tier: Tier
    institution_name: str
    paid_through: datetime
    """When the seat's paid term ends — the date it stops unless the institution renews."""


class SeatFallbackResponse(BaseModel):
    """`GET /v1/billing/seat-fallback`: whether §19.6's personal-card fallback is offered to
    this student, and the exact words they would be agreeing to (§32.101)."""

    model_config = ConfigDict(frozen=True)

    available: bool
    """Whether this student can switch it on now: they are on a seat that is still paid
    for, the deployment sells the seat's tier monthly, and the fallback is enabled. False
    is the whole answer — the client shows no switch, rather than one that would refuse."""

    consented: bool
    """Whether a live consent covers the charge as it stands — the seat's tier, at today's
    price. A consent to a different price is not one, and the student is asked again."""

    wording: str | None
    """The consent text, in the student's language, with the price substituted. Served
    rather than written by the client, so what was agreed to is what the server stored."""

    wording_version: str | None
    """Sent back with the agreement, so the stored version is the one that was shown."""

    price: str | None
    """The monthly price the fallback would charge, as the wording shows it — in the student's
    language, so the Arabic is in Arabic-Indic digits."""

    card_on_file: bool | None = None
    """Whether a card is saved for the fallback to charge — the student's Stripe default payment
    method. Null when the fallback is not available, and when Stripe could not be asked: "no
    card" is a different fact from "could not tell", and is never said for the second."""


def _current_wording(value: str) -> str:
    """Only the wording in force can be agreed to: a client still showing an older one is
    refused, rather than recording agreement to words the server no longer serves."""
    if value != SEAT_FALLBACK_CONSENT_VERSION:
        raise ValueError("That consent wording is no longer the current one.")
    return value


class SeatFallbackConsentRequest(BaseModel):
    """`POST /v1/billing/seat-fallback`: the student agrees to the wording they were shown."""

    model_config = ConfigDict(extra="forbid")

    wording_version: Annotated[str, Field(max_length=32), AfterValidator(_current_wording)]


class SeatFallbackConsentResponse(BaseModel):
    """The recorded consent, and where to save a card if the student has none on file."""

    model_config = ConfigDict(frozen=True)

    consented: bool
    setup_url: str | None
    """Stripe's card-setup page, or null when a card is already on file. Until a card is
    saved, the consent charges nothing: the seat would pause."""


@router.post("/v1/billing/checkout", summary="Start a subscription purchase")
async def start_checkout(
    request: Request,
    principal: PrincipalDep,
    body: CheckoutRequest,
    idempotency_key: IdempotencyKey = None,
) -> CheckoutResponse:
    """Open a Stripe Checkout session for a plan (§19.2).

    Idle is refused rather than treated as a downgrade: there is nothing to buy, and a
    checkout that charged nothing would be a confusing way to say so. Moving *down* a
    tier is the portal's job, because that is where Stripe puts it and because a
    downgrade must produce the webhook that records it (§19.5).

    **An account already paying is refused too**, for the same reason rather than a
    different one: Checkout opens a *new* subscription, so a second one would be a second
    charge for a plan the student already has, and §4.2 has one row per account to
    describe it with. The billing settings are where a plan changes, and Stripe prorates
    there. A paused account is not refused — resubscribing is exactly what a lapsed
    student does — and neither is an institutional seat, which holds no Stripe
    subscription to collide with (§19.6).
    """
    runtime = billing_runtime(request)
    if body.tier is Tier.IDLE:
        raise errors.not_entitled()
    if not runtime.gateway.can_checkout:
        raise errors.billing_unavailable()

    reference = runtime.gateway.price_ref_for(body.tier, body.interval)
    if reference is None:
        raise errors.billing_unavailable()

    subscription = principal.entitlements.subscription
    if personal_plan_in_force(subscription):
        raise errors.already_subscribed()

    # The same answer the pricing view gave: a plan Stripe does not bill as configured is
    # never sold, whichever surface asks (§32.107). Nothing is opened, so nothing is charged.
    try:
        price = await runtime.gateway.sellable_price(reference)
    except UnsellablePriceError:
        raise errors.billing_unavailable() from None
    if price is None:
        raise errors.billing_unavailable()

    url = await runtime.gateway.checkout_session(
        price_id=price.price_id,
        mode="subscription",
        client_reference_id=str(principal.user_id),
        customer_id=subscription.stripe_customer_id,
        customer_email=principal.user.email,
        metadata={
            METADATA_USER_ID: str(principal.user_id),
            METADATA_PURPOSE: PURPOSE_SUBSCRIPTION,
            METADATA_TIER: body.tier.value,
            METADATA_INTERVAL: body.interval.value,
        },
        idempotency_key=idempotency_key,
    )
    if url is None:
        raise errors.billing_unavailable()
    return CheckoutResponse(checkout_url=url)


@router.post("/v1/billing/portal", summary="Manage billing")
async def open_portal(
    request: Request,
    principal: SettlingPrincipalDep,
    action: Annotated[
        Literal["cancel"] | None,
        Query(description="Open on the cancellation of a plan that renews"),
    ] = None,
) -> PortalResponse:
    """Open the Stripe billing portal (§19.2, §19.6).

    Reachable by **every** student who has a Stripe customer, including one on an
    institutional seat: §19.6 requires that a student on a seat can still add a personal
    payment method, purely as a standing fallback, "even while fully covered by the
    institution. The billing settings surface is therefore identical for institutional
    and individual students." There is no institutional branch in this handler, and that
    absence is the requirement.

    Open before consent (§5.7) and to a suspended or closed account (§5.8): it is where a plan is
    cancelled. Either is taken to the cancellation alone while it has a plan that renews, because
    the whole portal also raises plans. Without one it gets the whole portal, the only way to
    its invoices.

    A plan that is owed for (`past_due`) opens on the whole portal too, where its invoice is paid.
    Stripe offers no cancellation there until it is, and only its cancellation page ends such a plan
    unpaid (`docs.stripe.com/customer-management`, *Limitations*). `action=cancel` opens that page,
    for anybody whose plan renews.
    """
    runtime = billing_runtime(request)
    if not runtime.gateway.can_open_portal:
        raise errors.billing_unavailable()

    subscription = principal.entitlements.subscription
    customer_id = subscription.stripe_customer_id
    if customer_id is None:
        raise errors.no_billing_account()

    renews = personal_plan_in_force(subscription) and not subscription.ends_at_period_end
    leaving = (
        principal.user.is_shut_out or await consent_reason(request, principal.user_id) is not None
    )
    owes = subscription.status is SubscriptionStatus.PAST_DUE
    cancels = renews and (action == "cancel" or (leaving and not owes))
    url = await runtime.gateway.portal_session(
        customer_id,
        cancelling=subscription.stripe_subscription_id if cancels else None,
    )
    if url is None:
        raise errors.billing_unavailable()
    return PortalResponse(portal_url=url)


@router.post("/v1/billing/overage", summary="Buy overage credits")
async def buy_overage(
    request: Request,
    principal: PrincipalDep,
    idempotency_key: IdempotencyKey = None,
) -> CheckoutResponse:
    """Open a Checkout session for overage credits (§18.7).

    **Offered at the moment of a block, never pre-sold** (§18.7,
    `EULEN_UX_BLUEPRINT.md` §10.5). This route exists because the block's response says
    overage is available; nothing in this backend pushes a student toward it, and there
    is no endpoint that asks whether one should be prompted.

    Quantity is adjustable, so a student who needs two packs buys two in one session
    rather than repeating the flow — and the grant is computed from what Stripe actually
    charged, so buying two grants twice the credits with no second number anywhere.
    """
    runtime = billing_runtime(request)
    price_id = runtime.gateway.overage_price_id
    if price_id is None or not runtime.gateway.can_checkout:
        raise errors.billing_unavailable()
    async with runtime_of(request).database.session() as session:
        if await overage_purchases_blocked(session, principal.user_id):
            raise errors.overage_unavailable()
    # A price that is not a one-off dollar charge would be paid and never granted.
    if not await runtime.gateway.can_sell_overage():
        raise errors.billing_unavailable()

    subscription = principal.entitlements.subscription
    url = await runtime.gateway.checkout_session(
        price_id=price_id,
        mode="payment",
        client_reference_id=str(principal.user_id),
        customer_id=subscription.stripe_customer_id,
        customer_email=principal.user.email,
        metadata={
            METADATA_USER_ID: str(principal.user_id),
            METADATA_PURPOSE: PURPOSE_OVERAGE,
        },
        allow_quantity=True,
        idempotency_key=idempotency_key,
    )
    if url is None:
        raise errors.billing_unavailable()
    return CheckoutResponse(checkout_url=url)


@router.post("/v1/billing/redeem-key", summary="Redeem an institutional activation key")
async def redeem_key(
    request: Request, principal: PrincipalDep, body: RedeemRequest
) -> RedeemResponse:
    """Claim an institutional seat (§19.6).

    **Possessing a valid key is the proof of eligibility** — there is no separate
    university-email verification layered on top, by founder decision. The key is
    redeemed atomically and is single-use; the seat becomes a full annual Plus, Pro or Max
    subscription with exactly the entitlements any other student on that tier has.

    **A valid key is necessary and not sufficient: the account must have nothing to
    collide with.** §4.2 has one plan per account, so by the founder's decisions (§32.101):

    - An account on a seat that is still paid for is refused (`seat_already_held`): a second
      key would claim a second seat and repoint `institution_seat_id` while the first stays
      marked redeemed at its institution, usable by nobody. One whose seat has run out may
      redeem another key (2026-10-22, 2026-10-23).
    - An account paying for a plan of its own is refused (`subscription_blocks_redemption`):
      a seat taken over a live card plan would be a second plan the schema cannot describe,
      with the card still charged (2026-10-23, superseding the 2026-10-22 rule that held the
      seat behind it). A fallback Eulen started when an earlier seat ended is not such a plan
      — the new seat replaces it, and the seat sweep ends the fallback at its period end.
    - A key whose seat is past its own paid-through date is refused like any invalid key.

    The first two are asked before the key is looked up, so the answer says nothing about
    the key, and again under the lock once the seat is claimed, where a refusal rolls the
    claim back — so a refused key is still redeemable. Anyone else is put on the seat, dated
    to its own paid-through.

    **One decision per student, and the seat before the plan.** Two keys submitted
    concurrently by one account would otherwise both read "no seat held" and both claim one;
    `lock_account` serialises them. The seat is claimed before the plan row is locked because
    a renewal and the seat sweep lock seats and then their holders' plans — taking the plan
    first would let a renewal of the same institution and this redemption each wait on the
    other.

    Rate-limited before anything is read, because the limit exists to stop guessing rather
    than to stop a student — and a limiter that ran after the database lookup would be a
    limiter that still costs a lookup per guess. Both buckets are counted whichever way
    the request goes, so a refusal never leaves one of them un-advanced. Where they cannot be
    counted at all no key is tried, and the answer is a typed `503`.
    """
    # No billing runtime here on purpose: redeeming a seat charges nothing and calls
    # Stripe not at all. §19.6 makes possessing a valid key the whole proof of
    # eligibility, and the seat is already paid for by the institution's invoice.
    accounts = runtime_of(request)

    address = attributable_address(
        request.headers,
        request.client.host if request.client else None,
        trusted_networks=accounts.settings.trusted_proxy_networks,
    )
    if address is None:
        # §19.6's limit is per IP, and this request has no IP it can be attributed to: the
        # peer is a proxy whose forwarding entry is missing or unusable. Keying the bucket
        # on the proxy would let one caller spend every student's allowance, so the bucket
        # is skipped and the account bucket carries the limit alone. Logged as an error
        # because it means the proxy in front of this deployment is not configured to say
        # who its clients are, which is a deployment defect with a security consequence.
        logger.error(
            "No client address could be attributed; redemption is limited per account only",
            extra={"user_id": str(principal.user_id)},
        )
    try:
        address_decision = (
            await accounts.limiter.check(
                "redeem",
                "address",
                address,
                limit=REDEEM_LIMIT_PER_HOUR,
                window=REDEEM_WINDOW,
                label="activation_key_redeem_address",
            )
            if address is not None
            else None
        )
        account_decision = await accounts.limiter.check(
            "redeem",
            "account",
            str(principal.user_id),
            limit=REDEEM_LIMIT_PER_HOUR,
            window=REDEEM_WINDOW,
            label="activation_key_redeem_account",
        )
    except BROKER_UNAVAILABLE:
        logger.warning(
            "The rate limiter is unreachable; no activation key is redeemed", exc_info=True
        )
        raise errors.billing_unavailable() from None
    refused = next(
        (
            decision
            for decision in (address_decision, account_decision)
            # The address bucket is absent, not allowed, when there is no address to key it
            # on; an absent decision is not a refusal.
            if decision is not None and not decision.allowed
        ),
        None,
    )
    if refused is not None:
        raise errors.rate_limited(refused.retry_after_seconds)

    now = datetime.now(UTC)
    # Asked first, and on its own, so the refusal says nothing about the key: a student who
    # may not redeem learns the same thing whatever they typed.
    async with accounts.database.session() as session:
        refusal = await _refusal(session, await resolve(session, principal.user_id), now=now)
        if refusal is not None:
            raise refusal

    async with accounts.database.session() as session:
        if not await lock_account(session, principal.user_id):
            raise errors.account_deleted()
        seat = await redeem(session, key=body.key, user_id=principal.user_id, now=now)
        if seat is None:
            # Nothing was claimed, and this transaction rolls back: `Database.session()`
            # rolls back on any exception, so the raise is what un-claims the seat.
            raise errors.activation_key_invalid()

        # Seat, then plan: the order the seat sweep and a renewal take the same rows in.
        current = await resolve(session, principal.user_id, for_update=True)
        refusal = await _refusal(session, current, now=now, besides=seat.id)
        if refusal is not None:
            # Covered since the check above; raising rolls the claim back with it.
            raise refusal

        institution = await institution_of(session, seat)
        # §19.6: the seat is covered by the institution's invoice, not the student's card.
        # The status says who is paying; it changes no entitlement.
        await cover(
            session,
            principal.user_id,
            HeldSeat(seat=seat, institution=institution),
            reason=TransitionReason.SEAT_REDEEMED,
            at=now,
        )
        await Outbox(session).record(
            EventType.INSTITUTION_LICENSE_ACTIVATED,
            now,
            {
                "institution_id": str(institution.id),
                "user_id": str(principal.user_id),
                "tier": institution.tier.value,
                # The published `institution.license_activated` shape (§4 of the pinned
                # `docs/integration-eulen.md`): the seats the invoice was written against,
                # which is a contract term rather than a running total.
                "seats": institution.seat_count,
            },
        )
        response = RedeemResponse(
            tier=institution.tier,
            institution_name=institution.name,
            paid_through=seat.paid_through,
        )

    return response


async def _refusal(
    session: AsyncSession,
    subscription: Subscription,
    *,
    now: datetime,
    besides: uuid.UUID | None = None,
) -> errors.ApiError | None:
    """Why a key may not be redeemed onto this account, or `None` where it may (§32.101).

    A seat still paid for — other than `besides`, the one being claimed — is asked first: an
    account on one gains nothing from cancelling a card, so that is the wrong remedy to name.
    Then a plan the student pays for that is not a fallback Eulen started (founder,
    2026-10-23).
    """
    held = await held_seat(session, subscription, now=now)
    if held is not None and held.seat.id != besides:
        return errors.seat_already_held()
    if personal_plan_in_force(subscription) and (
        await fallback_in_force(session, subscription) is None
    ):
        return errors.subscription_blocks_redemption()
    return None


async def _fallback_terms(request: Request, principal: Principal) -> tuple[HeldSeat, Price] | None:
    """The seat the fallback would stand in for and the price it would charge, or `None`
    where it is not on offer to this student (§32.101).

    On offer only when all of it holds: the fallback is switched on, the processor can save
    a card and open a setup, the student's plan *is* a seat that is still paid for — one
    waiting behind a personal plan has nothing to fall back from — and the seat's tier has a
    monthly price.
    """
    runtime = billing_runtime(request)
    accounts = runtime_of(request)
    if not accounts.settings.institutional_card_fallback_enabled:
        return None
    if runtime.gateway.saved_cards is None or not runtime.gateway.can_checkout:
        return None
    async with accounts.database.session() as session:
        current = await resolve(session, principal.user_id)
        if current.status is not SubscriptionStatus.INSTITUTIONAL:
            return None
        held = await held_seat(session, current, now=datetime.now(UTC))
    if held is None:
        return None
    price = await monthly_price(runtime.gateway, held.institution.tier)
    if price is None:
        return None
    return held, price


@router.get("/v1/billing/seat-fallback", summary="Whether your own card can keep your seat's plan")
async def read_seat_fallback(
    request: Request, response: Response, principal: PrincipalDep
) -> SeatFallbackResponse:
    """§19.6's standing fallback, as this student would be offered it (§32.101).

    Returns the wording itself, in the student's language and with the price in it, so the
    words a student agrees to are the words the server stores a version of. That wording and
    the price are the body's only text resolved into a language, so `Content-Language` names
    the account's language when they are present, and nothing when the fallback is not offered.
    """
    terms = await _fallback_terms(request, principal)
    if terms is None:
        return SeatFallbackResponse(
            available=False, consented=False, wording=None, wording_version=None, price=None
        )
    held, price = terms
    async with runtime_of(request).database.session() as session:
        consent = await live_consent(session, principal.user_id)
    shown = display_price(price, principal.user.preferred_language)
    card_on_file: bool | None = False
    customer_id = principal.entitlements.subscription.stripe_customer_id
    cards = billing_runtime(request).gateway.saved_cards
    if customer_id is not None and cards is not None:
        try:
            card_on_file = await cards.default_payment_method(customer_id) is not None
        except ProcessorUnavailableError:
            card_on_file = None
    content_language.mark(response.headers, [principal.user.preferred_language])
    return SeatFallbackResponse(
        available=True,
        consented=consent is not None and covers(consent, held.institution.tier, price),
        wording=SEAT_FALLBACK_CONSENT.resolve(principal.user.preferred_language).format(
            price=shown
        ),
        wording_version=SEAT_FALLBACK_CONSENT_VERSION,
        price=shown,
        card_on_file=card_on_file,
    )


@router.post("/v1/billing/seat-fallback", summary="Let your own card keep your seat's plan")
async def consent_to_seat_fallback(
    request: Request, principal: PrincipalDep, body: SeatFallbackConsentRequest
) -> SeatFallbackConsentResponse:
    """Record the student's explicit agreement to the fallback (founder, 2026-10-22).

    **Explicit, and only to what was shown.** The version must be the one in force, the
    price is the one the wording named, and the language is the account's own. A student
    with no Stripe customer gets one — a seat holder has never paid, and the card has to be
    saved somewhere — and a student with no card on file is sent to Stripe's setup page,
    where the bank's authentication happens while they are present. Until a card is saved
    the consent charges nothing.

    Refused as `billing_unavailable` while the fallback is switched off (§32.101), and as
    `not_entitled` for a student who is not on a seat that is still paid for.
    """
    runtime = billing_runtime(request)
    accounts = runtime_of(request)
    if not accounts.settings.institutional_card_fallback_enabled:
        raise errors.billing_unavailable()
    cards = runtime.gateway.saved_cards
    if cards is None or not runtime.gateway.can_checkout:
        raise errors.billing_unavailable()
    terms = await _fallback_terms(request, principal)
    if terms is None:
        raise errors.not_entitled()
    held, price = terms

    user_id = principal.user_id
    customer_id = principal.entitlements.subscription.stripe_customer_id
    if customer_id is None:
        customer_id = await cards.create_customer(
            email=principal.user.email,
            metadata={METADATA_USER_ID: str(user_id)},
            idempotency_key=f"eulen-customer:{user_id}",
        )
        if customer_id is None:
            raise errors.billing_unavailable()

    now = datetime.now(UTC)
    async with accounts.database.session() as session:
        await record_identity(
            session, user_id, customer_id=customer_id, subscription_id=None, creation=False
        )
        await give_consent(
            session,
            user_id,
            version=body.wording_version,
            language=principal.user.preferred_language,
            tier=held.institution.tier,
            price=price,
            at=now,
        )

    try:
        card = await cards.default_payment_method(customer_id)
    except ProcessorUnavailableError:
        # Whether a card is on file could not be read; offering the setup page is the
        # answer that is right either way — saving a card again only replaces the default.
        card = None
    setup_url: str | None = None
    if card is None:
        setup_url = await cards.setup_session(
            customer_id=customer_id,
            metadata={METADATA_USER_ID: str(user_id), METADATA_PURPOSE: PURPOSE_SEAT_FALLBACK},
        )
        if setup_url is None:
            raise errors.billing_unavailable()
    return SeatFallbackConsentResponse(consented=True, setup_url=setup_url)


@router.delete(
    "/v1/billing/seat-fallback",
    summary="Stop your own card keeping your seat's plan",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def withdraw_from_seat_fallback(
    request: Request, principal: SettlingPrincipalDep
) -> Response:
    """Withdraw the consent. Always allowed — switched on or off, on a seat or not — because
    a student must always be able to say no. The saved card stays; cards are managed in the
    billing portal.

    **A fallback already charging is ended too**, at its period end (founder, 2026-10-22):
    the wording promises the student can turn it off, and a consent withdrawn while the
    charges went on would not be off. They keep the month they paid for; nothing is refunded.
    If Stripe cannot be reached now, the seat sweep ends it on its next pass.
    """
    now = datetime.now(UTC)
    database = runtime_of(request).database
    async with database.session() as session:
        await withdraw_consent(session, principal.user_id, at=now)
        running = await fallback_in_force(session, await resolve(session, principal.user_id))
        charge_id = running.id if running is not None else None
    if charge_id is not None:
        await end_fallback(database, billing_runtime(request).gateway, charge_id, now=now)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _receive(request: Request, gateway: type[PaymentGateway]) -> Response:
    """Verify, persist, acknowledge, dispatch (§19.2).

    **Only the processor in use is answered.** A delivery on the other processor's path is a
    `404`: this deployment does not take its payments, holds no secret to verify it with, and
    must not record it as though it did.

    **A bad signature is a `400` and nothing else happens** — no row, no dispatch. §19.2
    makes an unverified webhook an unauthenticated write to entitlement state, so this
    check is the authentication for this route and it comes first, over the raw bytes.

    **A duplicate delivery is a `200`**, because it is not an error: at-least-once
    delivery is assumed, the primary key refuses the second insert, and telling the processor
    anything other than "received" would make it keep trying.
    """
    runtime = billing_runtime(request)
    if not isinstance(runtime.gateway, gateway):
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    if not runtime.gateway.can_verify_webhooks:
        # No signing secret means nothing here can be trusted. Refusing is the only
        # honest answer: accepting unverified writes to entitlement state would be worse
        # than being unavailable (§32.44, §21.1).
        logger.error("Payment webhook received with no signing secret configured")
        return Response(status_code=status.HTTP_503_SERVICE_UNAVAILABLE)

    try:
        event = runtime.gateway.verify_webhook(await request.body(), request.headers)
    except WebhookRejectedError:
        # One response for a forged signature and for a malformed body. Neither came
        # from the processor, and distinguishing them would only help whoever sent them.
        logger.warning("Payment webhook signature verification failed")
        return Response(status_code=status.HTTP_400_BAD_REQUEST)

    accounts = runtime_of(request)
    envelope = event.envelope
    stored = True
    try:
        async with accounts.database.session() as session:
            session.add(
                StripeEvent(
                    stripe_event_id=event.event_id,
                    event_type=event.event_type,
                    # §19.2 asks for the envelope as sent, and this is it, but for an account
                    # already erased: its payments are kept and its details are not (§4.6).
                    payload=(
                        payment_events.without_person(envelope)
                        if await payment_events.about_an_erased_account(session, envelope)
                        else envelope
                    ),
                )
            )
    except IntegrityError:
        # The primary key did its job: this is a redelivery. Acknowledged, not retried.
        stored = False
        logger.info("Payment event redelivered", extra={"stripe_event_id": event.event_id})

    if stored:
        await _dispatch(runtime.queue, runtime.queue_of, event.event_id)
    return Response(status_code=status.HTTP_200_OK)


@router.post(StripeGateway.WEBHOOK_PATH, summary="Stripe webhook receiver", include_in_schema=False)
async def receive_webhook(request: Request) -> Response:
    """Stripe's webhooks (`_receive`).

    `include_in_schema=False` because this is Stripe's endpoint, not a client's: it takes
    no bearer token, its body shape is Stripe's, and publishing it in the API schema
    would advertise a route no client should ever call.
    """
    return await _receive(request, StripeGateway)


@router.post(
    DodoGateway.WEBHOOK_PATH, summary="Dodo Payments webhook receiver", include_in_schema=False
)
async def receive_dodo_webhook(request: Request) -> Response:
    """Dodo Payments' webhooks (`_receive`); out of the schema for `receive_webhook`'s reason."""
    return await _receive(request, DodoGateway)


async def _dispatch(
    queue: ArqRedis | None, queue_of: Callable[[str], str] | None, event_id: str
) -> None:
    """Hand a persisted event to a worker (§19.2).

    **A failed dispatch is logged and swallowed, never surfaced.** The row is already
    durable and `processed_at IS NULL` is the real queue — the scheduled sweeper picks up
    anything a dispatch dropped. Returning an error to Stripe here would ask it to
    redeliver an event that is safely stored, which is the opposite of what persisting
    first bought.
    """
    if queue is None or queue_of is None:
        return
    try:
        await queue.enqueue_job(
            PROCESS_STRIPE_EVENT,
            event_id,
            _job_id=f"stripe:{event_id}",
            _queue_name=queue_of(PROCESS_STRIPE_EVENT),
        )
    except Exception:
        logger.warning(
            "Payment event dispatch failed; the sweeper will collect it",
            extra={"stripe_event_id": event_id},
        )
