"""The machine-only administrative surface: institutional provisioning and the lifecycle
after it (§19.6, §25.4, §32.100, §32.101).

**This is one capability of an administrative surface, not the whole of one.** Seat
provisioning is what Phase 4 needs; nothing here claims to be the complete admin
interface, and later administrative operations join this surface rather than inventing a
second one.

**Why it exists at all.** §19.6 makes institutional signup sales-assisted only and is
explicit that **no institutional checkout endpoint exists in this backend**. But seats
have to be minted somewhere: a deal closes, and someone has to produce N activation keys
for an institution. That someone is an operator's tooling, not a student's browser, so
the surface is machine-only, sits outside `/v1`, and is authenticated by a signed request
rather than by a bearer token.

**Four properties, each load-bearing:**

1. **Outside `/v1`, and out of the published schema.** It is not product API. A route a
   client could discover is a route a client will eventually call.
2. **Signed requests, not bearer tokens, and a signature means one request.** HMAC-SHA256 over
   the timestamp, the method, the path and query, and the raw body
   (`eulen.security.signed_requests`). §23.2's body-only material was reused here first, and
   it let a captured `…/institutions/A/renew` be replayed against institution B for the rest
   of its window (founder, 2026-10-22).
3. **Constant-time comparison, and a timestamp window.** A signature checked with `==`
   leaks its own prefix; a signature with no timestamp window is a replay away from
   minting a second seat pool.
4. **Absent secret means unavailable, never open** (§32.44, §21.1). A deployment that
   performs no administrative operations carries no credential that mints paid
   subscriptions, and every request to this surface is refused there.

**The plaintext keys are returned exactly once**, in the provisioning response. They are
stored hashed (§19.6) and there is no endpoint that reads them back — a lost list is answered
with new keys for the seats nobody has redeemed, and the old ones stop working.

**An institution writes in for more seats, or with a lost list, and an operator acts here**
(founders, 2026-12-21). Sales are assisted, so its own admin has no route that mints a key.
Adding states the pool's new total, so a repeated request mints nothing; added seats end with the
rest. No route takes a seat back from a student: it is theirs until the term ends.

**The lapse authority is this surface** (§32.100: founder, 2026-10-22), not the
institution's own admin account — a customer must not be able to suspend its students
without Eulen. `lapse` stops new redemptions at once; `renew` extends every seat's
paid-through, reinstates a lapsed institution and resumes the holders its seats' end had
paused; the read returns the institution's whole history. Every change names the operator
and the evidence they acted on, because institutional money may arrive by invoice, transfer
or cash, and the record of a human decision is what an audit reads afterwards.

**The institution's one admin account is designated here too** (§19.6), by the address the
person signs in with — provisioning can name the admin only if the account already exists, and
the person who will run the institution's page usually signs up after the deal closes. It is an
authorization grant (that account sees every seat holder's address and usage), so it takes the
same signature, operator and evidence as a lapse, and is recorded the same way.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Final, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.dependencies import runtime_of
from eulen.accounts.institutions import (
    AccountNotFoundError,
    DesignationConflictError,
    Institution,
    InstitutionEvent,
    InstitutionEventKind,
    InstitutionSeat,
    InstitutionStatus,
    IssuedKeys,
    SeatStatus,
    add_seats,
    designate_admin,
    discount_for,
    lapse,
    provision,
    renew,
    replace_keys,
)
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Tier
from eulen.data.base import shown, unknown_label
from eulen.security.signed_requests import operator_signature

router = APIRouter(prefix="/internal/v1/admin", tags=["internal"], include_in_schema=False)

UNPRICED_DETAIL = (
    "No chat model is priced on this deployment, so the cost ceiling that limits a seat's "
    "discount cannot be computed. Configure INFERENCE_MODEL with a catalogued price and retry; "
    "nothing was quoted or provisioned."
)
"""What an operator is told when the discount limit cannot be computed (`_discount_limit`)."""


def _discount_limit(request: Request, tier: Tier) -> Decimal:
    """The largest discount a seat on `tier` may carry inside its plan's ceiling (§32.107).

    The ceiling is sized from the served chat model's price, so a deployment serving no model,
    or one with no catalogued price today, cannot say how far a seat may be discounted. That is
    refused as unavailable (`503`) rather than answered with no limit: a seat sold past the
    ceiling is what the limit exists to prevent, and an operator can configure the model and
    retry.
    """
    limit = runtime_of(request).credits.seat_discount_limit(tier, datetime.now(UTC))
    if limit is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=UNPRICED_DETAIL)
    return limit


Operator = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
"""Who is acting, as the operator's tooling names them. Recorded on the institution's
history (`institution_events.actor`); the signature is what attests it."""

MAX_SEATS: Final = 10_000
"""The largest pool one institution may hold: a bound on a typo, and on one request's work."""

