"""`GET /v1/institution/seats` and `GET /v1/institution/usage` (§19.6, §26.2).

The institution dashboard is a real disclosure of student data to a third party, so the
tests are mostly about what it refuses to say:

- **Only the caller's own institution.** There is no institution parameter, so the
  cross-tenant test is not "can a crafted id reach another institution" but "does a
  second institution's data appear at all" — asserted against a suite that has two.
- **Usage, not content, and aggregate rather than per turn.** An institution bought
  seats, not a window into what its students asked, so the usage row is a count and a
  sum and there is deliberately nothing finer to return.
- **Settled only.** A released reservation is work that did not happen; billing an
  institution's report for it would misrepresent both the student and the seat (§18.5).
- **Only what the seat covered.** Use before the seat was redeemed, after its term, or
  paid from credits the student bought themselves is the student's own, and never appears.
- **A non-admin gets a stranger's answer.** Asserted as byte equality between the two
  refusals, because a distinct refusal for "you are on a seat but not the admin" would
  confirm which institutions exist.

`GET /v1/me`'s `institution_admin` is asserted here too, beside the routes it tells a client
it may call.
"""

from __future__ import annotations

import csv
import io
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, text

from eulen.accounts.dependencies import STATE_ATTRIBUTE as ACCOUNTS_STATE
from eulen.accounts.institution_admin import SeatUsage, seat_usage, student_list_csv
from eulen.accounts.institutions import (
    EndedSeat,
    HeldSeat,
    Institution,
    InstitutionExport,
    InstitutionSeat,
    InstitutionStatus,
    ProvisionedSeats,
    SeatStatus,
    SeatTerm,
    cover,
    designate_admin,
    hash_key,
    held_seat,
    institution_of,
    lapse,
    lock_ended,
    pause_ended,
    provision,
    redeem,
    renew,
)
from eulen.accounts.metering import Action, CreditLedgerEntry, LedgerStatus, Pool
from eulen.accounts.models import Language, User
from eulen.accounts.subscriptions import (
    BillingInterval,
    EntitlementSnapshot,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    resolve,
    transition,
)
from eulen.data.engine import Database
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.accounts.institution_terms import EVIDENCE, OPERATOR, contract

ADMIN_TOKEN = "admin-token"
SEATS = "/v1/institution/seats"
USAGE = "/v1/institution/usage"
EXPORT = "/v1/institution/usage/export"


