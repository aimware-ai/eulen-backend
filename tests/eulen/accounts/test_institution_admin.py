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
- **A non-admin gets a stranger's answer.** Asserted as byte equality between the two
  refusals, because a distinct refusal for "you are on a seat but not the admin" would
  confirm which institutions exist.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import httpx2
import pytest

from eulen.accounts.institutions import ProvisionedSeats, provision, redeem
from eulen.accounts.metering import Action, CreditLedgerEntry, LedgerStatus, Pool
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Tier
from eulen.data.engine import Database
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.accounts.institution_terms import contract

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
            tier=Tier.MACH,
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


async def _claim(database: Database, key: str, user_id: uuid.UUID) -> None:
    async with database.session() as session:
        seat = await redeem(session, key=key, user_id=user_id, now=datetime.now(UTC))
        assert seat is not None


async def _spend(
    database: Database,
    user_id: uuid.UUID,
    *,
    status: LedgerStatus,
    estimated: str,
    settled: str | None,
) -> None:
    """One ledger row, written directly: this module is about what the dashboard reads,
    not about how a reservation gets there."""
    async with database.session() as session:
        session.add(
            CreditLedgerEntry(
                user_id=user_id,
                reservation_id=uuid.uuid4(),
                action=Action.HIGH_REASONING_MESSAGE,
                pool=Pool.GENERAL,
                status=status,
                held_credits=Decimal(estimated),
                charged_credits=None if settled is None else Decimal(settled),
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
    assert body["tier"] == Tier.MACH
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
            tier=Tier.ESCAPE,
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

    assert set(response.json()["seats"][0]) == {"user_id", "email", "actions", "credits_spent"}
    assert Action.HIGH_REASONING_MESSAGE.value not in response.text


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
            tier=Tier.MACH,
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