Evidence = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
"""What the operator relied on — the contract, invoice, transfer reference or receipt, and
why. Required on every change: it is the part of the record an audit most needs."""


class ProvisionRequest(BaseModel):
    """Create an institution and mint its seats (§19.6)."""

    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    tier: Tier
    """Plus, Pro or Max — one tier per institution, not a mix. Idle is refused."""

    seats: int = Field(gt=0, le=MAX_SEATS)
    discount: float | None = Field(default=None, ge=0, lt=1)
    """A negotiated rate, or absent to take the schedule's band.

    Present only because §19.6's top band is "up to 35–40% negotiable", which is a
    negotiating position rather than a computable number. It is validated against the
    band's floor, so a typo cannot record a worse deal than the schedule would have
    offered on its own.
    """

    paid_through: AwareDatetime
    """The contract's term end: the instant every seat is paid until (§32.101). Stated, not
    assumed — a term can follow an academic calendar rather than the day the deal closed —
    and with an offset, so it names one instant wherever the operator is."""

    operator: Operator
    evidence: Evidence

    institution_id: uuid.UUID | None = None
    """The institution's id, chosen by the operator so that a lost answer can be recovered from:
    a repeat under it is refused, and the institution is read by it. Absent, one is made."""

    admin_user_id: uuid.UUID | None = None
    """The one designated admin account (§19.6), if it already exists."""

    stripe_customer_id: str | None = Field(
        default=None, max_length=255, pattern=r"^cus_[A-Za-z0-9]+$"
    )
    """The Stripe customer the lump seat-pool invoice is raised against, or absent for a deal
    paid outside Stripe. An identifier only — the invoice and its amount live in Stripe
    (§19.2). Bounded at 255, the ceiling this codebase puts on third-party identifiers
    (`library_router`'s filename and mime), and shaped like a customer id, because the
    webhook path matches events to an institution by it (§32.101) and a value that is not
    one would match nothing while looking as though it did."""


class LapseRequest(BaseModel):
    """Mark an institution lapsed: new redemptions stop at once (§32.100)."""

    model_config = ConfigDict(extra="forbid")

    operator: Operator
    evidence: Evidence


class RenewRequest(BaseModel):
    """Extend an institution's term, reinstating it if it had lapsed (§32.100, §32.101)."""

    model_config = ConfigDict(extra="forbid")

    paid_through: AwareDatetime
    """The new term end, for every seat. Refused if it has passed or would shorten the term."""

    operator: Operator
    evidence: Evidence


class SeatsRequest(BaseModel):
    """Grow an institution's pool during its term (§19.6)."""

    model_config = ConfigDict(extra="forbid")

    seats: int = Field(gt=0, le=MAX_SEATS)
    """How many seats the institution has in all once this is done — the new total, never the
    number to add, so a repeated request cannot add them twice."""

    discount: float | None = Field(default=None, ge=0, lt=1)
    """What the added seats were sold at, or absent to take the schedule's band for the new
    total. Bounded as a provisioning's is; seats already sold keep their own."""

    operator: Operator
    evidence: Evidence


class ReplaceKeysRequest(BaseModel):
    """Issue new keys for seats nobody has redeemed; their old keys stop working (§19.6)."""

    model_config = ConfigDict(extra="forbid")

    event_id: uuid.UUID | None = None
    """Only the seats this provisioning or addition minted, by its `event_id` in the history —
    for a list that never arrived, while keys from another are already with students. Absent for
    every unredeemed seat."""

    operator: Operator
    evidence: Evidence


