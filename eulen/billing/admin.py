"""The machine-only administrative surface: institutional provisioning (§19.6, §25.4).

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
"""

from __future__ import annotations

import hmac
import logging
import time
import uuid
from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Final

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field

from eulen.accounts.dependencies import runtime_of
from eulen.accounts.institutions import discount_for, provision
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

    admin_user_id: uuid.UUID | None = None
    """The one designated admin account (§19.6), if it already exists."""

    stripe_customer_id: str | None = Field(default=None, max_length=255)
    """The Stripe customer the lump seat-pool invoice is raised against. An identifier
    only — the invoice and its amount live in Stripe (§19.2). Bounded at 255, the ceiling
    this codebase puts on third-party identifiers (`library_router`'s filename and mime),
    so a signed request cannot put arbitrary text into an id column."""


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
    #
    # Bytes, not text: `compare_digest` raises `TypeError` on two non-ASCII strings, and
    # `provided` is whatever an unauthenticated caller put in the header. A malformed
    # signature must be refused, not raise.
    return hmac.compare_digest(expected.encode("ascii"), provided.encode("utf-8"))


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


def _decimal(value: float) -> Decimal:
    """A discount as an exact decimal.

    Via `str`, never `Decimal(float)`: `Decimal(0.35)` is
    `0.34999999999999997779553950749686919152736663818359375`, and a discount stored to
    that precision reconciles against an invoice off by a fraction of a cent per seat —
    across a 500-seat annual contract, in a column that is meant to be exact.
    """
    return Decimal(str(value))
