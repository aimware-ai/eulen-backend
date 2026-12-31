"""The administrative surface's accounts: find one, read it, and act on its plan (§19.7).

Joins the machine-only surface `billing.admin` opened (§19.6): outside `/v1` and the published
schema, signed with the operator secret over the whole request, refused where `ADMIN_API_SECRET`
is absent. It is what the staff console (`eulen.console`) calls, with the signed-in staff member
as `operator`.

**Two reads.** Accounts by the address they sign in with, and one account whole: who it is, the
plan it is on and who pays, its usage as its own meters show it, and the history of its plan, its
grants and the renewals staff stopped. A deleted account can be read, never acted on.

**Three acts on a plan**, each naming the operator and what they relied on:

- **Grant** Plus, Pro or Max free, until a date or until revoked (`accounts.grants`). Refused
  while anybody pays for the account's plan. This module asks the one question `accounts` cannot:
  whether Stripe still runs a subscription for the account's customer that the plan row does not
  show. A grant on top of one would leave a card charged beside a free plan, so it is refused,
  and so is a grant where Stripe could not be asked.
- **Revoke** a grant: access ends at once.
- **Stop a card plan renewing**: Stripe ends it at its period end; the person keeps what they
  paid for and nothing is refunded. A plan an institution pays for is not staff's to stop here.

**Stripe is asked outside any transaction**, and what was decided is asked again under the plan's
lock before it is written: a checkout that completed, or a key redeemed, while Stripe was
answering is seen.

**A refusal says why, to a person.** Its `detail` is `{"code", "message"}`: a code the console
can switch on, and a sentence a staff member can act on.

**Every act can be sent again.** One that finds nothing to do answers `changed: false`.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Final, Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import grants
from eulen.accounts.capabilities import Payer, UsageResponse, payer_of, usage_snapshot
from eulen.accounts.dependencies import AccountsRuntime, runtime_of
from eulen.accounts.grants import GrantRefusedError, Refusal, UnknownAccountError
from eulen.accounts.institutions import InstitutionSeat, institution_of
from eulen.accounts.models import Language, Role, User
from eulen.accounts.subscriptions import (
    BillingInterval,
    EntitlementSnapshot,
    PlanGrant,
    Subscription,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    personal_plan_in_force,
    resolve,
)
from eulen.billing.admin import Evidence, Operator, SignedRequest
from eulen.billing.gateway import (
    PaymentGateway,
    ProcessorNotConfiguredError,
    ProcessorUnavailableError,
)
from eulen.billing.models import PlanRenewalStop
from eulen.billing.runtime import billing_runtime
from eulen.data.base import shown, unknown_label

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/internal/v1/admin/accounts", tags=["internal"], include_in_schema=False)

LOOKUP_LIMIT: Final = 50
"""Accounts one lookup returns. An address is not unique (`User.email`), and the accounts a
person deleted keep theirs, so one address can name several; this bounds a typo's answer."""

PLAN_HISTORY_LIMIT: Final = 50
"""Plan changes an overview carries, newest first: what staff read to see how an account came
to be on its plan. The whole history is in the account's export (§25.4)."""


class Refused(StrEnum):
    """Why a request to this surface was refused: the `code` of its `detail`."""

    ACCOUNT_NOT_FOUND = "account_not_found"
    CARD_PLAN_IN_FORCE = "card_plan_in_force"
    SEAT_IN_FORCE = "seat_in_force"
    STRIPE_SUBSCRIPTION_LIVE = "stripe_subscription_live"
    STRIPE_UNAVAILABLE = "stripe_unavailable"
    NO_CARD_PLAN = "no_card_plan"
    EXPIRY_NOT_IN_FUTURE = "expiry_not_in_future"


def _refused(status_code: int, code: Refused, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code.value, "message": message})


def _not_found() -> HTTPException:
    return _refused(status.HTTP_404_NOT_FOUND, Refused.ACCOUNT_NOT_FOUND, "No account has this id.")