class DesignateAdminRequest(BaseModel):
    """Make an account the institution's one admin, or move the role to it (§19.6)."""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=320, pattern=r"^[^@\s]+@[^@\s]+$")
    """The address the admin signs in with, matched case-insensitively against live accounts.
    Bounded at 320, the longest address the mail standards allow; shaped only enough to refuse
    what cannot be one — the match against an account is the real check."""

    operator: Operator
    evidence: Evidence


class InstitutionEventResponse(BaseModel):
    """One row of an institution's history (`institution_events`)."""

    model_config = ConfigDict(frozen=True)

    event_id: uuid.UUID
    """The row's id: what a key replacement names to reach only the seats this event minted."""

    kind: InstitutionEventKind | Literal["unknown"]
    """What the row records, or `unknown` for a kind this release does not know: a row a later
    release wrote, read after a rollback to this one. Shown rather than dropped or failed on, so
    the history stays whole; `unknown_kind` says what was stored."""

    unknown_kind: str | None
    """The stored kind exactly as it is, when `kind` is `unknown`; null otherwise."""

    admin_user_id: uuid.UUID | None
    """On a designation, the account it made the admin; on a provisioning, the admin it named, if
    any. Null on every other kind, on a row recorded before the history named accounts, and once
    the account is gone."""

    admin_email: str | None
    """The address on `admin_user_id`'s account as it is stored now, not when the row was
    written. A deleted account keeps its address but can no longer sign in with it; read
    `admin_deleted` before treating it as a live account."""

    admin_deleted: bool | None
    """Whether `admin_user_id`'s account is deleted (§4.6); null when the row names no account."""

    previous_admin_user_id: uuid.UUID | None
    """On a designation, the account that stopped being the admin by it — null when there was
    none, always null on a provisioning, and in the same cases `admin_user_id` is."""

    previous_admin_email: str | None
    """The address on `previous_admin_user_id`'s account as it is stored now; see
    `previous_admin_deleted`."""

    previous_admin_deleted: bool | None
    """Whether `previous_admin_user_id`'s account is deleted; null when the row names none."""

    from_status: InstitutionStatus | Literal["unknown"] | None
    """The status the row moved the institution from, null where it records no move from one,
    or `unknown` for a status this release does not know (a row a later release wrote, read
    after a rollback); `unknown_from_status` then says what was stored."""

    unknown_from_status: str | None
    """The stored status exactly as it is, when `from_status` is `unknown`; null otherwise."""

    to_status: InstitutionStatus | Literal["unknown"]
    """The status the row left the institution in, or `unknown` as `from_status` is."""

    unknown_to_status: str | None
    """The stored status exactly as it is, when `to_status` is `unknown`; null otherwise."""

    paid_through: datetime | None

    seats: int | None
    """How many seats the event issued keys for: minted by a provisioning or an addition, or
    given new keys by a replacement. Null on every other kind, and on a provisioning recorded
    before the history carried it."""

    discount: float | None
    """What the seats a provisioning or an addition minted were sold at; null as `seats` is, and
    on a replacement, which sells nothing."""

    actor: str | None
    evidence: str | None
    stripe_event_id: str | None
    stripe_invoice_id: str | None
    at: datetime


class InstitutionSummaryResponse(BaseModel):
    """An institution as the list of them shows it: its standing and its seats."""

    model_config = ConfigDict(frozen=True)

    institution_id: uuid.UUID
    name: str
    tier: Tier
    status: InstitutionStatus
    seats: int
    seats_redeemed: int
    paid_through: datetime | None
    """The latest seat's paid-through — the term a renewal has to extend."""

    admin_email: str | None
    """The address on the designated admin's account as it is stored now, or null while none
    is designated. A deleted account keeps its address but cannot sign in; see
    `admin_deleted`."""

    admin_deleted: bool | None
    """Whether the designated admin's account is deleted (§4.6) — it still holds the role on
    the institution's row, but nobody can sign in to use it. Null while none is designated."""


