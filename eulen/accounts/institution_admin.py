"""`GET /v1/institution/seats`, `GET /v1/institution/usage` and its export (§19.6, §26.2).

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
4. **Only what the seat paid for.** An action counts toward a seat only where, when it was
   admitted, the account was on that seat, its plan was the institution's to pay
   (`institutional`), and the institution's term in force had not ended — and not where it
   was paid from credits the student bought. Use before the redemption, on a plan of the
   student's own bought while on the seat, on the personal-card fallback across a gap a
   renewal later bridged, while paused, or on another institution's seat is the student's
   own (`seat_usage`).

**A deleted account is hidden from its institution too** (§4.6). The seat it held stays
redeemed and counted, with no address, and the usage view and the export have no row for it.

**The export is the usage view as a file, and it is audited.** The same rows and figures,
the same refusal; each download is recorded in `institution_exports` in the transaction that
read the rows (`export_usage`).

**A non-admin gets the same answer as a stranger.** The route resolves the caller's
institution and finds none, so it refuses identically whether the caller is on a seat, on
a personal plan, or on no plan at all — a distinct refusal would confirm which
institutions exist.
"""

from __future__ import annotations

import csv
import io
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Final

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import DateTime, Interval, exists, func, literal_column, select, true, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import content_language, errors
from eulen.accounts.copy import INSTITUTION_EXPORT_HEADERS
from eulen.accounts.dependencies import PrincipalDep, enforce_workload_limit, runtime_of
from eulen.accounts.institutions import (
    Institution,
    InstitutionEvent,
    InstitutionEventKind,
    InstitutionExport,
    InstitutionSeat,
    InstitutionStatus,
    SeatStatus,
    administered_by,
)
from eulen.accounts.metering import CreditLedgerEntry, LedgerStatus
from eulen.accounts.models import Language, User
from eulen.accounts.subscriptions import EntitlementSnapshot, SubscriptionStatus, Tier

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/institution", tags=["institution"])

CSV_MEDIA_TYPE: Final = "text/csv; charset=utf-8"

_HOLDER: Final = (User.id == InstitutionSeat.redeemed_by_user_id) & User.deleted_at.is_(None)
"""How a seat finds the account that holds it: never one that has been deleted."""


class SeatResponse(BaseModel):
    """One seat, and who holds it (§19.6's "who holds each seat")."""

    model_config = ConfigDict(frozen=True)

    seat_id: uuid.UUID
    status: SeatStatus
    holder_user_id: uuid.UUID | None
    holder_email: str | None
    """The address the identity provider asserted, or null: on an unredeemed seat, and on
    one whose holder has deleted their account.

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
    """Settled credits across the metered actions this seat paid for (`seat_usage` says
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
                select(InstitutionSeat, User.id, User.email)
                .outerjoin(User, _HOLDER)
                .where(InstitutionSeat.institution_id == institution.id)
                # By id within one `created_at`: seats minted together share it.
                .order_by(InstitutionSeat.created_at, InstitutionSeat.id)
            )
        ).all()

        seats = tuple(
            SeatResponse(
                seat_id=seat.id,
                status=seat.status,
                holder_user_id=holder,
                holder_email=email,
                redeemed_at=seat.redeemed_at,
            )
            for seat, holder, email in rows
        )
        return SeatsResponse(
            institution_id=institution.id,
            institution_name=institution.name,
            tier=institution.tier,
            status=institution.status,
            # Every seat of the institution is in `rows`, so this is the operator view's
            # `max(paid_through)` without a second query.
            paid_through=max((seat.paid_through for seat, *_ in rows), default=None),
            seats_purchased=institution.seat_count,
            seats_redeemed=sum(1 for seat in seats if seat.status is SeatStatus.REDEEMED),
            seats=seats,
        )


