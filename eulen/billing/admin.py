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
2. **Signed requests, not bearer tokens.** The scheme is §23.2's, reused rather than
   invented: HMAC-SHA256 over `f"{t}." + raw body bytes`, hex-encoded lowercase, with a
   300-second timestamp tolerance. Reusing a published scheme means one implementation
   to get right and one to review.
3. **Constant-time comparison, and a timestamp window.** A signature checked with `==`
   leaks its own prefix; a signature with no timestamp window is a replay away from
   minting a second seat pool.
4. **Absent secret means unavailable, never open** (§32.44, §21.1). A deployment that
   performs no administrative operations carries no credential that mints paid
   subscriptions, and every request to this surface is refused there.

**The plaintext keys are returned exactly once**, in the provisioning response. They are
stored hashed (§19.6) and there is no endpoint that reads them back — re-provisioning
issues new seats rather than recovering old ones.

**The lapse authority is this surface** (§32.100: founder, 2026-10-22), not the
institution's own admin account — a customer must not be able to suspend its students
without Eulen. `lapse` stops new redemptions at once; `renew` extends every seat's
paid-through, reinstates a lapsed institution and resumes the holders its seats' end had
paused; the read returns the institution's whole history. Every change names the operator
and the evidence they acted on, because institutional money may arrive by invoice, transfer
or cash, and the record of a human decision is what an audit reads afterwards.
"""

from __future__ import annotations

import hmac
import logging
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Final

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.dependencies import runtime_of
from eulen.accounts.institutions import (
    Institution,
    InstitutionEvent,
    InstitutionEventKind,
    InstitutionSeat,
    InstitutionStatus,
    SeatStatus,
    discount_for,
    lapse,
    provision,
    renew,
)
from eulen.accounts.subscriptions import Tier

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/internal/v1/admin", tags=["internal"], include_in_schema=False)

SIGNATURE_HEADER: Final = "X-Eulen-Admin-Signature"
"""The signed-request header, in §23.2's format: `t=<unix-ts>,v1=<hex hmac-sha256>`."""

TOLERANCE_SECONDS: Final = 300
"""How far a request's timestamp may be from now (§23.2's own tolerance).

Five minutes covers ordinary clock skew between an operator's machine and this service.
Beyond it a captured request stops being replayable, which is the whole reason the
timestamp is inside the signed material rather than beside it.
"""


Operator = Annotated[str, Field(min_length=1, max_length=200)]
"""Who is acting, as the operator's tooling names them. Recorded on the institution's
history (`institution_events.actor`); the signature is what attests it."""

Evidence = Annotated[str, Field(min_length=1, max_length=2000)]
"""What the operator relied on — the contract, invoice, transfer reference or receipt, and
why. Required on every change: it is the part of the record an audit most needs."""


class ProvisionRequest(BaseModel):
    """Create an institution and mint its seats (§19.6)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    tier: Tier
    """Mach or Escape — one tier per institution, not a mix. Idle is refused."""

    seats: int = Field(gt=0, le=10_000)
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


class InstitutionEventResponse(BaseModel):
    """One row of an institution's history (`institution_events`)."""

    model_config = ConfigDict(frozen=True)

    kind: InstitutionEventKind
    from_status: InstitutionStatus | None
    to_status: InstitutionStatus
    paid_through: datetime | None
    actor: str | None
    evidence: str | None
    stripe_event_id: str | None
    stripe_invoice_id: str | None
    at: datetime


class InstitutionResponse(BaseModel):
    """An institution as an operator reads it: its standing, its seats, and its history."""

    model_config = ConfigDict(frozen=True)

    institution_id: uuid.UUID
    name: str
    tier: Tier
    status: InstitutionStatus
    seats: int
    seats_redeemed: int
    paid_through: datetime | None
    """The latest seat's paid-through — the term a renewal has to extend."""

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
    negotiable: bool
    """Whether the rate is a floor rather than the rate — true only on the 500+ band,
    where §19.6 puts the figure in a negotiation rather than in a table."""


