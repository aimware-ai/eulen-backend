"""The signed operator surface after provisioning: lapse, renewal and the history an operator
reads (§19.6, §32.100, §32.101).

**The lapse authority is this surface** (founder, 2026-10-22). Institutional money may
arrive by invoice, transfer or cash, so nothing the processor sends is the whole evidence of
non-payment — an operator decides, and the decision is recorded with who made it and on
what evidence. The assertions here are the three things that has to mean in practice:

- **Nothing unsigned reaches a lifecycle change**, and nothing unsigned is even parsed —
  the same posture provisioning has, because suspending an institution is as consequential
  as minting one.
- **A lapse is reversible and a renewal is the reversal.** A lapsed institution renews back
  to `active` without re-provisioning, and the holders its seats' end had paused are put
  back on the seats.
- **The history is complete and in order**, operator actions named and evidenced.
- **The admin account is designated here** (§19.6), by the address it signs in with, once
  per account and institution, recorded like any other operator action.
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from sqlalchemy import func, select

from eulen.accounts.institutions import (
    HeldSeat,
    Institution,
    InstitutionSeat,
    SeatStatus,
    cover,
    institution_of,
    redeem,
)
from eulen.accounts.models import User
from eulen.accounts.subscriptions import (
    SubscriptionStatus,
    Tier,
    TransitionReason,
    pause,
    resolve,
)
from eulen.data.engine import Database
from eulen.security.signed_requests import OPERATOR_SIGNATURE_HEADER
from tests.conftest import admin_signature
from tests.eulen.accounts.institution_terms import EVIDENCE, OPERATOR, signed_contract

PROVISION = "/internal/v1/admin/institutions"


def _signed(method: str, target: str, body: dict[str, Any] | None) -> tuple[bytes, dict[str, str]]:
    """A request body and the headers that authenticate it for exactly this method and
    target; `None` signs an empty body."""
    payload = b"" if body is None else json.dumps(body).encode("utf-8")
    headers = {"X-Eulen-Admin-Signature": admin_signature(payload, method=method, target=target)}
    if body is not None:
        headers["Content-Type"] = "application/json"
    return payload, headers


async def _post(api: httpx2.AsyncClient, path: str, body: dict[str, Any]) -> httpx2.Response:
    payload, headers = _signed("POST", path, body)
    return await api.post(path, content=payload, headers=headers)


async def _put(api: httpx2.AsyncClient, path: str, body: dict[str, Any]) -> httpx2.Response:
    payload, headers = _signed("PUT", path, body)
    return await api.put(path, content=payload, headers=headers)


async def _read(api: httpx2.AsyncClient, institution_id: str) -> httpx2.Response:
    path = f"{PROVISION}/{institution_id}"
    _, headers = _signed("GET", path, None)
    return await api.get(path, headers=headers)


async def _provisioned(api: httpx2.AsyncClient, seats: int = 2) -> dict[str, Any]:
    response = await _post(
        api,
        PROVISION,
        signed_contract()
        | {"name": "University of Jordan", "tier": Tier.PLUS.value, "seats": seats},
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _later(days: float) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).isoformat()


def _operation(**overrides: Any) -> dict[str, Any]:
    return {"operator": OPERATOR, "evidence": EVIDENCE} | overrides


# ------------------------------------------------------------------ provisioning ---


@pytest.mark.parametrize("missing", ["paid_through", "operator", "evidence"])
async def test_provisioning_needs_the_term_the_operator_and_the_evidence(
    api: httpx2.AsyncClient, missing: str
) -> None:
    """§32.101: a seat stops at its own paid-through date, so the term is stated rather than
    assumed, and the institution's history has to say who opened it and on what."""
    body = signed_contract() | {"name": "X", "tier": Tier.PLUS.value, "seats": 2}
    del body[missing]

    response = await _post(api, PROVISION, body)

    assert response.status_code == 422


@pytest.mark.parametrize("blank", ["name", "operator", "evidence"])
async def test_a_blank_name_operator_or_evidence_is_refused(
    api: httpx2.AsyncClient, blank: str
) -> None:
    """Spaces name no institution, and tell an audit neither who acted nor on what."""
    body = signed_contract() | {"name": "X", "tier": Tier.PLUS.value, "seats": 2, blank: "  "}

    response = await _post(api, PROVISION, body)

    assert response.status_code == 422


