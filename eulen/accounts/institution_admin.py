"""`GET /v1/institution/seats` and `GET /v1/institution/usage` (§19.6, §26.2).

**One designated admin account per institution, and no permission system** (§19.6). The
authorization rule is the whole of it: the caller must be the `admin_user_id` on the
institution they are asking about, and there is exactly one such account. §19.6 is
explicit that there is **no multi-admin and no role-based permission system at MVP**, so
this module has no roles, no grants and no membership table — and adding one "for later"
is how a permission system arrives without anyone deciding to build it.

**The admin sees who holds each seat and how much they use** (§19.6's dashboard), and
that is a real disclosure of student data to a third party. Three limits follow, and all
three are enforced here rather than trusted to the client:

1. **Only seats of the caller's own institution.** Every query below filters on the
   institution resolved from the caller, never on an id the request supplied — there is
   no institution parameter, so there is no tenant filter to forget (§32.21).
2. **Usage, not content.** Credits spent and actions taken. No thread, no message, no
   document, no memory — an institution bought seats, not a window into what its
   students asked.
3. **Aggregate per seat, never per turn.** A per-turn feed would be an activity log of a
   named student's study habits, which is a different product and one nobody agreed to.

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
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.dependencies import PrincipalDep, runtime_of
from eulen.accounts.institutions import Institution, InstitutionSeat, SeatStatus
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
    seats_purchased: int
    seats_redeemed: int
    seats: tuple[SeatResponse, ...]


class SeatUsageResponse(BaseModel):
    """One seat holder's usage — aggregate, never per turn."""

    model_config = ConfigDict(frozen=True)

    user_id: uuid.UUID
    email: str
    actions: int
    credits_spent: Decimal
    """Settled credits across every metered action this student has completed.

    Settled rather than estimated, so a reservation that was released after a failure
    does not appear as spend a student never made (§18.5). Reserved-but-unsettled work
    is excluded for the same reason: it has not happened yet.
    """


class UsageResponse(BaseModel):
    """`GET /v1/institution/usage` (§26.2)."""

    model_config = ConfigDict(frozen=True)

    institution_id: uuid.UUID
    seats: tuple[SeatUsageResponse, ...]


async def _administered(session: AsyncSession, user_id: uuid.UUID) -> Institution | None:
    """The institution this account administers, or `None` (§19.6).

    One row at most: `admin_user_id` is the entire authorization model, and there is no
    case where an account administers two institutions. Returning `None` rather than
    raising keeps the two routes' refusal identical and in one place.
    """
    found = await session.execute(
        select(Institution).where(Institution.admin_user_id == user_id).limit(1)
    )
    return found.scalars().first()


@router.get("/seats", summary="Seats and who holds them")
async def read_seats(request: Request, principal: PrincipalDep) -> SeatsResponse:
    """§19.6's seat view, for the one designated admin account."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        institution = await _administered(session, principal.user_id)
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
            seats_purchased=institution.seat_count,
            seats_redeemed=sum(1 for seat in seats if seat.status is SeatStatus.REDEEMED),
            seats=seats,
        )


@router.get("/usage", summary="Usage statistics per seat")
async def read_usage(request: Request, principal: PrincipalDep) -> UsageResponse:
    """§19.6's usage view — aggregate per seat holder, and nothing finer.

    One grouped query rather than a per-seat loop: a 500-seat institution would otherwise
    be 500 round trips on an endpoint an admin refreshes.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        institution = await _administered(session, principal.user_id)
        if institution is None:
            raise errors.not_entitled()

        holders = (
            select(InstitutionSeat.redeemed_by_user_id.label("user_id"))
            .where(InstitutionSeat.institution_id == institution.id)
            .where(InstitutionSeat.redeemed_by_user_id.is_not(None))
            .subquery()
        )
        rows = (
            await session.execute(
                select(
                    User.id,
                    User.email,
                    func.count(CreditLedgerEntry.id),
                    func.coalesce(func.sum(CreditLedgerEntry.charged_credits), 0),
                )
                .join(holders, holders.c.user_id == User.id)
                .outerjoin(
                    CreditLedgerEntry,
                    (CreditLedgerEntry.user_id == User.id)
                    # Settled only. A released reservation is work that did not happen,
                    # and billing an institution's report for it would misrepresent both
                    # the student and the seat.
                    & (CreditLedgerEntry.status == LedgerStatus.SETTLED),
                )
                .group_by(User.id, User.email)
                .order_by(User.email)
            )
        ).all()

    return UsageResponse(
        institution_id=institution.id,
        seats=tuple(
            SeatUsageResponse(
                user_id=user_id,
                email=email,
                actions=actions,
                credits_spent=Decimal(str(settled)),
            )
            for user_id, email, actions, settled in rows
        ),
    )