def _deleted() -> HTTPException:
    return _refused(
        status.HTTP_404_NOT_FOUND,
        Refused.ACCOUNT_NOT_FOUND,
        "This account was deleted. It can be read, and nothing about it can be changed.",
    )


def _stripe_unavailable(message: str) -> HTTPException:
    return _refused(status.HTTP_503_SERVICE_UNAVAILABLE, Refused.STRIPE_UNAVAILABLE, message)


_GRANT_REFUSALS: Final[dict[Refusal, tuple[int, Refused, str]]] = {
    Refusal.CARD_PLAN_IN_FORCE: (
        status.HTTP_409_CONFLICT,
        Refused.CARD_PLAN_IN_FORCE,
        "This account pays for its plan by card, so a free plan would hide one that goes on "
        "charging. Stop the plan's renewal and grant once it has ended, or have the person "
        "cancel it.",
    ),
    Refusal.SEAT_IN_FORCE: (
        status.HTTP_409_CONFLICT,
        Refused.SEAT_IN_FORCE,
        "This account is on a seat its institution still pays for. A plan can be granted once "
        "the seat's term has ended.",
    ),
    Refusal.CUSTOMER_CHANGED: (
        status.HTTP_503_SERVICE_UNAVAILABLE,
        Refused.STRIPE_UNAVAILABLE,
        "The account's billing details changed while the payment processor was being asked "
        "about them, so nothing was granted. Send the request again.",
    ),
}
"""What a staff member is told for each reason `accounts.grants` refuses a grant.

A customer that changed mid-request is answered as Stripe being unavailable: Stripe was not asked
about the customer now on file, and asking again is the remedy for both."""


# --------------------------------------------------------------------------- requests ---


class ActRequest(BaseModel):
    """Who is acting, and on what."""

    model_config = ConfigDict(extra="forbid")

    operator: Operator
    """The staff member, as the console names them: the address they signed in with."""

    evidence: Evidence
    """The ticket, decision or reason the act answers. Recorded; the person never sees it."""


class GrantRequest(ActRequest):
    """Give an account a paid plan free (§19.7)."""

    tier: Literal[Tier.PLUS, Tier.PRO, Tier.MAX]
    """The plan granted. Idle is nobody's to grant: it is what an account is on without one."""

    expires_at: AwareDatetime | None
    """When the grant ends by itself, or null for one that lasts until it is revoked. Stated,
    never defaulted, and with an offset, so it names one instant wherever the operator is."""


# -------------------------------------------------------------------------- responses ---


class AccountSummaryResponse(BaseModel):
    """An account as a lookup lists it: enough to tell which one is meant."""

    model_config = ConfigDict(frozen=True)

    user_id: uuid.UUID
    email: str
    display_name: str | None
    created_at: datetime
    suspended_at: datetime | None
    """When staff suspended it (§5.8), or null."""

    closed_at: datetime | None
    """When staff closed it (§5.8), or null."""

    deleted_at: datetime | None
    """When the person deleted it (§4.6), or null. A deleted account keeps its address until it
    is erased and can no longer sign in with it."""


class AccountResponse(AccountSummaryResponse):
    """Who the account is."""

    email_verified_at: datetime | None
    role: Role | None
    preferred_language: Language


class PlanResponse(BaseModel):
    """The plan the account is on, from its `subscriptions` row."""

    model_config = ConfigDict(frozen=True)

    tier: Tier
    """The plan the account holds. On a `paused` plan it is the one a resume restores, and what
    the account may use meanwhile is Idle's (§19.5)."""

    status: SubscriptionStatus
    payer: Payer
    """Who pays: the person's card, an institution, nobody because staff granted it, or nobody
    at all. The same answer the account's own plan surface gives (`capabilities.payer_of`)."""

    billing_interval: BillingInterval | None
    current_period_end: datetime | None
    """When the paid period ends; on a seat, the seat's paid-through date; on a granted plan,
    when the grant ends, or null where it has no end."""

    ends_at_period_end: bool
    """Whether a card plan is set to end at `current_period_end` instead of renewing. Written
    from Stripe's own event, so it turns true shortly after a renewal is stopped, not with it."""

    institution_id: uuid.UUID | None
    institution_name: str | None
    """The institution whose seat is the account's plan; null on every other plan."""

    stripe_customer_id: str | None
    stripe_subscription_id: str | None