@pytest.fixture
async def admin(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    """The one designated admin account (§19.6). No roles, no grants — one column."""
    identity.issue(ADMIN_TOKEN, email="registrar@ju.edu.jo")
    response = await api.get("/v1/me", headers=bearer(ADMIN_TOKEN))
    assert response.status_code == 200
    return uuid.UUID(response.json()["id"])


@pytest.fixture
async def institution(database: Database, admin: uuid.UUID) -> ProvisionedSeats:
    """A three-seat institution the admin account administers."""
    async with database.session() as session:
        provisioned = await provision(
            session,
            **contract(),
            name="University of Jordan",
            tier=Tier.PLUS,
            seats=3,
            admin_user_id=admin,
        )
        session.expunge_all()
        return provisioned


async def _student(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    *,
    token: str,
    email: str,
) -> uuid.UUID:
    identity.issue(token, email=email)
    response = await api.get("/v1/me", headers=bearer(token))
    assert response.status_code == 200
    return uuid.UUID(response.json()["id"])


async def _claim(
    database: Database, key: str, user_id: uuid.UUID, *, at: datetime | None = None
) -> InstitutionSeat:
    """Redeem `key` for the account as `POST /v1/billing/redeem-key` does — the claim and the
    account put on the seat (`cover`), in one transaction — returning the seat with its
    `redeemed_at` and term.

    Both halves, because usage follows the plan's history: a claim alone writes no snapshot
    and leaves the account on whatever plan it had, which is not a redemption.
    """
    now = at or datetime.now(UTC)
    async with database.session() as session:
        seat = await redeem(session, key=key, user_id=user_id, now=now)
        assert seat is not None
        institution = await institution_of(session, seat)
        await cover(
            session,
            user_id,
            HeldSeat(seat=seat, institution=institution),
            reason=TransitionReason.SEAT_REDEEMED,
            at=now,
        )
        session.expunge(seat)
        return seat


async def _spend(
    database: Database,
    user_id: uuid.UUID,
    *,
    status: LedgerStatus,
    estimated: str,
    settled: str | None,
    at: datetime | None = None,
    from_overage: bool = False,
) -> None:
    """One ledger row, written directly: this module is about what the dashboard reads,
    not about how a reservation gets there.

    Stamped from this process's clock (now, unless `at` says otherwise) rather than left to
    the database's `now()`, because the seat's `redeemed_at` is stamped from the same clock
    and the usage window compares the two.
    """
    async with database.session() as session:
        session.add(
            CreditLedgerEntry(
                user_id=user_id,
                reservation_id=uuid.uuid4(),
                action=Action.REASONING_MESSAGE,
                pool=Pool.GENERAL,
                status=status,
                held_credits=Decimal(estimated),
                charged_credits=None if settled is None else Decimal(settled),
                from_overage=from_overage,
                created_at=at or datetime.now(UTC),
            )
        )


# --------------------------------------------------- GET /v1/institution/seats ---


async def test_the_admin_sees_the_pool_they_bought(
    api: httpx2.AsyncClient, institution: ProvisionedSeats
) -> None:
    """§19.6's seat view: what was purchased, and how much of it is in use."""
    response = await api.get(SEATS, headers=bearer(ADMIN_TOKEN))

    assert response.status_code == 200
    body = response.json()
    assert body["institution_id"] == str(institution.institution.id)
    assert body["institution_name"] == "University of Jordan"
    assert body["tier"] == Tier.PLUS
    assert body["seats_purchased"] == 3
    assert body["seats_redeemed"] == 0
    assert len(body["seats"]) == 3


async def test_an_unredeemed_seat_names_no_holder(
    api: httpx2.AsyncClient, institution: ProvisionedSeats
) -> None:
    """An available seat is a seat, not a person. The fields that would name one are
    null rather than absent, so a client renders a row either way."""
    response = await api.get(SEATS, headers=bearer(ADMIN_TOKEN))

    seat = response.json()["seats"][0]
    assert seat["status"] == "available"
    assert seat["holder_user_id"] is None
    assert seat["holder_email"] is None
    assert seat["redeemed_at"] is None


async def test_a_redeemed_seat_names_who_holds_it(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
) -> None:
    """§19.6's dashboard shows who holds each seat, so an institution reconciling its
    pool against its own roster has an identifier it recognises."""
    student = await _student(api, identity, token="s1", email="student@ju.edu.jo")
    await _claim(database, institution.keys[0], student)

    response = await api.get(SEATS, headers=bearer(ADMIN_TOKEN))

    body = response.json()
    assert body["seats_redeemed"] == 1
    held = [seat for seat in body["seats"] if seat["holder_user_id"] == str(student)]
    assert len(held) == 1
    assert held[0]["holder_email"] == "student@ju.edu.jo"
    assert held[0]["redeemed_at"] is not None


async def test_the_seats_are_listed_in_one_order(
    api: httpx2.AsyncClient, database: Database, admin: uuid.UUID
) -> None:
    """Seats minted together share the instant they were made at, so their ids settle the order:
    two reads of the page never shuffle it."""
    async with database.session() as session:
        await provision(
            session,
            **contract(),
            name="University of Jordan",
            tier=Tier.PLUS,
            seats=8,
            admin_user_id=admin,
        )

    seats = (await api.get(SEATS, headers=bearer(ADMIN_TOKEN))).json()["seats"]

    listed = [seat["seat_id"] for seat in seats]
    assert len(listed) == 8
    assert listed == sorted(listed)


async def test_a_holder_who_deletes_their_account_is_shown_no_longer(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
) -> None:
    """§4.6: a deleted account is hidden at once, from its institution as from everyone. The
    seat is still in use; who held it and what they did are gone from the list, the usage view,
    its totals and the file."""
    leaving = await _student(api, identity, token="s1", email="leaving@ju.edu.jo")
    staying = await _student(api, identity, token="s2", email="staying@ju.edu.jo")
    left = await _claim(database, institution.keys[0], leaving)
    await _claim(database, institution.keys[1], staying)
    await _spend(database, leaving, status=LedgerStatus.SETTLED, estimated="2", settled="2")
    await _spend(database, staying, status=LedgerStatus.SETTLED, estimated="1", settled="1")

    assert (await api.delete("/v1/me", headers=bearer("s1"))).status_code == 204
    seats = await api.get(SEATS, headers=bearer(ADMIN_TOKEN))
    usage = await api.get(USAGE, headers=bearer(ADMIN_TOKEN))
    export = await api.get(EXPORT, headers=bearer(ADMIN_TOKEN))

    for answer in (seats, usage, export):
        assert "staying@ju.edu.jo" in answer.text
        assert "leaving@ju.edu.jo" not in answer.text
        assert str(leaving) not in answer.text
    assert seats.json()["seats_redeemed"] == 2
    (held,) = [seat for seat in seats.json()["seats"] if seat["seat_id"] == str(left.id)]
    assert (held["status"], held["holder_email"]) == ("redeemed", None)
    assert [seat["user_id"] for seat in usage.json()["seats"]] == [str(staying)]
    assert usage.json()["total_actions"] == 1
    assert Decimal(usage.json()["total_credits_spent"]) == Decimal(1)
    assert len(_rows(export.content)) == 2


async def test_the_seat_list_never_carries_a_display_name(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
) -> None:
    """A display name is a student's own presentation choice, and a seat list is not the
    place it becomes visible to their university.

    Asserted against the serialized body rather than a named field, so a serializer that
    later widens what it returns fails this rather than quietly disclosing it.
    """
    student = await _student(api, identity, token="s1", email="student@ju.edu.jo")
    await _claim(database, institution.keys[0], student)
    async with database.session() as session:
        held = await session.get(User, student)
        assert held is not None
        held.display_name = "Layla"

    response = await api.get(SEATS, headers=bearer(ADMIN_TOKEN))

    assert "Layla" not in response.text


async def test_a_second_institution_is_invisible(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
) -> None:
    """Every query filters on the institution resolved from the caller, never on an id
    the request supplied — there is no institution parameter, so there is no tenant
    filter to forget (§32.21)."""
    other_admin = await _student(api, identity, token="other", email="registrar@yu.edu.jo")
    async with database.session() as session:
        await provision(
            session,
            **contract(),
            name="Yarmouk University",
            tier=Tier.MAX,
            seats=5,
            admin_user_id=other_admin,
        )

    response = await api.get(SEATS, headers=bearer(ADMIN_TOKEN))

    assert response.json()["seats_purchased"] == 3
    assert "Yarmouk" not in response.text


async def test_a_non_admin_gets_a_strangers_answer(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
) -> None:
    """§19.6: one designated admin account, and no permission system.

    A student *on a seat* is refused identically to someone with no institution at all —
    a distinct refusal would confirm which institutions exist, and would be the first
    rung of the role system §19.6 says does not exist at MVP.
    """
    holder = await _student(api, identity, token="seat-holder", email="student@ju.edu.jo")
    await _claim(database, institution.keys[0], holder)
    await _student(api, identity, token="stranger", email="nobody@example.com")

    on_a_seat = await api.get(SEATS, headers=bearer("seat-holder"))
    unrelated = await api.get(SEATS, headers=bearer("stranger"))

    assert on_a_seat.status_code == 403
    assert unrelated.status_code == 403
    assert on_a_seat.json() == unrelated.json()


async def test_the_seat_view_needs_authentication(api: httpx2.AsyncClient) -> None:
    response = await api.get(SEATS)

    assert response.status_code == 401


async def test_the_seat_view_states_the_standing_and_the_term(
    api: httpx2.AsyncClient, database: Database, institution: ProvisionedSeats
) -> None:
    """The page shows the plan's term and whether it has lapsed, as the backend holds them:
    the latest seat's `paid_through` (what a renewal extends) and the operator-set status,
    through a lapse and the renewal that reverses it (§32.100, §32.101)."""
    institution_id = institution.institution.id
    async with database.session() as session:
        term = max(
            seat.paid_through
            for seat in (
                await session.execute(
                    select(InstitutionSeat).where(InstitutionSeat.institution_id == institution_id)
                )
            ).scalars()
        )

    active = (await api.get(SEATS, headers=bearer(ADMIN_TOKEN))).json()
    async with database.session() as session:
        await lapse(
            session, institution_id, actor=OPERATOR, evidence=EVIDENCE, at=datetime.now(UTC)
        )
    lapsed = (await api.get(SEATS, headers=bearer(ADMIN_TOKEN))).json()
    renewed_to = term + timedelta(days=365)
    async with database.session() as session:
        await renew(
            session,
            institution_id,
            paid_through=renewed_to,
            actor=OPERATOR,
            evidence=EVIDENCE,
            at=datetime.now(UTC),
        )
    renewed = (await api.get(SEATS, headers=bearer(ADMIN_TOKEN))).json()

    assert active["status"] == "active"
    assert datetime.fromisoformat(active["paid_through"]) == term
    assert lapsed["status"] == "lapsed"
    assert datetime.fromisoformat(lapsed["paid_through"]) == term
    assert renewed["status"] == "active"
    assert datetime.fromisoformat(renewed["paid_through"]) == renewed_to


# --------------------------------------------------- GET /v1/institution/usage ---


async def test_usage_is_reported_per_seat_holder(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
) -> None:
    """§19.6's usage view: how much each seat is used, and nothing about what for."""
    student = await _student(api, identity, token="s1", email="student@ju.edu.jo")
    await _claim(database, institution.keys[0], student)
    await _spend(database, student, status=LedgerStatus.SETTLED, estimated="2.4", settled="2.0")
    await _spend(database, student, status=LedgerStatus.SETTLED, estimated="1.4", settled="1.5")

    response = await api.get(USAGE, headers=bearer(ADMIN_TOKEN))

    assert response.status_code == 200
    body = response.json()
    assert body["institution_id"] == str(institution.institution.id)
    assert len(body["seats"]) == 1
    assert body["seats"][0]["user_id"] == str(student)
    assert body["seats"][0]["email"] == "student@ju.edu.jo"
    assert body["seats"][0]["actions"] == 2
    assert Decimal(body["seats"][0]["credits_spent"]) == Decimal("3.5")


async def test_unsettled_work_is_not_reported_as_spend(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
) -> None:
    """§18.5: a released reservation is work that did not happen, and a reserved one has
    not happened yet. Counting either would bill an institution's report for a failure
    the student was never charged for."""
    student = await _student(api, identity, token="s1", email="student@ju.edu.jo")
    await _claim(database, institution.keys[0], student)
    await _spend(database, student, status=LedgerStatus.SETTLED, estimated="2.4", settled="2.0")
    await _spend(database, student, status=LedgerStatus.RELEASED, estimated="2.4", settled=None)
    await _spend(database, student, status=LedgerStatus.RESERVED, estimated="2.4", settled=None)

    response = await api.get(USAGE, headers=bearer(ADMIN_TOKEN))

    seat = response.json()["seats"][0]
    assert seat["actions"] == 1
    assert Decimal(seat["credits_spent"]) == Decimal("2.0")


async def test_a_seat_holder_who_has_done_nothing_still_appears(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
) -> None:
    """An unused seat is the most useful row on the page for an institution deciding
    whether to renew, so it is a zero rather than an omission."""
    student = await _student(api, identity, token="s1", email="student@ju.edu.jo")
    await _claim(database, institution.keys[0], student)

    response = await api.get(USAGE, headers=bearer(ADMIN_TOKEN))

    seat = response.json()["seats"][0]
    assert seat["actions"] == 0
    assert Decimal(seat["credits_spent"]) == Decimal(0)


async def test_usage_discloses_no_content_and_nothing_per_turn(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
) -> None:
    """The second and third limits §19.6 puts on this view, asserted as the shape of the
    row: an aggregate per seat, with no field a per-turn feed could be assembled from.

    An institution bought seats, not an activity log of a named student's study habits.
    """
    student = await _student(api, identity, token="s1", email="student@ju.edu.jo")
    await _claim(database, institution.keys[0], student)
    await _spend(database, student, status=LedgerStatus.SETTLED, estimated="2.4", settled="2.0")

    response = await api.get(USAGE, headers=bearer(ADMIN_TOKEN))

    assert set(response.json()["seats"][0]) == {
        "seat_id",
        "user_id",
        "email",
        "actions",
        "credits_spent",
    }
    assert Action.REASONING_MESSAGE.value not in response.text


async def test_another_institutions_students_are_not_counted(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
) -> None:
    """The usage query joins through this institution's own seats, so a student on
    another institution's seat — spending on the same instance — never appears."""
    other_admin = await _student(api, identity, token="other", email="registrar@yu.edu.jo")
    async with database.session() as session:
        elsewhere = await provision(
            session,
            **contract(),
            name="Yarmouk University",
            tier=Tier.PLUS,
            seats=2,
            admin_user_id=other_admin,
        )
        session.expunge_all()

    theirs = await _student(api, identity, token="s2", email="student@yu.edu.jo")
    await _claim(database, elsewhere.keys[0], theirs)
    await _spend(database, theirs, status=LedgerStatus.SETTLED, estimated="9.0", settled="9.0")

    response = await api.get(USAGE, headers=bearer(ADMIN_TOKEN))

    assert response.json()["seats"] == []
    assert str(theirs) not in response.text


async def test_a_non_admin_is_refused_the_usage_view(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, institution: ProvisionedSeats
) -> None:
    """The same refusal, in the same place, for the same reason as the seat view."""
    await _student(api, identity, token="stranger", email="nobody@example.com")

    response = await api.get(USAGE, headers=bearer("stranger"))

    assert response.status_code == 403


async def test_the_usage_view_needs_authentication(api: httpx2.AsyncClient) -> None:
    response = await api.get(USAGE)

    assert response.status_code == 401


async def test_usage_from_before_the_seat_was_redeemed_is_not_the_institutions(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
) -> None:
    """A student's account has a life before the seat — a plan they paid for themselves —
    and that use is theirs. The window opens at `redeemed_at`, inclusive."""
    student = await _student(api, identity, token="s1", email="student@ju.edu.jo")
    seat = await _claim(database, institution.keys[0], student)
    assert seat.redeemed_at is not None
    before = seat.redeemed_at - timedelta(days=30)
    await _spend(
        database, student, status=LedgerStatus.SETTLED, estimated="9", settled="9", at=before
    )
    await _spend(
        database,
        student,
        status=LedgerStatus.SETTLED,
        estimated="1",
        settled="1",
        at=seat.redeemed_at,
    )

    response = await api.get(USAGE, headers=bearer(ADMIN_TOKEN))

    row = response.json()["seats"][0]
    assert row["actions"] == 1
    assert Decimal(row["credits_spent"]) == Decimal(1)


async def test_usage_after_the_seats_term_is_not_the_institutions(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
) -> None:
    """Past its `paid_through` the seat no longer covers the student — the personal-card
    fallback or another institution's seat does — so the window closes there, exclusive."""
    student = await _student(api, identity, token="s1", email="student@ju.edu.jo")
    seat = await _claim(database, institution.keys[0], student)
    await _spend(
        database,
        student,
        status=LedgerStatus.SETTLED,
        estimated="2",
        settled="2",
        at=seat.paid_through - timedelta(seconds=1),
    )
    await _spend(
        database,
        student,
        status=LedgerStatus.SETTLED,
        estimated="7",
        settled="7",
        at=seat.paid_through,
    )
    await _spend(
        database,
        student,
        status=LedgerStatus.SETTLED,
        estimated="8",
        settled="8",
        at=seat.paid_through + timedelta(days=10),
    )

    response = await api.get(USAGE, headers=bearer(ADMIN_TOKEN))

    row = response.json()["seats"][0]
    assert row["actions"] == 1
    assert Decimal(row["credits_spent"]) == Decimal(2)


async def test_credits_the_student_bought_are_their_own(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
) -> None:
    """§19.6's overage row: usage beyond the seat is paid individually, on the student's own
    card. An action paid from those purchased credits is not use of the institution's seat."""
    student = await _student(api, identity, token="s1", email="student@ju.edu.jo")
    await _claim(database, institution.keys[0], student)
    await _spend(database, student, status=LedgerStatus.SETTLED, estimated="3", settled="3")
    await _spend(
        database,
        student,
        status=LedgerStatus.SETTLED,
        estimated="5",
        settled="5",
        from_overage=True,
    )

    response = await api.get(USAGE, headers=bearer(ADMIN_TOKEN))

    body = response.json()
    assert body["seats"][0]["actions"] == 1
    assert Decimal(body["seats"][0]["credits_spent"]) == Decimal(3)
    assert body["total_actions"] == 1
    assert Decimal(body["total_credits_spent"]) == Decimal(3)


async def test_the_totals_are_the_sum_of_the_seats_and_each_row_names_its_seat(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
) -> None:
    """The totals are summed here, exactly, so a client never re-adds decimals; and each row
    carries the seat it is of, so a client joins usage to the seat list without matching
    addresses. Ordered by address."""
    first = await _student(api, identity, token="s1", email="b-student@ju.edu.jo")
    second = await _student(api, identity, token="s2", email="a-student@ju.edu.jo")
    first_seat = await _claim(database, institution.keys[0], first)
    second_seat = await _claim(database, institution.keys[1], second)
    await _spend(database, first, status=LedgerStatus.SETTLED, estimated="1", settled="0.1")
    await _spend(database, first, status=LedgerStatus.SETTLED, estimated="1", settled="0.2")
    await _spend(database, second, status=LedgerStatus.SETTLED, estimated="1", settled="1.05")
    await _spend(database, second, status=LedgerStatus.RELEASED, estimated="4", settled=None)

    response = await api.get(USAGE, headers=bearer(ADMIN_TOKEN))

    body = response.json()
    assert [row["email"] for row in body["seats"]] == ["a-student@ju.edu.jo", "b-student@ju.edu.jo"]
    assert [row["seat_id"] for row in body["seats"]] == [str(second_seat.id), str(first_seat.id)]
    assert body["total_actions"] == 3
    assert Decimal(body["total_credits_spent"]) == Decimal("1.35")
    assert body["total_actions"] == sum(row["actions"] for row in body["seats"])
    assert Decimal(body["total_credits_spent"]) == sum(
        (Decimal(row["credits_spent"]) for row in body["seats"]), Decimal(0)
    )
    listed = (await api.get(SEATS, headers=bearer(ADMIN_TOKEN))).json()["seats"]
    assert {row["seat_id"] for row in body["seats"]} <= {seat["seat_id"] for seat in listed}


async def test_an_institution_with_no_holders_reports_zero_totals(
    api: httpx2.AsyncClient, institution: ProvisionedSeats
) -> None:
    response = await api.get(USAGE, headers=bearer(ADMIN_TOKEN))

    body = response.json()
    assert body["seats"] == []
    assert body["total_actions"] == 0
    assert Decimal(body["total_credits_spent"]) == Decimal(0)


# ----------------------------------- usage the seat paid for, through the plan's history ---
#
# The founders' decision of 2026-12-12: a charge counts toward a seat only where, at the
# instant it was admitted, the account was attached to that seat, its plan was `institutional`,
# and the institution's term in force had not ended. Each case below drives the plan through
# the functions that move it in production, at explicit instants, and places charges on both
# sides of every boundary. Amounts are distinct powers of two, so a total names exactly which
# charges were counted.

START = datetime(2025, 9, 1, 9, 0, tzinfo=UTC)
"""A fixed origin for the timelines below: the cases are about instants relative to one
another, and a seat sweep or a renewal is driven with them explicitly."""

SECOND = timedelta(seconds=1)


async def _account(database: Database, email: str) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=email)
        session.add(user)
        await session.flush()
        return user.id