class InstitutionResponse(InstitutionSummaryResponse):
    """An institution as an operator reads it: its standing, its seats, and its history."""

    events: tuple[InstitutionEventResponse, ...]
    """Oldest first. An institution's history grows by a provisioning, a renewal a year and
    the invoices around them, so it is returned whole rather than paged."""


class LifecycleResponse(BaseModel):
    """What a lapse or a renewal did, and the institution as it now stands."""

    model_config = ConfigDict(frozen=True)

    changed: bool
    """False for a repeated request that found nothing to change — a lapse of a lapsed
    institution, or a renewal to the term it already holds — which records nothing."""

    holders_resumed: int
    """Holders a renewal put back on their seat after its end had paused them."""

    institution: InstitutionResponse


class IssuedKeysResponse(BaseModel):
    """What an addition or a replacement did: its new keys, returned once, and the institution as
    it now stands."""

    model_config = ConfigDict(frozen=True)

    changed: bool
    """False when there was nothing to do — the pool is already that size, or no seat in scope is
    unredeemed — which issues and records nothing."""

    activation_keys: tuple[str, ...]
    """Plaintext, and returned only here, as a provisioning's are."""

    institution: InstitutionResponse


class DesignationResponse(BaseModel):
    """What a designation did, and the institution as it now stands."""

    model_config = ConfigDict(frozen=True)

    changed: bool
    """False when the account was already the admin, which records nothing."""

    institution: InstitutionResponse


class ProvisionResponse(BaseModel):
    """The provisioned institution, and its keys — returned once."""

    model_config = ConfigDict(frozen=True)

    institution_id: uuid.UUID
    tier: Tier
    seats: int
    discount: float
    activation_keys: tuple[str, ...]
    """Plaintext, and the only time they exist outside an operator's hands. Stored
    hashed (§19.6); there is no route that reads them back."""


class QuoteResponse(BaseModel):
    """What a seat count qualifies for under §19.6's schedule."""

    model_config = ConfigDict(frozen=True)

    seats: int
    discount: float
    limited_by_cost_ceiling: bool
    """Whether the plan's ceiling held the discount below the schedule's band (§32.107)."""

    negotiable: bool
    """Whether the rate is a floor rather than the rate — true only on the 500+ band,
    where §19.6 puts the figure in a negotiation rather than in a table."""


def _admin_secret(request: Request) -> str | None:
    return runtime_of(request).settings.admin_api_secret


require_signed_request = operator_signature(_admin_secret, surface="admin")
"""Refuse anything that is not a valid signed request to the administrative surface — the one
surface that mints paid subscriptions — before its payload is parsed
(`security.signed_requests.operator_signature`, which every operator surface's refusal is)."""


SignedRequest = Depends(require_signed_request)
"""The dependency every administrative route on this surface declares."""


@router.post(
    "/institutions",
    summary="Provision an institution and its seats",
    dependencies=[SignedRequest],
)
async def provision_institution(
    request: Request,
    body: ProvisionRequest,
) -> ProvisionResponse:
    """Create an institution and mint N single-use activation keys (§19.6).

    The keys come back once. Everything else about the deal — the invoice, its amount,
    its status — lives in Stripe, and this backend records only what it must to make a
    seat redeemable and an entitlement resolvable.
    """
    runtime = runtime_of(request)
    limit = (
        None
        if body.tier is Tier.IDLE  # `provision` refuses it; there is no price to limit.
        else _discount_limit(request, body.tier)
    )
    async with runtime.database.session() as session:
        try:
            provisioned = await provision(
                session,
                name=body.name,
                tier=body.tier,
                seats=body.seats,
                paid_through=body.paid_through,
                actor=body.operator,
                evidence=body.evidence,
                at=datetime.now(UTC),
                discount=None if body.discount is None else _decimal(body.discount),
                discount_limit=limit,
                institution_id=body.institution_id,
                admin_user_id=body.admin_user_id,
                stripe_customer_id=body.stripe_customer_id,
            )
        except AccountNotFoundError as error:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="No live account has that admin id. Nothing was provisioned.",
            ) from error
        except ValueError as error:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(error)
            ) from error

        institution = provisioned.institution
        response = ProvisionResponse(
            institution_id=institution.id,
            tier=institution.tier,
            seats=institution.seat_count,
            discount=float(institution.discount),
            activation_keys=provisioned.keys,
        )
    return response