class GrantResponse(BaseModel):
    """A plan staff gave the account free."""

    model_config = ConfigDict(frozen=True)

    grant_id: uuid.UUID
    tier: Tier
    expires_at: datetime | None
    """When it ends by itself; null for one that lasts until revoked."""

    granted_by: str
    reason: str
    granted_at: datetime


class GrantRecordResponse(GrantResponse):
    """A grant in the account's history, with how it ended."""

    ended_at: datetime | None
    """Null while the grant is open."""

    end_cause: str | None
    """`revoked`, `expired` or `replaced` (`GrantEndCause`); null while the grant is open."""

    ended_by: str | None
    """The staff member who revoked it or gave the grant that replaced it; null where no one
    did: it expired, the person took another plan, or they deleted the account."""

    end_reason: str | None


class PlanChangeResponse(BaseModel):
    """One change of plan (`entitlement_snapshots`).

    Each value may be `unknown`: one a later release wrote, read after a rollback to this one.
    The row is shown rather than dropped or failed on, so the history stays whole, and the
    `unknown_…` field beside it carries what was stored (null otherwise).
    """

    model_config = ConfigDict(frozen=True)

    at: datetime
    from_tier: Tier | Literal["unknown"]
    unknown_from_tier: str | None
    to_tier: Tier | Literal["unknown"]
    unknown_to_tier: str | None
    from_status: SubscriptionStatus | Literal["unknown"]
    unknown_from_status: str | None
    to_status: SubscriptionStatus | Literal["unknown"]
    unknown_to_status: str | None
    reason: TransitionReason | Literal["unknown"]
    unknown_reason: str | None


class RenewalStopResponse(BaseModel):
    """One time staff had Stripe stop the account's card plan renewing."""

    model_config = ConfigDict(frozen=True)

    stop_id: uuid.UUID
    stripe_subscription_id: str
    stopped_by: str
    reason: str
    stopped_at: datetime


class AccountOverviewResponse(BaseModel):
    """One account as staff read it."""

    model_config = ConfigDict(frozen=True)

    account: AccountResponse
    plan: PlanResponse
    grant: GrantResponse | None
    """The grant the account is on, or null."""

    usage: UsageResponse
    """What `GET /v1/usage` answers the account itself: the same builder, so staff and the
    person read the same figures."""

    plan_history: tuple[PlanChangeResponse, ...]
    """Newest first, the most recent `PLAN_HISTORY_LIMIT`."""

    grants: tuple[GrantRecordResponse, ...]
    """Every grant the account was given, newest first."""

    renewal_stops: tuple[RenewalStopResponse, ...]
    """Every renewal staff stopped, newest first."""


class PlanActResponse(BaseModel):
    """What an act did, and the account as it now stands."""

    model_config = ConfigDict(frozen=True)

    changed: bool
    """False for an act that found nothing to do: the same grant again, no grant to revoke, a
    plan already set to end."""

    account: AccountOverviewResponse


# ------------------------------------------------------------------------------ reads ---


@router.get("", summary="Accounts by the address they sign in with", dependencies=[SignedRequest])
async def find_accounts(
    request: Request,
    email: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=3, max_length=320), Query()
    ],
) -> list[AccountSummaryResponse]:
    """Every account whose address is exactly `email`, compared without case, newest first.

    Exact, never a search: staff answer a person who wrote in from an address, and a partial
    match would list strangers. Deleted accounts are listed and marked, because "it was deleted
    in March" is an answer too. Empty where nothing matches.
    """
    async with runtime_of(request).database.session() as session:
        users = await session.scalars(
            select(User)
            .where(func.lower(User.email) == func.lower(email))
            .order_by(User.created_at.desc(), User.id)
            .limit(LOOKUP_LIMIT)
        )
        return [_summary(user) for user in users]