async def _provisioned(
    database: Database,
    *,
    name: str,
    at: datetime,
    paid_through: datetime,
    tier: Tier = Tier.PLUS,
) -> ProvisionedSeats:
    async with database.session() as session:
        provisioned = await provision(
            session,
            name=name,
            tier=tier,
            seats=2,
            paid_through=paid_through,
            actor=OPERATOR,
            evidence=EVIDENCE,
            at=at,
        )
        session.expunge_all()
        return provisioned


async def _charges(
    database: Database, user_id: uuid.UUID, instants: dict[str, datetime]
) -> dict[str, Decimal]:
    """One settled charge at each instant, each a distinct power of two."""
    amounts: dict[str, Decimal] = {}
    for index, (label, at) in enumerate(instants.items()):
        amount = Decimal(2) ** index
        await _spend(
            database,
            user_id,
            status=LedgerStatus.SETTLED,
            estimated=str(amount),
            settled=str(amount),
            at=at,
        )
        amounts[label] = amount
    return amounts


async def _usage_of(database: Database, institution_id: uuid.UUID, user_id: uuid.UUID) -> SeatUsage:
    async with database.session() as session:
        rows = [row for row in await seat_usage(session, institution_id) if row.user_id == user_id]
    assert len(rows) == 1
    return rows[0]