@router.get("/institutions", summary="Every institution", dependencies=[SignedRequest])
async def list_institutions(request: Request) -> list[InstitutionSummaryResponse]:
    """Every institution, newest first, as the staff console lists them (§19.7).

    Whole rather than paged: an institution exists because a deal was closed by hand, so there
    are as many as there are contracts. One query, whatever their number — the seats are
    counted and the admins read beside the institutions, not once for each. An institution's
    history is on its own read.
    """
    seats = (
        select(
            InstitutionSeat.institution_id,
            func.count()
            .filter(InstitutionSeat.status == SeatStatus.REDEEMED)
            .label("seats_redeemed"),
            func.max(InstitutionSeat.paid_through).label("paid_through"),
        )
        .group_by(InstitutionSeat.institution_id)
        .subquery()
    )
    async with runtime_of(request).database.session() as session:
        rows = await session.execute(
            select(
                Institution,
                seats.c.seats_redeemed,
                seats.c.paid_through,
                User.email,
                User.deleted_at,
            )
            .outerjoin(seats, seats.c.institution_id == Institution.id)
            .outerjoin(User, User.id == Institution.admin_user_id)
            .order_by(Institution.created_at.desc(), Institution.id)
        )
        return [
            InstitutionSummaryResponse(
                institution_id=institution.id,
                name=institution.name,
                tier=institution.tier,
                status=institution.status,
                seats=institution.seat_count,
                seats_redeemed=seats_redeemed or 0,
                paid_through=paid_through,
                admin_email=email,
                admin_deleted=None if email is None else deleted_at is not None,
            )
            for institution, seats_redeemed, paid_through, email, deleted_at in rows.tuples()
        ]


@router.get(
    "/institutions/quote",
    summary="The volume discount for a seat count",
    dependencies=[SignedRequest],
)
async def quote(request: Request, seats: int, tier: Tier) -> QuoteResponse:
    """§19.6's volume-discount schedule, as a lookup.

    Exists so sales tooling quotes the same schedule provisioning applies, rather than
    keeping its own copy in a spreadsheet that drifts, and is told where the plan's cost
    ceiling holds a band down (§32.107).
    """
    if seats < 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="A seat count cannot be negative.",
        )
    if tier is Tier.IDLE:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Idle has no seats to quote.",
        )
    band = discount_for(seats)
    limit = _discount_limit(request, tier)
    return QuoteResponse(
        seats=seats,
        discount=float(min(band.discount, limit)),
        limited_by_cost_ceiling=band.discount > limit,
        negotiable=band.negotiable,
    )


@router.get(
    "/institutions/{institution_id}",
    summary="An institution, its seats, and its history",
    dependencies=[SignedRequest],
)
async def read_institution(request: Request, institution_id: uuid.UUID) -> InstitutionResponse:
    """What an operator reads before lapsing or renewing: the standing, the seats, the
    latest paid-through, and every recorded event — their own actions beside what Stripe
    reported about the institution's invoice (§32.101)."""
    async with runtime_of(request).database.session() as session:
        institution = await session.get(Institution, institution_id)
        if institution is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        return await _view(session, institution)


@router.post(
    "/institutions/{institution_id}/lapse",
    summary="Mark an institution lapsed",
    dependencies=[SignedRequest],
)
async def lapse_institution(
    request: Request, institution_id: uuid.UUID, body: LapseRequest
) -> LifecycleResponse:
    """Stop new redemptions at once (§32.100). A seat already redeemed runs to its own
    paid-through date and nothing about its holder changes now; repeating the request
    changes and records nothing."""
    async with runtime_of(request).database.session() as session:
        outcome = await lapse(
            session,
            institution_id,
            actor=body.operator,
            evidence=body.evidence,
            at=datetime.now(UTC),
        )
        if outcome is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        response = LifecycleResponse(
            changed=outcome.changed,
            holders_resumed=0,
            institution=await _view(session, outcome.institution),
        )
    return response


