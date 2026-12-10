"""`GET /v1/institution/seats` and `GET /v1/institution/usage` (§19.6, §26.2).

**One designated admin account per institution, and no permission system** (§19.6). The
authorization rule is the whole of it: the caller must be the `admin_user_id` on the
institution they are asking about, and there is exactly one such account. §19.6 is
explicit that there is **no multi-admin and no role-based permission system at MVP**, so
this module has no roles, no grants and no membership table — and adding one "for later"
is how a permission system arrives without anyone deciding to build it.

**The admin sees who holds each seat and how much they use** (§19.6's dashboard), and
that is a real disclosure of student data to a third party. Four limits follow, and all
four are enforced here rather than trusted to the client:

1. **Only seats of the caller's own institution.** Every query below filters on the
   institution resolved from the caller, never on an id the request supplied — there is
   no institution parameter, so there is no tenant filter to forget (§32.21).
2. **Usage, not content.** Credits spent and actions taken. No thread, no message, no
   document, no memory — an institution bought seats, not a window into what its
   students asked.
3. **Aggregate per seat, never per turn.** A per-turn feed would be an activity log of a
   named student's study habits, which is a different product and one nobody agreed to.
4. **Only what the seat covered.** Use before the seat was redeemed, after its term, or
   paid from credits the student bought themselves is the student's own (`read_usage`).

**A non-admin gets the same answer as a stranger.** The route resolves the caller's
institution and finds none, so it refuses identically whether the caller is on a seat, on
a personal plan, or on no plan at all — a distinct refusal would confirm which
institutions exist.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from decimal import Decimal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select

from eulen.accounts import errors
from eulen.accounts.dependencies import PrincipalDep, runtime_of
from eulen.accounts.institutions import (
    InstitutionSeat,
    InstitutionStatus,
    SeatStatus,
    administered_by,
)
from eulen.accounts.metering import CreditLedgerEntry, LedgerStatus
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Tier

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/institution", tags=["institution"])


class SeatResponse(BaseModel):
    """One seat, and who holds it (§19.6's "who holds each seat")."""

    model_config = ConfigDict(frozen=True)

    seat_id: uuid.UUID
    status: SeatStatus
    holder_user_id: uuid.UUID | None
    holder_email: str | None
    """The address the identity provider asserted, or null on an unredeemed seat.

    Disclosed because §19.6's dashboard shows who holds each seat, and an institution
    reconciling its pool against its own roster needs an identifier it recognises. The
    display name is deliberately not here: it is a student's own presentation choice, and
    a seat list is not the place it becomes visible to their university.
    """

    redeemed_at: datetime | None


class SeatsResponse(BaseModel):
    """`GET /v1/institution/seats` (§26.2)."""

    model_config = ConfigDict(frozen=True)

    institution_id: uuid.UUID
    institution_name: str
    tier: Tier
    status: InstitutionStatus
    """Whether the licence is in good standing (`active`) or an operator has lapsed it
    (`lapsed`: no new key can be redeemed, and seats already held run to their own term)."""

    paid_through: datetime | None
    """The term end: the latest seat's `paid_through`, the date a renewal extends — the
    same value the operator's view reads. Null only for an institution with no seats, which
    provisioning does not create."""

    seats_purchased: int
    seats_redeemed: int
    seats: tuple[SeatResponse, ...]


class SeatUsageResponse(BaseModel):
    """One seat's usage — aggregate, never per turn."""

    model_config = ConfigDict(frozen=True)

    seat_id: uuid.UUID
    """The seat this usage is of, so a client joins it to the seat list exactly rather than
    by address."""

    user_id: uuid.UUID
    email: str
    actions: int
    credits_spent: Decimal
    """Settled credits across the metered actions this seat covered (`read_usage` says
    which those are).

    Settled rather than estimated, so a reservation that was released after a failure
    does not appear as spend a student never made (§18.5). Reserved-but-unsettled work
    is excluded for the same reason: it has not happened yet.
    """


class UsageResponse(BaseModel):
    """`GET /v1/institution/usage` (§26.2)."""

    model_config = ConfigDict(frozen=True)

    institution_id: uuid.UUID
    seats: tuple[SeatUsageResponse, ...]
    total_actions: int
    """`actions` summed over `seats`."""

    total_credits_spent: Decimal
    """`credits_spent` summed over `seats`, exactly — computed here so a client never adds
    decimals it received as strings."""


@router.get("/seats", summary="Seats and who holds them")
async def read_seats(request: Request, principal: PrincipalDep) -> SeatsResponse:
    """§19.6's seat view, for the one designated admin account."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        institution = await administered_by(session, principal.user_id)
        if institution is None:
            raise errors.not_entitled()

        rows = (
            await session.execute(
                select(InstitutionSeat, User.email)
                .outerjoin(User, User.id == InstitutionSeat.redeemed_by_user_id)
                .where(InstitutionSeat.institution_id == institution.id)
                .order_by(InstitutionSeat.created_at)
            )
        ).all()

        seats = tuple(
            SeatResponse(
                seat_id=seat.id,
                status=seat.status,
                holder_user_id=seat.redeemed_by_user_id,
                holder_email=email,
                redeemed_at=seat.redeemed_at,
            )
            for seat, email in rows
        )
        return SeatsResponse(
            institution_id=institution.id,
            institution_name=institution.name,
            tier=institution.tier,
            status=institution.status,
            # Every seat of the institution is in `rows`, so this is the operator view's
            # `max(paid_through)` without a second query.
            paid_through=max((seat.paid_through for seat, _ in rows), default=None),
            seats_purchased=institution.seat_count,
            seats_redeemed=sum(1 for seat in seats if seat.status is SeatStatus.REDEEMED),
            seats=seats,
        )


@router.get("/usage", summary="Usage statistics per seat")
async def read_usage(request: Request, principal: PrincipalDep) -> UsageResponse:
    """§19.6's usage view — aggregate per seat, and nothing finer.

    **Only what the seat covered.** A seat holder's account has a life before and after the
    seat: a plan they paid for themselves before they redeemed it, the personal-card
    fallback or another institution's seat after its term. None of that is the
    institution's, and reporting it would disclose a student's own use to a third party. So
    an action counts toward a seat only when it was:

    - **settled** — a released reservation is work that did not happen, and a reserved one
      has not happened yet (§18.5);
    - **begun inside the seat's window** — at or after `redeemed_at` and before the seat's
      `paid_through`, the term the institution paid for;
    - **not paid from purchased credits** (`from_overage`). §19.6's overage row makes extra
      usage the student's own purchase on their own card, so it is theirs rather than use of
      the institution's seat. This is the privacy-minimising reading of §19.6's "usage
      statistics", and reversible by the founders: dropping the predicate reports it.

    A holder with nothing that qualifies is still a row, at zero — an unused seat is the most
    useful row on the page for an institution deciding whether to renew.

    One grouped query rather than a per-seat loop: a 500-seat institution would otherwise
    be 500 round trips on an endpoint an admin refreshes. The ledger side is served by
    `ix_credit_ledger_user_id_created_at`.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        institution = await administered_by(session, principal.user_id)
        if institution is None:
            raise errors.not_entitled()

        rows = (
            await session.execute(
                select(
                    InstitutionSeat.id,
                    User.id,
                    User.email,
                    func.count(CreditLedgerEntry.id),
                    func.coalesce(func.sum(CreditLedgerEntry.charged_credits), 0),
                )
                .join(User, User.id == InstitutionSeat.redeemed_by_user_id)
                .outerjoin(
                    CreditLedgerEntry,
                    (CreditLedgerEntry.user_id == InstitutionSeat.redeemed_by_user_id)
                    & (CreditLedgerEntry.status == LedgerStatus.SETTLED)
                    & (CreditLedgerEntry.created_at >= InstitutionSeat.redeemed_at)
                    & (CreditLedgerEntry.created_at < InstitutionSeat.paid_through)
                    & CreditLedgerEntry.from_overage.is_(False),
                )
                .where(InstitutionSeat.institution_id == institution.id)
                .where(InstitutionSeat.redeemed_by_user_id.is_not(None))
                .group_by(InstitutionSeat.id, User.id, User.email)
                .order_by(User.email, InstitutionSeat.id)
            )
        ).all()

    seats = tuple(
        SeatUsageResponse(
            seat_id=seat_id,
            user_id=user_id,
            email=email,
            actions=actions,
            credits_spent=Decimal(str(settled)),
        )
        for seat_id, user_id, email, actions, settled in rows
    )
    return UsageResponse(
        institution_id=institution.id,
        seats=seats,
        total_actions=sum(seat.actions for seat in seats),
        total_credits_spent=sum((seat.credits_spent for seat in seats), Decimal(0)),
    )