def _counted(amounts: dict[str, Decimal], labels: set[str]) -> tuple[int, Decimal]:
    return len(labels), sum((amounts[label] for label in labels), Decimal(0))


async def _resume(database: Database, user_id: uuid.UUID, *, at: datetime) -> None:
    """A personal plan ended while the seat was still paid for: `billing.service._resume_seat`."""
    async with database.session() as session:
        current = await resolve(session, user_id, for_update=True)
        held = await held_seat(session, current, now=at)
        assert held is not None
        await cover(session, user_id, held, reason=TransitionReason.SEAT_RESUMED, at=at)


async def _personal_plan(
    database: Database, user_id: uuid.UUID, *, at: datetime, reason: TransitionReason
) -> None:
    """The student's own card takes over, as the webhook (`CHECKOUT`) or the seat sweep
    (`SEAT_FALLBACK`) records it: active, monthly, with a Stripe subscription on file."""
    async with database.session() as session:
        await transition(
            session,
            user_id,
            tier=Tier.PLUS,
            status=SubscriptionStatus.ACTIVE,
            reason=reason,
            at=at,
            billing_interval=BillingInterval.MONTH,
            stripe_customer_id="cus_student",
            stripe_subscription_id=f"sub_{reason.value}",
            current_period_end=at + timedelta(days=30),
        )