@router.post(
    "/institutions/{institution_id}/renew",
    summary="Renew an institution's term",
    dependencies=[SignedRequest],
)
async def renew_institution(
    request: Request, institution_id: uuid.UUID, body: RenewRequest
) -> LifecycleResponse:
    """Extend every seat to the new term end, reinstate the institution if it had lapsed,
    and resume the holders its seats' end had paused (§32.100, §32.101). `422` for a date
    that has passed or would shorten the term."""
    async with runtime_of(request).database.session() as session:
        try:
            outcome = await renew(
                session,
                institution_id,
                paid_through=body.paid_through,
                actor=body.operator,
                evidence=body.evidence,
                at=datetime.now(UTC),
            )
        except ValueError as error:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(error)
            ) from error
        if outcome is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        response = LifecycleResponse(
            changed=outcome.changed,
            holders_resumed=outcome.holders_resumed,
            institution=await _view(session, outcome.institution),
        )
    return response


@router.put(
    "/institutions/{institution_id}/seats",
    summary="Add seats to an institution",
    dependencies=[SignedRequest],
)
async def add_institution_seats(
    request: Request, institution_id: uuid.UUID, body: SeatsRequest
) -> IssuedKeysResponse:
    """Grow the pool to `seats` in all and return the new seats' keys, once. They end on the same
    date as the rest. `422` for a smaller pool, a discount outside its bounds, or an institution
    whose term is not in force. Repeating it changes and records nothing."""
    async with runtime_of(request).database.session() as session:
        # The tier alone, not the row: a row read here, before `add_seats` locks it, would hand
        # it a seat count another addition may have changed since. The tier never changes.
        tier = await session.scalar(
            select(Institution.tier).where(Institution.id == institution_id)
        )
        if tier is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        try:
            outcome = await add_seats(
                session,
                institution_id,
                seats=body.seats,
                actor=body.operator,
                evidence=body.evidence,
                at=datetime.now(UTC),
                discount=None if body.discount is None else _decimal(body.discount),
                discount_limit=_discount_limit(request, tier),
            )
        except ValueError as error:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(error)
            ) from error
        return await _issued(session, outcome)


@router.post(
    "/institutions/{institution_id}/keys",
    summary="Replace an institution's unredeemed keys",
    dependencies=[SignedRequest],
)
async def replace_institution_keys(
    request: Request, institution_id: uuid.UUID, body: ReplaceKeysRequest
) -> IssuedKeysResponse:
    """Give unredeemed seats new keys, returned once; their old keys stop working at once, and
    students already on a seat are untouched. `422` for an event that minted no seats here."""
    async with runtime_of(request).database.session() as session:
        try:
            outcome = await replace_keys(
                session,
                institution_id,
                issued_by=body.event_id,
                actor=body.operator,
                evidence=body.evidence,
                at=datetime.now(UTC),
            )
        except ValueError as error:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(error)
            ) from error
        return await _issued(session, outcome)


@router.put(
    "/institutions/{institution_id}/admin",
    summary="Designate the institution's admin account",
    dependencies=[SignedRequest],
)
async def designate_institution_admin(
    request: Request, institution_id: uuid.UUID, body: DesignateAdminRequest
) -> DesignationResponse:
    """Make the account that signs in with `email` the institution's one admin, replacing any
    other (§19.6). `404` for an unknown institution or an address no live account uses; `409`
    for an address two accounts share or an account that administers another institution.
    Repeating it changes and records nothing."""
    async with runtime_of(request).database.session() as session:
        try:
            outcome = await designate_admin(
                session,
                institution_id,
                email=body.email,
                actor=body.operator,
                evidence=body.evidence,
                at=datetime.now(UTC),
            )
        except AccountNotFoundError as error:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No account signs in with that address. Nothing was changed.",
            ) from error
        except DesignationConflictError as error:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error)) from error
        if outcome is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        response = DesignationResponse(
            changed=outcome.changed, institution=await _view(session, outcome.institution)
        )
    return response


async def _issued(session: AsyncSession, outcome: IssuedKeys | None) -> IssuedKeysResponse:
    """The answer to an addition or a replacement; `404` for an unknown institution."""
    if outcome is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return IssuedKeysResponse(
        changed=bool(outcome.keys),
        activation_keys=outcome.keys,
        institution=await _view(session, outcome.institution),
    )


