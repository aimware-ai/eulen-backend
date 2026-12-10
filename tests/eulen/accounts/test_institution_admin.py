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

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx2
import pytest
from sqlalchemy import select

from eulen.accounts.institutions import (
    InstitutionSeat,
    ProvisionedSeats,
    designate_admin,
    lapse,
    provision,
    redeem,
    renew,
)
from eulen.accounts.metering import Action, CreditLedgerEntry, LedgerStatus, Pool
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Tier
from eulen.data.engine import Database
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.accounts.institution_terms import EVIDENCE, OPERATOR, contract

ADMIN_TOKEN = "admin-token"
SEATS = "/v1/institution/seats"
USAGE = "/v1/institution/usage"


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


async def _claim(database: Database, key: str, user_id: uuid.UUID) -> InstitutionSeat:
    """Redeem `key` for the account, returning the seat with its `redeemed_at` and term."""
    async with database.session() as session:
        seat = await redeem(session, key=key, user_id=user_id, now=datetime.now(UTC))
        assert seat is not None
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