async def _paused_at_term_end(
    database: Database, seat: InstitutionSeat, user_id: uuid.UUID, *, swept_at: datetime
) -> None:
    """The seat sweep pausing a holder whose seat ran out (`SEAT_LAPSED`, dated to the term)."""
    async with database.session() as session:
        ended = await lock_ended(
            session,
            SeatTerm(
                user_id=user_id,
                seat_id=seat.id,
                institution_name="",
                tier=Tier.PLUS,
                paid_through=seat.paid_through,
                noticed=False,
            ),
            now=swept_at,
        )
        assert isinstance(ended, EndedSeat)
        await pause_ended(session, ended)


async def _renewed(
    database: Database, institution_id: uuid.UUID, *, at: datetime, paid_through: datetime
) -> None:
    async with database.session() as session:
        renewal = await renew(
            session,
            institution_id,
            paid_through=paid_through,
            actor=OPERATOR,
            evidence=EVIDENCE,
            at=at,
        )
        assert renewal is not None and renewal.changed


async def test_a_personal_plan_bought_while_on_the_seat_is_not_the_institutions(
    database: Database,
) -> None:
    """(a) A student on a seat buys a plan of their own; the seat waits behind it, and takes
    over again when it ends. Only the seat's own days count: up to the instant the personal
    plan took over, and from the instant the seat resumed."""
    term_end = START + timedelta(days=365)
    pool = await _provisioned(database, name="Petra", at=START, paid_through=term_end)
    student = await _account(database, "a@petra.edu.jo")
    redeemed = START + timedelta(days=1)
    await _claim(database, pool.keys[0], student, at=redeemed)
    bought = START + timedelta(days=10)
    await _personal_plan(database, student, at=bought, reason=TransitionReason.CHECKOUT)
    resumed = START + timedelta(days=20)
    await _resume(database, student, at=resumed)

    amounts = await _charges(
        database,
        student,
        {
            "at redemption": redeemed,
            "just before the personal plan": bought - SECOND,
            "as the personal plan took over": bought,
            "on the personal plan": bought + timedelta(days=5),
            "just before the seat resumed": resumed - SECOND,
            "as the seat resumed": resumed,
            "back on the seat": resumed + timedelta(days=1),
        },
    )

    usage = await _usage_of(database, pool.institution.id, student)
    assert (usage.actions, usage.credits_spent) == _counted(
        amounts,
        {
            "at redemption",
            "just before the personal plan",
            "as the seat resumed",
            "back on the seat",
        },
    )


async def test_a_renewal_does_not_claim_the_gap_the_students_own_card_covered(
    database: Database,
) -> None:
    """(b) The seat ended, the student's own card took over (`SEAT_FALLBACK`), and a renewal
    while they were on it extended every seat across that gap. The fallback's days were the
    student's: nothing from the term's end until the seat resumed is the institution's."""
    term_end = START + timedelta(days=100)
    pool = await _provisioned(database, name="Mutah", at=START, paid_through=term_end)
    student = await _account(database, "b@mutah.edu.jo")
    await _claim(database, pool.keys[0], student, at=START + timedelta(days=1))
    fallback = term_end + timedelta(hours=1)
    await _personal_plan(database, student, at=fallback, reason=TransitionReason.SEAT_FALLBACK)
    renewed = term_end + timedelta(days=10)
    await _renewed(
        database, pool.institution.id, at=renewed, paid_through=term_end + timedelta(days=400)
    )
    resumed = term_end + timedelta(days=40)
    await _resume(database, student, at=resumed)

    amounts = await _charges(
        database,
        student,
        {
            "last second of the term": term_end - SECOND,
            "at the term's end": term_end,
            "before the fallback was recorded": fallback - SECOND,
            "as the fallback took over": fallback,
            "as the renewal landed": renewed,
            "on the fallback after the renewal": renewed + timedelta(days=1),
            "just before the seat resumed": resumed - SECOND,
            "as the seat resumed": resumed,
            "back on the seat": resumed + timedelta(days=1),
        },
    )

    usage = await _usage_of(database, pool.institution.id, student)
    assert (usage.actions, usage.credits_spent) == _counted(
        amounts, {"last second of the term", "as the seat resumed", "back on the seat"}
    )


async def test_a_pause_at_the_term_end_counts_nothing_until_the_renewal_resumes_it(
    database: Database,
) -> None:
    """The sweep paused the holder at the seat's own date (`SEAT_LAPSED`, dated to it), and a
    renewal later put them back (`SEAT_RESUMED`, at the renewal)."""
    term_end = START + timedelta(days=100)
    pool = await _provisioned(database, name="Hashemite", at=START, paid_through=term_end)
    student = await _account(database, "c@hu.edu.jo")
    seat = await _claim(database, pool.keys[0], student, at=START + timedelta(days=1))
    await _paused_at_term_end(database, seat, student, swept_at=term_end + timedelta(hours=2))
    renewed = term_end + timedelta(days=10)
    await _renewed(
        database, pool.institution.id, at=renewed, paid_through=term_end + timedelta(days=400)
    )

    amounts = await _charges(
        database,
        student,
        {
            "last second of the term": term_end - SECOND,
            "at the term's end": term_end,
            "while paused": term_end + timedelta(days=5),
            "just before the renewal": renewed - SECOND,
            "as the renewal resumed the seat": renewed,
            "after the renewal": renewed + timedelta(days=1),
        },
    )

    usage = await _usage_of(database, pool.institution.id, student)
    assert (usage.actions, usage.credits_spent) == _counted(
        amounts,
        {"last second of the term", "as the renewal resumed the seat", "after the renewal"},
    )