@router.get("/usage", summary="Usage statistics per seat")
async def read_usage(request: Request, principal: PrincipalDep) -> UsageResponse:
    """§19.6's usage view — aggregate per seat, and nothing finer.

    **Only what the seat paid for** (`seat_usage` states the rule). A holder with nothing that
    qualifies is still a row, at zero — an unused seat is the most useful row on the page for
    an institution deciding whether to renew.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        institution = await administered_by(session, principal.user_id)
        if institution is None:
            raise errors.not_entitled()
        usage = await seat_usage(session, institution.id)

    seats = tuple(
        SeatUsageResponse(
            seat_id=row.seat_id,
            user_id=row.user_id,
            email=row.email,
            actions=row.actions,
            credits_spent=row.credits_spent,
        )
        for row in usage
    )
    return UsageResponse(
        institution_id=institution.id,
        seats=seats,
        total_actions=sum(seat.actions for seat in seats),
        total_credits_spent=sum((seat.credits_spent for seat in seats), Decimal(0)),
    )


@router.get(
    "/usage/export",
    summary="The student list as a spreadsheet file",
    response_class=Response,
    responses={200: {"content": {CSV_MEDIA_TYPE: {}}}},
)
async def export_usage(request: Request, principal: PrincipalDep) -> Response:
    """§19.6's usage view as a file an institution keeps: one row per seat in use, exactly the
    rows and figures `GET /v1/institution/usage` answers, in the same order.

    **The same refusal as the page, first.** A seat holder and a stranger get the one
    `not_entitled` the seat and usage views give, before anything is counted against a limit,
    so a refusal says nothing about which institutions exist. Then the admin's own hourly
    workload limit (`institution_export_rate_limit_per_hour`): each file re-reads every
    holder's ledger, and the limit keeps a script from turning that into a load.

    **Recorded where it was read.** The `institution_exports` row — who, which institution,
    how many students, when — is written in the transaction that read the rows, so a file that
    left the server always has its audit row, and a refusal or a failure leaves none.

    **What the file says, and does not.** Email, the activation date, actions and credits used:
    the page's columns, under the page's own headings in the admin's saved language. No seat
    ids, no keys, no unused seats and no totals row — a totals row is a row a spreadsheet's own
    sum would count twice. Numbers are written for a spreadsheet to read, not for a person:
    ASCII digits, `.` as the separator, no grouping, whatever the language of the headings.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        institution = await administered_by(session, principal.user_id)
        if institution is None:
            raise errors.not_entitled()
        await enforce_workload_limit(
            request,
            principal,
            action="institution_export",
            setting="institution_export_rate_limit_per_hour",
        )
        at = datetime.now(UTC)
        usage = await seat_usage(session, institution.id)
        session.add(
            InstitutionExport(
                institution_id=institution.id,
                admin_user_id=principal.user_id,
                row_count=len(usage),
                at=at,
            )
        )
        await session.flush()

    language = principal.user.preferred_language
    logger.info(
        "Institution student list exported",
        extra={"institution_id": str(institution.id), "row_count": len(usage)},
    )
    response = Response(
        content=student_list_csv(usage, language),
        media_type=CSV_MEDIA_TYPE,
        headers={
            "Content-Disposition": (
                f'attachment; filename="eulen-students-{at.date().isoformat()}.csv"'
            ),
            "Cache-Control": "no-store",
        },
    )
    content_language.mark(response.headers, [language])
    return response


_FORMULA_TRIGGERS: Final = ("=", "+", "-", "@", "\t", "\r")
"""The first characters a spreadsheet reads as the start of a formula (OWASP's CSV injection
list). An address is the student's own text, and `=HYPERLINK(...)@example.com` is a valid one."""


def _cell(value: str) -> str:
    """`value`, made inert for a spreadsheet: a leading `'` where it would start a formula.

    The apostrophe is what every spreadsheet reads as "this is text"; it is visible in the
    cell, which is the honest cost of a file that opens safely wherever it is opened.
    """
    return f"'{value}" if value.startswith(_FORMULA_TRIGGERS) else value


def _decimal(value: Decimal) -> str:
    """A plain decimal: fixed-point, no exponent, no grouping, trailing zeros dropped, `0` for
    zero — the form every spreadsheet reads as a number in every locale's import dialog."""
    return format(value.normalize(), "f")