def _verify(secret: str | None, signature: str | None, body: bytes) -> bool:
    """Check a signed request (§23.2's scheme).

    Returns `False` for every failure — absent secret, absent or malformed header, stale
    timestamp, wrong signature. One outcome, because the caller is a machine and the
    differences between those cases are useful only to someone attacking the surface.
    """
    if secret is None or signature is None:
        return False

    timestamp: str | None = None
    provided: str | None = None
    for part in signature.split(","):
        name, _, value = part.strip().partition("=")
        if name == "t":
            timestamp = value
        elif name == "v1":
            provided = value
    if timestamp is None or provided is None:
        return False

    try:
        issued = int(timestamp)
    except ValueError:
        return False
    if abs(int(time.time()) - issued) > TOLERANCE_SECONDS:
        return False

    expected = hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.".encode() + body,
        sha256,
    ).hexdigest()
    # `compare_digest`, never `==`: an early-exit comparison leaks how much of a guess
    # was correct, and that is enough to reconstruct a signature one byte at a time.
    return hmac.compare_digest(expected, provided)


async def _refuse_unless_signed(
    request: Request, signature: str | None, secret: str | None, *, surface: str
) -> None:
    body = await request.body()
    if not _verify(secret, signature, body):
        logger.warning("Signed request refused", extra={"surface": surface})
        # A bare status, with no typed bilingual body: the caller is an operator's
        # tooling, not a student, and these surfaces are outside the product API whose
        # error envelope §26.3 defines.
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)


async def require_signed_request(
    request: Request,
    signature: Annotated[str | None, Header(alias=SIGNATURE_HEADER)] = None,
) -> None:
    """Refuse anything that is not a valid signed request to the administrative surface.

    A **dependency**, not the first line of each handler, and that placement is the
    point: FastAPI resolves dependencies before it validates a request body, so an
    unsigned call is refused before its payload is parsed. Verifying inside the handler
    would let an unsigned caller learn the schema from a `422` — the same leak §5.3's
    authorization sweep asserts against for every `/v1` route, arriving on the one
    surface that mints paid subscriptions.
    """
    await _refuse_unless_signed(
        request,
        signature,
        runtime_of(request).settings.admin_api_secret,
        surface="admin",
    )


async def require_skill_review_request(
    request: Request,
    signature: Annotated[str | None, Header(alias=SIGNATURE_HEADER)] = None,
) -> None:
    """Refuse anything that is not a valid signed request to the skill-review surface (§15.4).

    The same scheme and the same posture as `require_signed_request`, against a **different
    secret**: listing a community skill and minting paid subscription seats are two
    authorities, and one credential should not carry both.
    """
    await _refuse_unless_signed(
        request,
        signature,
        runtime_of(request).settings.skill_review_api_secret,
        surface="skill_review",
    )


SignedRequest = Depends(require_signed_request)
"""The dependency every administrative route on this surface declares."""

SkillReviewRequest = Depends(require_skill_review_request)
"""The dependency the community-skill review route declares (§15.4)."""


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
                admin_user_id=body.admin_user_id,
                stripe_customer_id=body.stripe_customer_id,
            )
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


@router.get(
    "/institutions/quote",
    summary="The volume discount for a seat count",
    dependencies=[SignedRequest],
)
async def quote(seats: int) -> QuoteResponse:
    """§19.6's volume-discount schedule, as a lookup.

    Exists so sales tooling quotes the same schedule provisioning applies, rather than
    keeping its own copy in a spreadsheet that drifts. The schedule is **positioning, not
    cost** (§19.6) — recorded there so it is never later defended as cost-constrained
    when the simulation shows it is not.
    """
    if seats < 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="A seat count cannot be negative.",
        )
    band = discount_for(seats)
    return QuoteResponse(seats=seats, discount=float(band.discount), negotiable=band.negotiable)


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
    return InstitutionResponse(
        institution_id=institution.id,
        name=institution.name,
        tier=institution.tier,
        status=institution.status,
        seats=institution.seat_count,
        seats_redeemed=redeemed or 0,
        paid_through=paid_through,
        events=tuple(
            InstitutionEventResponse(
                kind=event.kind,
                from_status=event.from_status,
                to_status=event.to_status,
                paid_through=event.paid_through,
                actor=event.actor,
                evidence=event.evidence,
                stripe_event_id=event.stripe_event_id,
                stripe_invoice_id=event.stripe_invoice_id,
                at=event.at,
            )
            for event in events
        ),
    )


def _decimal(value: float) -> Decimal:
    """A discount as an exact decimal.

    Via `str`, never `Decimal(float)`: `Decimal(0.35)` is
    `0.34999999999999997779553950749686919152736663818359375`, and a discount stored to
    that precision reconciles against an invoice off by a fraction of a cent per seat —
    across a 500-seat annual contract, in a column that is meant to be exact.
    """
    return Decimal(str(value))