async def test_a_holder_the_sweep_had_not_reached_is_not_counted_past_the_term(
    database: Database,
) -> None:
    """The lag case: the account still reads `institutional` after the term ended, because the
    sweep had not run, and a renewal arrived later. The term in force had ended, so the days
    between are not the institution's; from the renewal they are."""
    term_end = START + timedelta(days=100)
    pool = await _provisioned(database, name="Yarmouk", at=START, paid_through=term_end)
    student = await _account(database, "d@yu.edu.jo")
    await _claim(database, pool.keys[0], student, at=START + timedelta(days=1))
    renewed = term_end + timedelta(days=5)
    await _renewed(
        database, pool.institution.id, at=renewed, paid_through=term_end + timedelta(days=400)
    )

    amounts = await _charges(
        database,
        student,
        {
            "last second of the term": term_end - SECOND,
            "at the term's end": term_end,
            "just before the renewal": renewed - SECOND,
            "as the renewal landed": renewed,
            "after the renewal": renewed + timedelta(days=1),
        },
    )

    usage = await _usage_of(database, pool.institution.id, student)
    assert (usage.actions, usage.credits_spent) == _counted(
        amounts, {"last second of the term", "as the renewal landed", "after the renewal"}
    )


async def test_a_seat_redeemed_elsewhere_ends_the_first_institutions_count(
    database: Database,
) -> None:
    """The first seat ended and paused its holder; they redeemed another institution's seat;
    then the first institution renewed. What they did after the second redemption is the second
    institution's, and the first sees none of it — the renewal does not resume them."""
    term_end = START + timedelta(days=100)
    first = await _provisioned(database, name="Jordan", at=START, paid_through=term_end)
    second = await _provisioned(
        database, name="Balqa", at=START, paid_through=START + timedelta(days=500)
    )
    student = await _account(database, "e@ju.edu.jo")
    seat = await _claim(database, first.keys[0], student, at=START + timedelta(days=1))
    await _paused_at_term_end(database, seat, student, swept_at=term_end + timedelta(hours=2))
    moved = term_end + timedelta(days=5)
    await _claim(database, second.keys[0], student, at=moved)
    renewed = term_end + timedelta(days=10)
    await _renewed(
        database, first.institution.id, at=renewed, paid_through=term_end + timedelta(days=400)
    )

    amounts = await _charges(
        database,
        student,
        {
            "on the first seat": term_end - SECOND,
            "while paused": moved - SECOND,
            "as the second seat was redeemed": moved,
            "after the first renewed": renewed + timedelta(days=1),
        },
    )

    on_first = await _usage_of(database, first.institution.id, student)
    on_second = await _usage_of(database, second.institution.id, student)
    assert (on_first.actions, on_first.credits_spent) == _counted(amounts, {"on the first seat"})
    assert (on_second.actions, on_second.credits_spent) == _counted(
        amounts, {"as the second seat was redeemed", "after the first renewed"}
    )


async def test_a_same_tier_second_redemption_moves_the_count_though_no_snapshot_records_it(
    database: Database,
) -> None:
    """The sweep had not reached the first seat when the student redeemed a second one at the
    same tier: the plan stayed `institutional` Plus, so the transition wrote no snapshot. Which
    seat an account is on comes from the order it redeemed them in, so the second redemption
    still ends the first institution's count."""
    term_end = START + timedelta(days=100)
    first = await _provisioned(database, name="Philadelphia", at=START, paid_through=term_end)
    second = await _provisioned(
        database, name="Zarqa", at=START, paid_through=START + timedelta(days=500)
    )
    student = await _account(database, "f@philadelphia.edu.jo")
    await _claim(database, first.keys[0], student, at=START + timedelta(days=1))
    async with database.session() as session:
        before = await session.scalar(
            select(func.count())
            .select_from(EntitlementSnapshot)
            .where(EntitlementSnapshot.user_id == student)
        )
    moved = term_end + timedelta(days=5)
    await _claim(database, second.keys[0], student, at=moved)
    async with database.session() as session:
        after = await session.scalar(
            select(func.count())
            .select_from(EntitlementSnapshot)
            .where(EntitlementSnapshot.user_id == student)
        )
    renewed = term_end + timedelta(days=10)
    await _renewed(
        database, first.institution.id, at=renewed, paid_through=term_end + timedelta(days=400)
    )

    amounts = await _charges(
        database,
        student,
        {
            "on the first seat": term_end - SECOND,
            "after the first term, before the second seat": moved - SECOND,
            "as the second seat was redeemed": moved,
            "after the first renewed": renewed + timedelta(days=1),
        },
    )

    assert after == before
    on_first = await _usage_of(database, first.institution.id, student)
    on_second = await _usage_of(database, second.institution.id, student)
    assert (on_first.actions, on_first.credits_spent) == _counted(amounts, {"on the first seat"})
    assert (on_second.actions, on_second.credits_spent) == _counted(
        amounts, {"as the second seat was redeemed", "after the first renewed"}
    )


async def test_an_institution_provisioned_before_its_history_was_recorded_keeps_its_first_term(
    database: Database,
) -> None:
    """An institution provisioned before migration 0050 has no `provisioned` event: 0050 gave
    its seats one year from the institution's creation and recorded nothing else. That year is
    its term in force until its first renewal, so its usage is neither lost nor extended."""
    term_end = START + timedelta(days=365)
    async with database.session() as session:
        institution = Institution(
            name="Al al-Bayt",
            tier=Tier.PLUS,
            billing_interval=BillingInterval.YEAR,
            seat_count=1,
            discount=Decimal(0),
            status=InstitutionStatus.ACTIVE,
            created_at=START,
        )
        session.add(institution)
        await session.flush()
        key = "ABCDE-FGHJK-LMNPQ-RSTUV-WXYZ2-34567"
        session.add(
            InstitutionSeat(
                institution_id=institution.id,
                activation_key_hash=hash_key(key),
                status=SeatStatus.AVAILABLE,
                paid_through=term_end,
            )
        )
        institution_id = institution.id
    student = await _account(database, "g@aabu.edu.jo")
    await _claim(database, key, student, at=START + timedelta(days=1))
    renewed = term_end + timedelta(days=15)
    await _renewed(
        database, institution_id, at=renewed, paid_through=term_end + timedelta(days=400)
    )

    amounts = await _charges(
        database,
        student,
        {
            "in the first term": START + timedelta(days=2),
            "last second of the first term": term_end - SECOND,
            "at the first term's end": term_end,
            "after the renewal": renewed + timedelta(days=1),
        },
    )

    usage = await _usage_of(database, institution_id, student)
    assert (usage.actions, usage.credits_spent) == _counted(
        amounts, {"in the first term", "last second of the first term", "after the renewal"}
    )


# ----------------------------------------- GET /v1/institution/usage/export: the file ---