def student_list_csv(usage: Sequence[SeatUsage], language: Language) -> bytes:
    """The export's body: UTF-8 with a byte-order mark, RFC 4180 (CRLF, minimal quoting).

    The mark is what makes a spreadsheet open the file as UTF-8 rather than in the machine's
    legacy code page, which would turn the Arabic headings and any non-ASCII address into
    noise.
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow([_cell(heading.resolve(language)) for heading in INSTITUTION_EXPORT_HEADERS])
    for row in usage:
        writer.writerow(
            [
                _cell(row.email),
                _cell(row.redeemed_at.astimezone(UTC).date().isoformat()),
                _cell(str(row.actions)),
                _cell(_decimal(row.credits_spent)),
            ]
        )
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")


@dataclass(frozen=True, slots=True)
class SeatUsage:
    """One seat in use and what it paid for — the row `/usage` and its export both answer."""

    seat_id: uuid.UUID
    user_id: uuid.UUID
    email: str
    redeemed_at: datetime
    actions: int
    credits_spent: Decimal


_INFINITY: Final = literal_column("'infinity'::timestamptz", DateTime(timezone=True))
"""An interval that has not ended. Postgres orders it after every instant, so `LEAST` and `<`
treat an open end exactly as a closed one."""

_PRE_LIFECYCLE_TERM: Final = literal_column("INTERVAL '1 year'", Interval())
"""The term migration 0050 gave every seat provisioned before it existed: one year from the
institution's creation (`0050_institutional_seat_lifecycle`). Nothing before 0050 recorded a
term or a provisioning event, so this is the term in force for such an institution until its
first renewal — the same value its seats carried."""


async def seat_usage(session: AsyncSession, institution_id: uuid.UUID) -> tuple[SeatUsage, ...]:
    """Every seat of the institution an account holds, with the actions and credits **the
    seat paid for** — in email order, then seat id (§19.6; the founders' decision of 2026-12-12).

    A seat holder's account has a life around the seat: a plan they paid for themselves before
    redeeming it or bought while on it, the personal-card fallback after its term, a pause,
    another institution's seat. None of that is the institution's, and reporting it would
    disclose a student's own use to a third party. So a ledger row of the holder counts toward
    seat S only when it is **settled** (a released reservation is work that did not happen, and
    a reserved one has not happened yet, §18.5), **not paid from purchased credits**
    (`from_overage` — §19.6's overage row makes extra usage the student's own purchase; the
    privacy-minimising reading of "usage statistics", reversible by the founders), and when at
    its `created_at` — instant `t` — all three held:

    1. **The account was on S.** `t` is at or after S's `redeemed_at`, and the account had not
       redeemed another seat since. Which seat an account is on comes from the order it
       redeemed them in, because that is the only writer of the link (`institutions.cover`)
       and a same-tier second redemption moves it without writing a snapshot.
    2. **The seat was the payer.** The account's latest `entitlement_snapshots` row at or
       before `t` (ties by `created_at`, then `id`) has `to_status = 'institutional'` —
       exactly "the institution pays" (`SubscriptionStatus`), and written by every move of
       the status (`subscriptions.transition`).
    3. **The term in force had not ended.** `t` is before the `paid_through` of the
       institution's latest `provisioned` or `renewed` event at or before `t`. Every seat of an
       institution shares that date and only those two write it, so a renewal that later
       extended the seats across a gap does not reach back into it. An institution provisioned
       before migration 0050 has no `provisioned` event; its first term is the year 0050 gave
       its seats (`_PRE_LIFECYCLE_TERM`), from the institution's creation.

    **`created_at` is the admission instant**, when the plan in force decided the action could
    run and its budget was reserved; settlement follows seconds later. The payer is decided
    there, as it is for the budget the action drew.

    **Interval intersection rather than three lookups per ledger row.** Per seat: the
    attachment `[redeemed_at, next redemption by the account)`, the account's `institutional`
    spans `[snapshot.at, next snapshot.at)`, and the institution's terms
    `[event.at, LEAST(next event.at, event.paid_through))`, intersected; the ledger is then
    joined on each span, which `ix_credit_ledger_user_id_created_at` serves as a range scan.
    A seat's spans are disjoint, so no charge is counted twice. Each holder's plan history is
    read through `ix_entitlement_snapshots_user_id` (a handful of rows an account). One grouped
    query: a 500-seat institution would otherwise be 500 round trips on a page an admin
    refreshes.
    """
    holders = (
        select(InstitutionSeat.redeemed_by_user_id)
        .where(InstitutionSeat.institution_id == institution_id)
        .where(InstitutionSeat.redeemed_by_user_id.is_not(None))
        .scalar_subquery()
    )

    redemptions = (
        select(
            InstitutionSeat.id.label("seat_id"),
            InstitutionSeat.institution_id,
            InstitutionSeat.redeemed_by_user_id.label("user_id"),
            InstitutionSeat.redeemed_at.label("starts"),
            func.coalesce(
                func.lead(InstitutionSeat.redeemed_at).over(
                    partition_by=InstitutionSeat.redeemed_by_user_id,
                    order_by=(InstitutionSeat.redeemed_at, InstitutionSeat.id),
                ),
                _INFINITY,
            ).label("ends"),
        )
        .where(InstitutionSeat.redeemed_by_user_id.in_(holders))
        .cte("redemptions")
    )
    attachments = (
        select(
            redemptions.c.seat_id, redemptions.c.user_id, redemptions.c.starts, redemptions.c.ends
        )
        .where(redemptions.c.institution_id == institution_id)
        .cte("attachments")
    )

    plan_history = (
        select(
            EntitlementSnapshot.user_id,
            EntitlementSnapshot.to_status,
            EntitlementSnapshot.at.label("starts"),
            func.coalesce(
                func.lead(EntitlementSnapshot.at).over(
                    partition_by=EntitlementSnapshot.user_id,
                    order_by=(
                        EntitlementSnapshot.at,
                        EntitlementSnapshot.created_at,
                        EntitlementSnapshot.id,
                    ),
                ),
                _INFINITY,
            ).label("ends"),
        )
        .where(EntitlementSnapshot.user_id.in_(holders))
        .cte("plan_history")
    )
    institutional = (
        select(plan_history.c.user_id, plan_history.c.starts, plan_history.c.ends)
        .where(plan_history.c.to_status == SubscriptionStatus.INSTITUTIONAL)
        .cte("institutional")
    )

    provisioned = exists().where(
        InstitutionEvent.institution_id == Institution.id,
        InstitutionEvent.kind == InstitutionEventKind.PROVISIONED,
    )
    term_events = union_all(
        select(
            InstitutionEvent.at,
            InstitutionEvent.created_at,
            InstitutionEvent.id,
            InstitutionEvent.paid_through,
        )
        .where(InstitutionEvent.institution_id == institution_id)
        .where(
            InstitutionEvent.kind.in_(
                (InstitutionEventKind.PROVISIONED, InstitutionEventKind.RENEWED)
            )
        ),
        select(
            Institution.created_at,
            Institution.created_at,
            Institution.id,
            Institution.created_at + _PRE_LIFECYCLE_TERM,
        )
        .where(Institution.id == institution_id)
        .where(~provisioned),
    ).cte("term_events")
    terms = select(
        term_events.c.at.label("starts"),
        func.least(
            func.coalesce(
                func.lead(term_events.c.at).over(
                    order_by=(term_events.c.at, term_events.c.created_at, term_events.c.id)
                ),
                _INFINITY,
            ),
            term_events.c.paid_through,
        ).label("ends"),
    ).cte("terms")

    starts = func.greatest(attachments.c.starts, institutional.c.starts, terms.c.starts)
    ends = func.least(attachments.c.ends, institutional.c.ends, terms.c.ends)
    covered = (
        select(
            attachments.c.seat_id,
            attachments.c.user_id,
            starts.label("starts"),
            ends.label("ends"),
        )
        .select_from(
            attachments.join(institutional, institutional.c.user_id == attachments.c.user_id).join(
                terms, true()
            )
        )
        .where(starts < ends)
        .cte("covered")
    )

    rows = (
        await session.execute(
            select(
                InstitutionSeat.id,
                User.id,
                User.email,
                InstitutionSeat.redeemed_at,
                func.count(CreditLedgerEntry.id),
                func.coalesce(func.sum(CreditLedgerEntry.charged_credits), 0),
            )
            .join(User, _HOLDER)
            .outerjoin(covered, covered.c.seat_id == InstitutionSeat.id)
            .outerjoin(
                CreditLedgerEntry,
                (CreditLedgerEntry.user_id == covered.c.user_id)
                & (CreditLedgerEntry.status == LedgerStatus.SETTLED)
                & (CreditLedgerEntry.created_at >= covered.c.starts)
                & (CreditLedgerEntry.created_at < covered.c.ends)
                & CreditLedgerEntry.from_overage.is_(False),
            )
            .where(InstitutionSeat.institution_id == institution_id)
            .where(InstitutionSeat.redeemed_by_user_id.is_not(None))
            .group_by(InstitutionSeat.id, User.id, User.email)
            .order_by(User.email, InstitutionSeat.id)
        )
    ).all()
    return tuple(
        SeatUsage(
            seat_id=seat_id,
            user_id=user_id,
            email=email,
            redeemed_at=redeemed_at,
            actions=actions,
            credits_spent=Decimal(str(settled)),
        )
        for seat_id, user_id, email, redeemed_at, actions, settled in rows
    )