async def _view(session: AsyncSession, institution: Institution) -> InstitutionResponse:
    """The operator's view of one institution, read in the caller's transaction."""
    seats = InstitutionSeat.institution_id == institution.id
    redeemed = await session.scalar(
        select(func.count(InstitutionSeat.id))
        .where(seats)
        .where(InstitutionSeat.status == SeatStatus.REDEEMED)
    )
    paid_through = await session.scalar(select(func.max(InstitutionSeat.paid_through)).where(seats))
    events = (
        (
            await session.execute(
                select(InstitutionEvent)
                .where(InstitutionEvent.institution_id == institution.id)
                .order_by(InstitutionEvent.at, InstitutionEvent.created_at)
            )
        )
        .scalars()
        .all()
    )
    # Every account the view names — the current admin and both accounts on each history row —
    # read in one query, with whether it is deleted: a soft-deleted account keeps its address.
    named = {
        account
        for account in (
            institution.admin_user_id,
            *(event.admin_user_id for event in events),
            *(event.previous_admin_user_id for event in events),
        )
        if account is not None
    }
    accounts: dict[uuid.UUID, _Account] = (
        {
            user_id: _Account(email=email, deleted=deleted_at is not None)
            for user_id, email, deleted_at in (
                await session.execute(
                    select(User.id, User.email, User.deleted_at).where(User.id.in_(named))
                )
            ).tuples()
        }
        if named
        else {}
    )
    admin = _account(accounts, institution.admin_user_id)
    return InstitutionResponse(
        institution_id=institution.id,
        name=institution.name,
        tier=institution.tier,
        status=institution.status,
        seats=institution.seat_count,
        seats_redeemed=redeemed or 0,
        paid_through=paid_through,
        admin_email=admin.email,
        admin_deleted=admin.deleted,
        events=tuple(_event_response(event, accounts) for event in events),
    )


def _event_response(
    event: InstitutionEvent, accounts: dict[uuid.UUID, _Account]
) -> InstitutionEventResponse:
    """One history row as the operator reads it, with the accounts it names resolved."""
    admin = _account(accounts, event.admin_user_id)
    previous = _account(accounts, event.previous_admin_user_id)
    return InstitutionEventResponse(
        event_id=event.id,
        kind=shown(event.kind),
        unknown_kind=unknown_label(event.kind),
        admin_user_id=event.admin_user_id,
        admin_email=admin.email,
        admin_deleted=admin.deleted,
        previous_admin_user_id=event.previous_admin_user_id,
        previous_admin_email=previous.email,
        previous_admin_deleted=previous.deleted,
        from_status=shown(event.from_status),
        unknown_from_status=unknown_label(event.from_status),
        to_status=shown(event.to_status),
        unknown_to_status=unknown_label(event.to_status),
        paid_through=event.paid_through,
        seats=event.seats,
        discount=None if event.discount is None else float(event.discount),
        actor=event.actor,
        evidence=event.evidence,
        stripe_event_id=event.stripe_event_id,
        stripe_invoice_id=event.stripe_invoice_id,
        at=event.at,
    )


@dataclass(frozen=True, slots=True)
class _Account:
    """An account the operator's view names: its address as stored now, and whether it is
    deleted. Both null for no account — or for an id no row has any more, which `ON DELETE SET
    NULL` makes unreachable on the history but which the view does not have to assume."""

    email: str | None = None
    deleted: bool | None = None


def _account(accounts: dict[uuid.UUID, _Account], user_id: uuid.UUID | None) -> _Account:
    return _Account() if user_id is None else accounts.get(user_id, _Account())


def _decimal(value: float) -> Decimal:
    """A discount as an exact decimal.

    Via `str`, never `Decimal(float)`: `Decimal(0.35)` is
    `0.34999999999999997779553950749686919152736663818359375`, and a discount stored to
    that precision reconciles against an invoice off by a fraction of a cent per seat —
    across a 500-seat annual contract, in a column that is meant to be exact.
    """
    return Decimal(str(value))