def _rows(body: bytes) -> list[list[str]]:
    """The file as a spreadsheet reads it, after asserting its byte-level shape: a UTF-8
    byte-order mark, and CRLF after every record (RFC 4180)."""
    assert body.startswith(b"\xef\xbb\xbf")
    text = body.decode("utf-8-sig")
    assert text.endswith("\r\n")
    assert "\n" not in text.replace("\r\n", "")
    return list(csv.reader(io.StringIO(text, newline="")))


async def test_the_export_is_the_usage_views_rows_as_a_file(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
) -> None:
    """The same rows as `/usage`, in its order (email, then seat), with the same figures — and
    nothing it does not show: no seat ids, no keys, no unused seat, no totals row. Dates are
    the UTC day of the redemption; numbers are plain decimals a spreadsheet reads as numbers."""
    first = await _student(api, identity, token="s1", email="b-student@ju.edu.jo")
    second = await _student(api, identity, token="s2", email="a-student@ju.edu.jo")
    idle = await _student(api, identity, token="s3", email="c-student@ju.edu.jo")
    first_seat = await _claim(database, institution.keys[0], first)
    second_seat = await _claim(database, institution.keys[1], second)
    idle_seat = await _claim(database, institution.keys[2], idle)
    await _spend(database, first, status=LedgerStatus.SETTLED, estimated="1", settled="0.1")
    await _spend(database, first, status=LedgerStatus.SETTLED, estimated="1", settled="0.2")
    await _spend(database, second, status=LedgerStatus.SETTLED, estimated="2", settled="1.05")
    await _spend(database, second, status=LedgerStatus.SETTLED, estimated="2", settled="10")

    response = await api.get(EXPORT, headers=bearer(ADMIN_TOKEN))
    page = (await api.get(USAGE, headers=bearer(ADMIN_TOKEN))).json()

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert response.headers["cache-control"] == "no-store"
    today = datetime.now(UTC).date().isoformat()
    assert response.headers["content-disposition"] == (
        f'attachment; filename="eulen-students-{today}.csv"'
    )
    assert response.headers["content-language"] == "en"

    def day(seat: InstitutionSeat) -> str:
        assert seat.redeemed_at is not None
        return seat.redeemed_at.astimezone(UTC).date().isoformat()

    assert _rows(response.content) == [
        ["Email", "Activated (UTC)", "Actions", "Credits used"],
        ["a-student@ju.edu.jo", day(second_seat), "2", "11.05"],
        ["b-student@ju.edu.jo", day(first_seat), "2", "0.3"],
        ["c-student@ju.edu.jo", day(idle_seat), "0", "0"],
    ]
    for row, seat in zip(_rows(response.content)[1:], page["seats"], strict=True):
        assert row[0] == seat["email"]
        assert int(row[2]) == seat["actions"]
        assert Decimal(row[3]) == Decimal(seat["credits_spent"])
    for secret in (str(first_seat.id), institution.keys[0], str(first)):
        assert secret not in response.content.decode("utf-8-sig")


async def test_the_export_names_its_columns_in_the_admins_language(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
) -> None:
    """The headings follow the admin's saved language; the figures stay ASCII, because a
    spreadsheet reads them as numbers only in that form."""
    student = await _student(api, identity, token="s1", email="student@ju.edu.jo")
    await _claim(database, institution.keys[0], student)
    await _spend(database, student, status=LedgerStatus.SETTLED, estimated="3", settled="2.5")
    saved = await api.patch(
        "/v1/me/preferences", headers=bearer(ADMIN_TOKEN), json={"preferred_language": "ar"}
    )
    assert saved.status_code == 200

    response = await api.get(EXPORT, headers=bearer(ADMIN_TOKEN))

    rows = _rows(response.content)
    assert rows[0] == ["البريد الإلكتروني", "تاريخ التفعيل (UTC)", "الإجراءات", "الأرصدة المستخدمة"]
    assert rows[1][2:] == ["1", "2.5"]
    assert response.headers["content-language"] == "ar"


async def test_an_address_a_spreadsheet_would_run_is_written_inert(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
) -> None:
    """An address is the student's own text, and one starting with `=` is a formula to the
    spreadsheet an admin opens the file in. It is written with a leading `'`."""
    student = await _student(api, identity, token="s1", email="=HYPERLINK(1)@ju.edu.jo")
    await _claim(database, institution.keys[0], student)

    response = await api.get(EXPORT, headers=bearer(ADMIN_TOKEN))

    assert _rows(response.content)[1][0] == "'=HYPERLINK(1)@ju.edu.jo"


def test_every_cell_that_would_start_a_formula_is_neutralised() -> None:
    """OWASP's CSV-injection list, each as the first character of an address: `=`, `+`, `-`,
    `@`, tab and carriage return. A character anywhere else is left as it is."""
    redeemed = datetime(2026, 3, 1, 23, 30, tzinfo=UTC)
    emails = ["=1+1@x.jo", "+1@x.jo", "-1@x.jo", "@x@x.jo", "\tx@x.jo", "\rx@x.jo", "a=b@x.jo"]
    usage = [
        SeatUsage(
            seat_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            email=email,
            redeemed_at=redeemed,
            actions=0,
            credits_spent=Decimal(0),
        )
        for email in emails
    ]

    rows = _rows(student_list_csv(usage, Language.EN))

    assert [row[0] for row in rows[1:]] == [
        "'=1+1@x.jo",
        "'+1@x.jo",
        "'-1@x.jo",
        "'@x@x.jo",
        "'\tx@x.jo",
        "'\rx@x.jo",
        "a=b@x.jo",
    ]


def test_dates_are_utc_days_and_credits_are_plain_decimals() -> None:
    """The activation day is the UTC one, whatever the offset the instant was read with; credits
    are fixed-point, without exponent, grouping or trailing zeros."""
    east = timezone(timedelta(hours=3))
    usage = [
        SeatUsage(
            seat_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            email=f"{index}@x.jo",
            redeemed_at=datetime(2026, 3, 2, 1, 30, tzinfo=east),
            actions=actions,
            credits_spent=spent,
        )
        for index, (actions, spent) in enumerate(
            [
                (1, Decimal("0.000000")),
                (2, Decimal("1500.250000")),
                (3, Decimal("1E+3")),
                (4, Decimal("0.000001")),
            ]
        )
    ]

    rows = _rows(student_list_csv(usage, Language.EN))

    assert [row[1:] for row in rows[1:]] == [
        ["2026-03-01", "1", "0"],
        ["2026-03-01", "2", "1500.25"],
        ["2026-03-01", "3", "1000"],
        ["2026-03-01", "4", "0.000001"],
    ]