async def test_a_term_without_an_offset_is_refused(api: httpx2.AsyncClient) -> None:
    """A naive instant names a different moment on every operator's machine; the term a
    seat stops at has to name one."""
    body = signed_contract() | {"name": "X", "tier": Tier.PLUS.value, "seats": 2}
    body["paid_through"] = datetime.now(UTC).replace(tzinfo=None).isoformat()

    response = await _post(api, PROVISION, body)

    assert response.status_code == 422


async def test_a_term_that_has_already_ended_is_refused(api: httpx2.AsyncClient) -> None:
    """A seat pool born expired could not be redeemed at all."""
    body = signed_contract() | {"name": "X", "tier": Tier.PLUS.value, "seats": 2}
    body["paid_through"] = _later(-1)

    response = await _post(api, PROVISION, body)

    assert response.status_code == 422


async def test_a_customer_id_must_be_shaped_like_one(api: httpx2.AsyncClient) -> None:
    """The webhook path matches an event to an institution by this id (§32.101); a value
    that is not one would match nothing while looking as though it did."""
    body = signed_contract() | {
        "name": "X",
        "tier": Tier.PLUS.value,
        "seats": 2,
        "stripe_customer_id": "acct_not_a_customer",
    }

    response = await _post(api, PROVISION, body)

    assert response.status_code == 422


# ---------------------------------------------------------------- authentication ---


@pytest.mark.parametrize("operation", ["lapse", "renew"])
async def test_an_unsigned_lifecycle_change_is_refused_before_its_body_is_read(
    api: httpx2.AsyncClient, operation: str
) -> None:
    """A body that would fail validation must come back `401`, not `422`: suspending an
    institution is as consequential as minting one, and an unsigned caller learns nothing."""
    response = await api.post(f"{PROVISION}/{uuid.uuid4()}/{operation}", json={"nonsense": 1})

    assert response.status_code == 401


async def test_an_unsigned_read_is_refused(api: httpx2.AsyncClient) -> None:
    """An institution's history names its operators and their evidence; it is not public."""
    response = await api.get(f"{PROVISION}/{uuid.uuid4()}")

    assert response.status_code == 401


async def test_a_signature_that_is_not_ascii_is_refused_rather_than_raised(
    api: httpx2.AsyncClient,
) -> None:
    """The header is whatever an unauthenticated caller wrote. A `v1=` that is not ASCII
    must be the same `401` as any wrong signature, never the `TypeError` that
    `compare_digest` raises on two strings that are not both ASCII — PR #42 found the same
    defect in the verifier this one replaced."""
    header = f"t={int(time.time())},v1=".encode() + "\u00e9".encode("latin-1") * 64

    response = await api.get(
        f"{PROVISION}/{uuid.uuid4()}", headers={OPERATOR_SIGNATURE_HEADER.encode(): header}
    )

    assert response.status_code == 401


async def test_an_unknown_institution_is_not_found(api: httpx2.AsyncClient) -> None:
    unknown = str(uuid.uuid4())

    assert (await _read(api, unknown)).status_code == 404
    assert (await _post(api, f"{PROVISION}/{unknown}/lapse", _operation())).status_code == 404
    renewal = _operation(paid_through=_later(400))
    assert (await _post(api, f"{PROVISION}/{unknown}/renew", renewal)).status_code == 404


# ------------------------------------------------------------------------ lapse ---


async def test_a_lapse_is_recorded_once_with_its_operator_and_evidence(
    api: httpx2.AsyncClient,
) -> None:
    """§32.100: lapsing stops new redemptions at once, and a repeated request — an
    operator's retry after a timeout — changes and records nothing."""
    institution_id = (await _provisioned(api))["institution_id"]
    path = f"{PROVISION}/{institution_id}/lapse"

    first = await _post(api, path, _operation(evidence="Invoice INV-7 unpaid at 60 days"))
    again = await _post(api, path, _operation(evidence="Retried"))

    assert first.status_code == 200
    assert first.json()["changed"] is True
    assert first.json()["institution"]["status"] == "lapsed"
    assert again.json()["changed"] is False

    events = again.json()["institution"]["events"]
    assert [event["kind"] for event in events] == ["provisioned", "lapsed"]
    lapsed = events[1]
    assert (lapsed["from_status"], lapsed["to_status"]) == ("active", "lapsed")
    assert lapsed["actor"] == OPERATOR
    assert lapsed["evidence"] == "Invoice INV-7 unpaid at 60 days"