@router.get(
    "/{user_id}", summary="One account, its plan and its history", dependencies=[SignedRequest]
)
async def read_account(request: Request, user_id: uuid.UUID) -> AccountOverviewResponse:
    """What staff read before acting, and what every act answers with."""
    return await _overview(runtime_of(request), user_id)


# ------------------------------------------------------------------------------- acts ---


@router.post(
    "/{user_id}/plan/grant", summary="Give an account a plan free", dependencies=[SignedRequest]
)
async def grant_plan(request: Request, user_id: uuid.UUID, body: GrantRequest) -> PlanActResponse:
    """Put the account on `tier` free, until `expires_at` or until revoked (§19.7).

    A grant on an account already on one replaces it. The same plan until the same date is a
    repeat: it changes nothing, and Stripe is not asked again for it.
    """
    accounts = runtime_of(request)
    now = datetime.now(UTC)
    if body.expires_at is not None and body.expires_at <= now:
        raise _refused(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            Refused.EXPIRY_NOT_IN_FUTURE,
            "A grant ends in the future, or has no end.",
        )
    async with accounts.database.session() as session:
        await _live_account(session, user_id)
        subscription = await resolve(session, user_id)
        repeat = grants.is_repeat(
            await grants.open_grant(session, user_id), tier=body.tier, expires_at=body.expires_at
        )
        refused = None if repeat else await grants.refusal(session, subscription, now=now)
        customer_id = subscription.stripe_customer_id
    if refused is not None:
        raise _refused(*_GRANT_REFUSALS[refused])

    changed = False
    if not repeat:
        if customer_id is not None:
            await _nothing_live_at_stripe(billing_runtime(request).gateway, customer_id)
        try:
            async with accounts.database.session() as session:
                changed = await grants.grant(
                    session,
                    user_id,
                    tier=body.tier,
                    expires_at=body.expires_at,
                    operator=body.operator,
                    reason=body.evidence,
                    stripe_customer_asked=customer_id,
                    now=now,
                )
        except UnknownAccountError as error:
            raise _deleted() from error
        except GrantRefusedError as error:
            raise _refused(*_GRANT_REFUSALS[error.refusal]) from error
    return PlanActResponse(changed=changed, account=await _overview(accounts, user_id))


async def _nothing_live_at_stripe(gateway: PaymentGateway, customer_id: str) -> None:
    """Refuse a grant while Stripe still runs a subscription for the account's customer, or
    cannot say (§19.7).

    Reached only where the plan row shows no card plan in force, so any subscription Stripe
    still runs is one this backend does not know to be the account's plan: an event that never
    arrived, or a subscription made outside Eulen. Granted over, it would go on charging.
    """
    try:
        live = await gateway.live_subscriptions(customer_id)
    except ProcessorNotConfiguredError as error:
        raise _stripe_unavailable(
            "This account has a customer at the payment processor, and this deployment has no "
            "key to ask about it with. Nothing was granted."
        ) from error
    except ProcessorUnavailableError as error:
        logger.warning(
            "The processor could not say what a customer is subscribed to; a grant was refused",
            extra={"stripe_error": str(error)},
        )
        raise _stripe_unavailable(
            "The payment processor could not be asked whether this account still has a "
            "subscription, so nothing was granted. Try again in a minute."
        ) from error
    if live:
        raise _refused(
            status.HTTP_409_CONFLICT,
            Refused.STRIPE_SUBSCRIPTION_LIVE,
            "The payment processor still runs a subscription for this account's customer "
            f"({', '.join(live)}) that Eulen does not show as its plan. Granting now would leave "
            "a card charged beside a free plan. Cancel it there, or wait for it to end, and "
            "grant again.",
        )