async def _exports(database: Database) -> list[InstitutionExport]:
    async with database.session() as session:
        found = list((await session.execute(select(InstitutionExport))).scalars().all())
        session.expunge_all()
        return found


async def test_each_export_leaves_one_audit_row(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
    admin: uuid.UUID,
) -> None:
    """Who took the file, for which institution, how many students it named and when — one row
    per file, written with the read."""
    student = await _student(api, identity, token="s1", email="student@ju.edu.jo")
    await _claim(database, institution.keys[0], student)
    before = datetime.now(UTC)

    first = await api.get(EXPORT, headers=bearer(ADMIN_TOKEN))
    second = await api.get(EXPORT, headers=bearer(ADMIN_TOKEN))

    after = datetime.now(UTC)
    assert (first.status_code, second.status_code) == (200, 200)
    rows = await _exports(database)
    assert len(rows) == 2
    for row in rows:
        assert row.institution_id == institution.institution.id
        assert row.admin_user_id == admin
        assert row.row_count == 1
        assert before <= row.at <= after


async def test_a_non_admin_is_refused_the_export_as_a_stranger_and_nothing_is_recorded(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
) -> None:
    """The seat and usage views' one refusal, byte for byte, for a seat holder and a stranger
    alike; an unauthenticated request is a `401`. No refusal writes an audit row."""
    holder = await _student(api, identity, token="seat-holder", email="student@ju.edu.jo")
    await _claim(database, institution.keys[0], holder)
    await _student(api, identity, token="stranger", email="nobody@example.com")

    on_a_seat = await api.get(EXPORT, headers=bearer("seat-holder"))
    unrelated = await api.get(EXPORT, headers=bearer("stranger"))
    anonymous = await api.get(EXPORT)

    assert on_a_seat.status_code == 403
    assert unrelated.status_code == 403
    assert on_a_seat.content == unrelated.content
    assert on_a_seat.json() == (await api.get(USAGE, headers=bearer("stranger"))).json()
    assert anonymous.status_code == 401
    assert await _exports(database) == []


async def test_exports_are_limited_per_hour_and_a_refused_one_is_not_recorded(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    institution: ProvisionedSeats,
    database: Database,
) -> None:
    """The admin's own hourly workload limit: a bare `429` with `Retry-After`, and no audit
    row for the file that was not produced."""
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    limited = runtime.settings.model_copy(update={"institution_export_rate_limit_per_hour": 2})
    setattr(api_app.state, ACCOUNTS_STATE, replace(runtime, settings=limited))

    answers = [await api.get(EXPORT, headers=bearer(ADMIN_TOKEN)) for _ in range(3)]

    assert [answer.status_code for answer in answers] == [200, 200, 429]
    assert int(answers[2].headers["retry-after"]) >= 1
    assert len(await _exports(database)) == 2


async def test_removing_the_admin_account_clears_the_audit_rows_reference_to_it(
    database: Database,
) -> None:
    """`ON DELETE SET NULL`: deletion is soft today (§4.6), but the audit row must never be
    what stops an account being removed. Proved with a raw delete, which is what the foreign
    key's action answers."""
    admin_id = await _account(database, "registrar@aabu.edu.jo")
    pool = await _provisioned(
        database, name="Tafila", at=START, paid_through=START + timedelta(days=365)
    )
    async with database.session() as session:
        session.add(
            InstitutionExport(
                institution_id=pool.institution.id,
                admin_user_id=admin_id,
                row_count=0,
                at=START,
            )
        )

    async with database.session() as session:
        await session.execute(text("DELETE FROM users WHERE id = :id"), {"id": admin_id})

    (row,) = await _exports(database)
    assert row.admin_user_id is None
    assert row.institution_id == pool.institution.id
    assert row.row_count == 0


# ------------------------------------------------- GET /v1/me: institution_admin ---


async def test_an_ordinary_account_is_not_an_institution_admin(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
) -> None:
    """A seat holder is not the admin: holding a seat grants nothing on the admin routes."""
    holder = await _student(api, identity, token="s1", email="student@ju.edu.jo")
    await _claim(database, institution.keys[0], holder)

    response = await api.get("/v1/me", headers=bearer("s1"))

    assert response.json()["institution_admin"] is False


async def test_the_designated_admin_is_told_so(
    api: httpx2.AsyncClient, institution: ProvisionedSeats
) -> None:
    """The flag and the routes agree: the account it is true for is the one they answer."""
    me = await api.get("/v1/me", headers=bearer(ADMIN_TOKEN))
    seats = await api.get(SEATS, headers=bearer(ADMIN_TOKEN))

    assert me.json()["institution_admin"] is True
    assert seats.status_code == 200


async def test_redesignating_the_admin_moves_the_flag(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    database: Database,
    institution: ProvisionedSeats,
) -> None:
    """One admin account, so designating another one takes the role from the first — the
    flag and the routes both move with it."""
    successor = await _student(api, identity, token="next", email="dean@ju.edu.jo")
    async with database.session() as session:
        designation = await designate_admin(
            session,
            institution.institution.id,
            email="Dean@JU.edu.jo",
            actor=OPERATOR,
            evidence=EVIDENCE,
            at=datetime.now(UTC),
        )
        assert designation is not None
        assert designation.changed is True

    former = await api.get("/v1/me", headers=bearer(ADMIN_TOKEN))
    current = await api.get("/v1/me", headers=bearer("next"))

    assert former.json()["institution_admin"] is False
    assert current.json()["id"] == str(successor)
    assert current.json()["institution_admin"] is True
    assert (await api.get(SEATS, headers=bearer(ADMIN_TOKEN))).status_code == 403
    assert (await api.get(SEATS, headers=bearer("next"))).status_code == 200


async def test_the_profile_and_preference_edits_carry_the_flag(
    api: httpx2.AsyncClient, institution: ProvisionedSeats
) -> None:
    """Every route that returns the account renders it in one place (`_me`), so an edit's
    response never tells a client the admin page has gone."""
    profile = await api.patch(
        "/v1/me/profile", headers=bearer(ADMIN_TOKEN), json={"display_name": "Registrar"}
    )
    preferences = await api.patch(
        "/v1/me/preferences", headers=bearer(ADMIN_TOKEN), json={"sounds_enabled": False}
    )

    assert profile.status_code == 200
    assert profile.json()["me"]["institution_admin"] is True
    assert preferences.status_code == 200
    assert preferences.json()["institution_admin"] is True
