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
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from sqlalchemy import select

from eulen.accounts.institutions import (
    HeldSeat,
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