@router.post(
    "/{user_id}/plan/grant/revoke",
    summary="End an account's free plan",
    dependencies=[SignedRequest],
)
async def revoke_grant(request: Request, user_id: uuid.UUID, body: ActRequest) -> PlanActResponse:
    """End the account's grant now (§19.7): it returns to the seat it holds, if its institution
    still pays for one, and otherwise has Idle's access, paused on a seat whose term has passed
    or on Idle (`grants`). Nothing it holds is touched."""
    accounts = runtime_of(request)
    try:
        async with accounts.database.session() as session:
            await _existing_account(session, user_id)
            changed = await grants.revoke(
                session,
                user_id,
                operator=body.operator,
                reason=body.evidence,
                now=datetime.now(UTC),
            )
    except UnknownAccountError as error:
        raise _deleted() from error
    return PlanActResponse(changed=changed, account=await _overview(accounts, user_id))


@router.post(
    "/{user_id}/plan/renewal/stop",
    summary="Stop an account's card plan renewing",
    dependencies=[SignedRequest],
)
async def stop_renewal(request: Request, user_id: uuid.UUID, body: ActRequest) -> PlanActResponse:
    """Have Stripe end the account's card plan when its paid period does (§19.7).

    The person keeps the period they paid for and nothing is refunded. **Nothing is written to
    the plan here**: Stripe says the plan is set to end, in its own event, and
    `ends_at_period_end` follows that. What is recorded is that staff asked, and only once
    Stripe has answered: a refusal, or no answer, records nothing and says so.
    """
    accounts = runtime_of(request)
    async with accounts.database.session() as session:
        await _live_account(session, user_id)
        subscription = await resolve(session, user_id)
        subscription_id = subscription.stripe_subscription_id
        if subscription_id is None or not personal_plan_in_force(subscription):
            raise _refused(
                status.HTTP_409_CONFLICT,
                Refused.NO_CARD_PLAN,
                _NO_CARD_PLAN[payer_of(subscription)],
            )
        already = subscription.ends_at_period_end

    if not already:
        try:
            # A key of its own for every request: Stripe replays the answer it saved under a
            # key, so a repeat under the first one's could only ever fail the way it did.
            stopped = await billing_runtime(request).gateway.end_at_period_end(
                subscription_id,
                idempotency_key=f"staff-renewal-stop:{subscription_id}:{uuid.uuid4().hex}",
            )
        except ProcessorNotConfiguredError as error:
            raise _stripe_unavailable(
                "This deployment has no payment processor key, so the plan's renewal was not "
                "stopped."
            ) from error
        if not stopped:
            raise _stripe_unavailable(
                "The payment processor did not confirm that the plan will end, so nothing was "
                "recorded and the plan still renews. Try again in a minute."
            )
        async with accounts.database.session() as session:
            session.add(
                PlanRenewalStop(
                    user_id=user_id,
                    stripe_subscription_id=subscription_id,
                    stopped_by=body.operator,
                    reason=body.evidence,
                )
            )
        logger.info(
            "Staff stopped a card plan's renewal",
            extra={"user_id": str(user_id), "operator": body.operator},
        )
    return PlanActResponse(changed=not already, account=await _overview(accounts, user_id))


_NO_CARD_PLAN: Final[dict[Payer, str]] = {
    Payer.INSTITUTION: (
        "This account's plan is paid for by its institution, and is not staff's to end here. "
        "An institution's term is changed on the institution."
    ),
    Payer.GRANT: "This account is on a granted plan, which has no renewal. Revoke the grant.",
    Payer.NONE: "This account has no card plan in force, so there is no renewal to stop.",
}
"""What a staff member is told where there is no card plan to stop, by who pays instead."""


# ---------------------------------------------------------------------------- helpers ---


async def _existing_account(session: AsyncSession, user_id: uuid.UUID) -> User:
    user = await session.get(User, user_id)
    if user is None:
        raise _not_found()
    return user


async def _live_account(session: AsyncSession, user_id: uuid.UUID) -> User:
    """The account, refusing one that does not exist or that the person deleted: a deleted
    account's plan has ended, and nothing about it is staff's to change."""
    user = await _existing_account(session, user_id)
    if user.deleted_at is not None:
        raise _deleted()
    return user