# ---------------------------------------------------------------------- renewal ---


async def _paused_holder(database: Database, key: str) -> uuid.UUID:
    """A student who redeemed `key` and whose seat's end has paused them (§19.5)."""
    now = datetime.now(UTC)
    async with database.session() as session:
        user = User(email=f"holder-{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        seat = await redeem(session, key=key, user_id=user.id, now=now)
        assert seat is not None
        held = HeldSeat(seat=seat, institution=await institution_of(session, seat))
        await cover(session, user.id, held, reason=TransitionReason.SEAT_REDEEMED, at=now)
        await pause(session, user.id, reason=TransitionReason.SEAT_LAPSED, at=now)
        return user.id


async def test_a_renewal_reinstates_a_lapsed_institution_and_resumes_its_holders(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """§32.100: `lapsed` is reversible, and a returning customer is not re-provisioned —
    the holders its seats' end had paused pick up exactly where they were (§19.5)."""
    provisioned = await _provisioned(api)
    institution_id = provisioned["institution_id"]
    holder = await _paused_holder(database, provisioned["activation_keys"][0])
    await _post(api, f"{PROVISION}/{institution_id}/lapse", _operation())

    new_term = _later(730)
    response = await _post(
        api, f"{PROVISION}/{institution_id}/renew", _operation(paid_through=new_term)
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["changed"] is True
    assert body["holders_resumed"] == 1
    assert body["institution"]["status"] == "active"
    assert datetime.fromisoformat(body["institution"]["paid_through"]) == datetime.fromisoformat(
        new_term
    )
    renewed = body["institution"]["events"][-1]
    assert renewed["kind"] == "renewed"
    assert (renewed["from_status"], renewed["to_status"]) == ("lapsed", "active")

    async with database.session() as session:
        subscription = await resolve(session, holder)
        seats = (await session.execute(select(InstitutionSeat))).scalars().all()
    assert subscription.status is SubscriptionStatus.INSTITUTIONAL
    assert subscription.current_period_end == datetime.fromisoformat(new_term)
    # Every seat is extended, the unredeemed one as well — it stays claimable for the term.
    assert {seat.paid_through for seat in seats} == {datetime.fromisoformat(new_term)}


@pytest.mark.parametrize("days", [100, -1])
async def test_a_renewal_that_shortens_the_term_or_has_passed_is_refused(
    api: httpx2.AsyncClient, days: float
) -> None:
    """A renewal that ended a running seat early would cut its holder off on a typo."""
    institution_id = (await _provisioned(api))["institution_id"]

    response = await _post(
        api, f"{PROVISION}/{institution_id}/renew", _operation(paid_through=_later(days))
    )

    assert response.status_code == 422


# ------------------------------------------------------------------------- read ---


async def test_the_read_shows_the_seats_and_the_whole_history_in_order(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """What an operator reads before deciding: the standing, how many seats are held, the
    term a renewal has to extend, and every recorded event, oldest first."""
    provisioned = await _provisioned(api, seats=3)
    institution_id = provisioned["institution_id"]
    await _paused_holder(database, provisioned["activation_keys"][0])
    await _post(api, f"{PROVISION}/{institution_id}/lapse", _operation())
    await _post(api, f"{PROVISION}/{institution_id}/renew", _operation(paid_through=_later(800)))

    response = await _read(api, institution_id)

    assert response.status_code == 200
    body = response.json()
    assert body["seats"] == 3
    assert body["seats_redeemed"] == 1
    assert body["status"] == "active"
    assert [event["kind"] for event in body["events"]] == ["provisioned", "lapsed", "renewed"]
    instants = [datetime.fromisoformat(event["at"]) for event in body["events"]]
    assert instants == sorted(instants)
    assert all(event["actor"] == OPERATOR for event in body["events"])

    async with database.session() as session:
        redeemed = (
            (
                await session.execute(
                    select(InstitutionSeat).where(InstitutionSeat.status == SeatStatus.REDEEMED)
                )
            )
            .scalars()
            .all()
        )
    assert len(redeemed) == 1


# --------------------------------------------- a signature means one request (§32.101) ---


async def test_a_signature_for_one_institution_cannot_renew_another(
    api: httpx2.AsyncClient,
) -> None:
    """The signature covers the method and the path as well as the body (founder,
    2026-10-22). Over the body alone, a captured renewal of institution A was a valid
    renewal of B for the rest of its five minutes — the institution is in the path."""
    first = await _provisioned(api)
    second = await _provisioned(api)
    body = signed_contract(days=400)
    payload, headers = _signed("POST", f"{PROVISION}/{first['institution_id']}/renew", body)

    replayed = await api.post(
        f"{PROVISION}/{second['institution_id']}/renew", content=payload, headers=headers
    )

    assert replayed.status_code == 401


async def test_a_signed_read_of_one_institution_cannot_read_another(
    api: httpx2.AsyncClient,
) -> None:
    """A GET signs empty bytes, so before the target was signed one read of one
    institution's history was a read of every institution's, evidence included."""
    first = await _provisioned(api)
    second = await _provisioned(api)
    _, headers = _signed("GET", f"{PROVISION}/{first['institution_id']}", None)

    replayed = await api.get(f"{PROVISION}/{second['institution_id']}", headers=headers)

    assert replayed.status_code == 401


async def test_a_signed_read_cannot_be_replayed_as_a_lapse(api: httpx2.AsyncClient) -> None:
    """The method is signed too: the same path, body and timestamp under another verb is
    another request."""
    provisioned = await _provisioned(api)
    path = f"{PROVISION}/{provisioned['institution_id']}/lapse"
    body = {"operator": OPERATOR, "evidence": EVIDENCE}
    payload, headers = _signed("PUT", path, body)

    replayed = await api.post(path, content=payload, headers=headers)

    assert replayed.status_code == 401


# ------------------------------------------------------------ admin designation ---


async def _account(database: Database, email: str) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=email)
        session.add(user)
        await session.flush()
        return user.id


def _admin_path(institution_id: str) -> str:
    return f"{PROVISION}/{institution_id}/admin"


async def test_an_admin_is_designated_by_the_address_they_sign_in_with(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """An institution whose admin signed up after the deal reaches its page: the operator
    names the address, matched whatever its case, and the designation is on the record with
    who made it and on what evidence."""
    institution_id = (await _provisioned(api))["institution_id"]
    admin = await _account(database, "Registrar@JU.edu.jo")

    response = await _put(
        api,
        _admin_path(institution_id),
        _operation(email="registrar@ju.EDU.jo", evidence="Order form ORD-0001 names the registrar"),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["changed"] is True
    assert body["institution"]["admin_email"] == "Registrar@JU.edu.jo"
    designated = body["institution"]["events"][-1]
    assert designated["kind"] == "admin_designated"
    assert (designated["from_status"], designated["to_status"]) == ("active", "active")
    assert designated["actor"] == OPERATOR
    assert designated["evidence"] == "Order form ORD-0001 names the registrar"
    async with database.session() as session:
        stored = await session.get(Institution, uuid.UUID(institution_id))
    assert stored is not None
    assert stored.admin_user_id == admin
    assert (await _read(api, institution_id)).json()["admin_email"] == "Registrar@JU.edu.jo"


async def test_a_provisioning_that_names_the_admin_shows_it_in_the_history(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """Naming the admin at provisioning is the institution's first designation, so the operator
    reads who it was on the provisioning row itself — with no previous admin."""
    admin = await _account(database, "registrar@ju.edu.jo")
    response = await _post(
        api,
        PROVISION,
        signed_contract()
        | {
            "name": "University of Jordan",
            "tier": Tier.PLUS.value,
            "seats": 1,
            "admin_user_id": str(admin),
        },
    )
    assert response.status_code == 200, response.text

    (provisioned,) = (await _read(api, response.json()["institution_id"])).json()["events"]

    assert provisioned["kind"] == "provisioned"
    assert (provisioned["admin_user_id"], provisioned["admin_email"]) == (
        str(admin),
        "registrar@ju.edu.jo",
    )
    assert (provisioned["previous_admin_user_id"], provisioned["previous_admin_email"]) == (
        None,
        None,
    )


async def test_a_provisioning_cannot_name_an_admin_who_cannot_sign_in(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """An id no account has, and a deleted account's: either way nobody could ever open the
    institution's page, so nothing is provisioned and no key is minted."""
    departed = await _account(database, "former@ju.edu.jo")
    async with database.session() as session:
        user = await session.get(User, departed)
        assert user is not None
        user.deleted_at = datetime.now(UTC)

    for admin in (uuid.uuid4(), departed):
        response = await _post(
            api,
            PROVISION,
            signed_contract()
            | {
                "name": "University of Jordan",
                "tier": Tier.PLUS.value,
                "seats": 1,
                "admin_user_id": str(admin),
            },
        )
        assert response.status_code == 422

    async with database.session() as session:
        assert await session.scalar(select(func.count(Institution.id))) == 0


async def test_designating_the_current_admin_again_changes_and_records_nothing(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """An operator's retry after a timeout must not write a second designation."""
    institution_id = (await _provisioned(api))["institution_id"]
    await _account(database, "registrar@ju.edu.jo")
    path = _admin_path(institution_id)

    first = await _put(api, path, _operation(email="registrar@ju.edu.jo"))
    again = await _put(api, path, _operation(email="REGISTRAR@ju.edu.jo", evidence="Retried"))

    assert first.json()["changed"] is True
    assert again.status_code == 200
    assert again.json()["changed"] is False
    kinds = [event["kind"] for event in again.json()["institution"]["events"]]
    assert kinds == ["provisioned", "admin_designated"]


async def test_a_new_designation_replaces_the_admin(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """One admin account per institution (§19.6): designating another moves the role, and
    each move is its own recorded event."""
    institution_id = (await _provisioned(api))["institution_id"]
    registrar = await _account(database, "registrar@ju.edu.jo")
    successor = await _account(database, "dean@ju.edu.jo")
    path = _admin_path(institution_id)

    await _put(api, path, _operation(email="registrar@ju.edu.jo"))
    moved = await _put(api, path, _operation(email="dean@ju.edu.jo"))

    assert moved.json()["changed"] is True
    assert moved.json()["institution"]["admin_email"] == "dean@ju.edu.jo"
    events = moved.json()["institution"]["events"]
    assert [event["kind"] for event in events] == [
        "provisioned",
        "admin_designated",
        "admin_designated",
    ]
    # Each designation names the account it made the admin and the one it replaced (the
    # founders' decision of 2026-12-12); nothing else in the history names an account.
    named = [
        (
            event["admin_user_id"],
            event["admin_email"],
            event["previous_admin_user_id"],
            event["previous_admin_email"],
        )
        for event in events
    ]
    assert named == [
        (None, None, None, None),
        (str(registrar), "registrar@ju.edu.jo", None, None),
        (str(successor), "dean@ju.edu.jo", str(registrar), "registrar@ju.edu.jo"),
    ]
    assert all(event["unknown_kind"] is None for event in events)
    async with database.session() as session:
        stored = await session.get(Institution, uuid.UUID(institution_id))
    assert stored is not None
    assert stored.admin_user_id == successor


async def test_the_history_says_when_an_account_it_names_is_deleted(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """A deleted account keeps its address (§4.6's soft delete), so an address alone would read
    as a live admin. Each account the view names says whether it is deleted — the current admin
    and both accounts on every history row — and a row naming nobody says nothing."""
    institution_id = (await _provisioned(api))["institution_id"]
    await _account(database, "registrar@ju.edu.jo")
    await _account(database, "dean@ju.edu.jo")
    path = _admin_path(institution_id)
    await _put(api, path, _operation(email="registrar@ju.edu.jo"))
    await _put(api, path, _operation(email="dean@ju.edu.jo"))
    async with database.session() as session:
        for email in ("registrar@ju.edu.jo", "dean@ju.edu.jo"):
            user = (await session.execute(select(User).where(User.email == email))).scalar_one()
            user.deleted_at = datetime.now(UTC)

    body = (await _read(api, institution_id)).json()

    assert (body["admin_email"], body["admin_deleted"]) == ("dean@ju.edu.jo", True)
    assert [
        (event["admin_deleted"], event["previous_admin_deleted"]) for event in body["events"]
    ] == [
        (None, None),
        (True, None),
        (True, True),
    ]


async def test_a_live_admin_is_not_reported_deleted(
    api: httpx2.AsyncClient, database: Database
) -> None:
    institution_id = (await _provisioned(api))["institution_id"]
    await _account(database, "registrar@ju.edu.jo")
    await _put(api, _admin_path(institution_id), _operation(email="registrar@ju.edu.jo"))

    body = (await _read(api, institution_id)).json()

    assert body["admin_deleted"] is False
    assert body["events"][-1]["admin_deleted"] is False
    assert body["events"][-1]["previous_admin_deleted"] is None


async def test_an_institution_without_an_admin_reports_no_deletion(
    api: httpx2.AsyncClient,
) -> None:
    body = (await _read(api, (await _provisioned(api))["institution_id"])).json()

    assert (body["admin_email"], body["admin_deleted"]) == (None, None)


async def test_an_address_no_account_uses_is_not_found(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """A person who has not signed up yet cannot be designated, and nothing is recorded —
    the operator retries once they have. A deleted account is not a candidate either: it
    cannot sign in to reach the page."""
    institution_id = (await _provisioned(api))["institution_id"]
    departed = await _account(database, "former@ju.edu.jo")
    async with database.session() as session:
        user = await session.get(User, departed)
        assert user is not None
        user.deleted_at = datetime.now(UTC)

    unknown = await _put(api, _admin_path(institution_id), _operation(email="nobody@ju.edu.jo"))
    deleted = await _put(api, _admin_path(institution_id), _operation(email="former@ju.edu.jo"))

    assert unknown.status_code == 404
    assert deleted.status_code == 404
    events = (await _read(api, institution_id)).json()["events"]
    assert [event["kind"] for event in events] == ["provisioned"]


async def test_an_address_two_accounts_share_is_refused(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """`users.email` is not unique, and picking one of two accounts would hand the seat
    list to whichever the database returned first."""
    institution_id = (await _provisioned(api))["institution_id"]
    await _account(database, "shared@ju.edu.jo")
    await _account(database, "Shared@ju.edu.jo")

    response = await _put(api, _admin_path(institution_id), _operation(email="shared@ju.edu.jo"))

    assert response.status_code == 409
    assert "More than one account" in response.json()["detail"]


async def test_an_account_administering_another_institution_is_refused(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """One account administers at most one institution: the dashboard resolves the
    caller's institution from the account alone, so a second would be unreachable."""
    first = (await _provisioned(api))["institution_id"]
    second = (await _provisioned(api))["institution_id"]
    await _account(database, "registrar@ju.edu.jo")
    await _put(api, _admin_path(first), _operation(email="registrar@ju.edu.jo"))

    response = await _put(api, _admin_path(second), _operation(email="registrar@ju.edu.jo"))

    assert response.status_code == 409
    assert "already administers another institution" in response.json()["detail"]
    assert (await _read(api, second)).json()["admin_email"] is None


async def test_designating_an_unknown_institution_is_not_found(
    api: httpx2.AsyncClient, database: Database
) -> None:
    await _account(database, "registrar@ju.edu.jo")

    response = await _put(
        api, _admin_path(str(uuid.uuid4())), _operation(email="registrar@ju.edu.jo")
    )

    assert response.status_code == 404


@pytest.mark.parametrize("missing", ["email", "operator", "evidence"])
async def test_a_designation_needs_the_address_the_operator_and_the_evidence(
    api: httpx2.AsyncClient, missing: str
) -> None:
    institution_id = (await _provisioned(api))["institution_id"]
    body = _operation(email="registrar@ju.edu.jo")
    del body[missing]

    response = await _put(api, _admin_path(institution_id), body)

    assert response.status_code == 422


@pytest.mark.parametrize("email", ["not-an-address", " registrar@ju.edu.jo", "a@b@c"])
async def test_a_value_that_cannot_be_an_address_is_refused(
    api: httpx2.AsyncClient, email: str
) -> None:
    institution_id = (await _provisioned(api))["institution_id"]

    response = await _put(api, _admin_path(institution_id), _operation(email=email))

    assert response.status_code == 422


async def test_an_unsigned_designation_is_refused_before_its_body_is_read(
    api: httpx2.AsyncClient,
) -> None:
    """Granting an account sight of every seat holder is as consequential as minting the
    seats: an unsigned caller is refused `401`, never told whether the body was valid."""
    response = await api.put(_admin_path(str(uuid.uuid4())), json={"nonsense": 1})

    assert response.status_code == 401


async def test_a_signed_designation_cannot_be_replayed_against_another_institution(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """The institution is in the path, and the path is signed (§32.101)."""
    first = (await _provisioned(api))["institution_id"]
    second = (await _provisioned(api))["institution_id"]
    await _account(database, "registrar@ju.edu.jo")
    payload, headers = _signed("PUT", _admin_path(first), _operation(email="registrar@ju.edu.jo"))

    replayed = await api.put(_admin_path(second), content=payload, headers=headers)

    assert replayed.status_code == 401