def _summary(user: User) -> AccountSummaryResponse:
    return AccountSummaryResponse(
        user_id=user.id,
        email=user.email,
        display_name=user.display_name,
        created_at=user.created_at,
        suspended_at=user.suspended_at,
        closed_at=user.closed_at,
        deleted_at=user.deleted_at,
    )


async def _overview(accounts: AccountsRuntime, user_id: uuid.UUID) -> AccountOverviewResponse:
    """The account whole, read in one transaction so its parts describe one moment."""
    async with accounts.database.session() as session:
        user = await _existing_account(session, user_id)
        subscription = await resolve(session, user_id)
        history = await grants.history(session, user_id)
        changes = await session.scalars(
            select(EntitlementSnapshot)
            .where(EntitlementSnapshot.user_id == user_id)
            .order_by(
                EntitlementSnapshot.created_at.desc(),
                EntitlementSnapshot.at.desc(),
                EntitlementSnapshot.id,
            )
            .limit(PLAN_HISTORY_LIMIT)
        )
        stops = await session.scalars(
            select(PlanRenewalStop)
            .where(PlanRenewalStop.user_id == user_id)
            .order_by(PlanRenewalStop.created_at.desc(), PlanRenewalStop.id)
        )
        return AccountOverviewResponse(
            account=AccountResponse(
                **_summary(user).model_dump(),
                email_verified_at=user.email_verified_at,
                role=user.role,
                preferred_language=user.preferred_language,
            ),
            plan=await _plan(session, subscription),
            grant=next((_grant(row) for row in history if row.ended_at is None), None),
            usage=await usage_snapshot(accounts.credits, session, subscription, datetime.now(UTC)),
            plan_history=tuple(
                PlanChangeResponse(
                    at=change.at,
                    from_tier=shown(change.from_tier),
                    unknown_from_tier=unknown_label(change.from_tier),
                    to_tier=shown(change.to_tier),
                    unknown_to_tier=unknown_label(change.to_tier),
                    from_status=shown(change.from_status),
                    unknown_from_status=unknown_label(change.from_status),
                    to_status=shown(change.to_status),
                    unknown_to_status=unknown_label(change.to_status),
                    reason=shown(change.reason),
                    unknown_reason=unknown_label(change.reason),
                )
                for change in changes
            ),
            grants=tuple(
                GrantRecordResponse(
                    **_grant(row).model_dump(),
                    ended_at=row.ended_at,
                    end_cause=row.end_cause,
                    ended_by=row.ended_by,
                    end_reason=row.end_reason,
                )
                for row in history
            ),
            renewal_stops=tuple(
                RenewalStopResponse(
                    stop_id=stop.id,
                    stripe_subscription_id=stop.stripe_subscription_id,
                    stopped_by=stop.stopped_by,
                    reason=stop.reason,
                    stopped_at=stop.created_at,
                )
                for stop in stops
            ),
        )


async def _plan(session: AsyncSession, subscription: Subscription) -> PlanResponse:
    payer = payer_of(subscription)
    institution_id: uuid.UUID | None = None
    institution_name: str | None = None
    seat_id = subscription.institution_seat_id
    if payer is Payer.INSTITUTION and seat_id is not None:
        seat = await session.get(InstitutionSeat, seat_id)
        if seat is not None and seat.redeemed_by_user_id == subscription.user_id:
            institution = await institution_of(session, seat)
            institution_id, institution_name = institution.id, institution.name
    return PlanResponse(
        tier=subscription.tier,
        status=subscription.status,
        payer=payer,
        billing_interval=subscription.billing_interval,
        current_period_end=subscription.current_period_end,
        ends_at_period_end=payer is Payer.CARD and subscription.ends_at_period_end,
        institution_id=institution_id,
        institution_name=institution_name,
        stripe_customer_id=subscription.stripe_customer_id,
        stripe_subscription_id=subscription.stripe_subscription_id,
    )


def _grant(row: PlanGrant) -> GrantResponse:
    return GrantResponse(
        grant_id=row.id,
        tier=row.tier,
        expires_at=row.expires_at,
        granted_by=row.granted_by,
        reason=row.reason,
        granted_at=row.created_at,
    )
