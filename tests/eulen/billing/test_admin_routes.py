"""The machine-only administrative surface: signed requests and seat provisioning
(§19.6, §23.2, §25.4).

This is the one surface in the backend that mints paid subscriptions without a payment,
so the assertions divide in two and the first half matters more:

- **Nothing unsigned gets through, and nothing unsigned is even parsed.** The signature
  is a dependency rather than the first line of each handler, so an unsigned caller
  cannot learn the schema from a `422`. That property is asserted directly, by sending a
  body that would fail validation and requiring a `401` instead.
- **Provisioning does what §19.6 says**: N single-use keys, returned exactly once, stored
  hashed, with the volume schedule applied and a negotiated rate refused when it is worse
  than the band the seat count already qualifies for.

The scheme is the published one (§23.2) — HMAC-SHA256 over `f"{t}." + raw body bytes` —
and the suite signs with the same helper the Stripe tests use for Stripe's, so a change
to either verification path fails loudly rather than silently accepting everything.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select

from eulen.accounts.dependencies import STATE_ATTRIBUTE, AccountsRuntime
from eulen.accounts.institutions import (
    VOLUME_SCHEDULE,
    Institution,
    InstitutionSeat,
    SeatStatus,
    hash_key,
)
from eulen.accounts.subscriptions import BillingInterval, Tier
from eulen.billing.admin import UNPRICED_DETAIL
from eulen.data.engine import Database
from eulen.security import signed_requests
from tests.conftest import ADMIN_API_SECRET, admin_signature
from tests.eulen.accounts.institution_terms import signed_contract

PROVISION = "/internal/v1/admin/institutions"
QUOTE = "/internal/v1/admin/institutions/quote"


def _signed(body: dict[str, Any], *, timestamp: int | None = None) -> tuple[bytes, dict[str, str]]:
    """A provisioning request's body and the headers that authenticate it."""
    payload = json.dumps(body).encode("utf-8")
    return payload, {
        "X-Eulen-Admin-Signature": admin_signature(
            payload, method="POST", target=PROVISION, timestamp=timestamp
        ),
        "Content-Type": "application/json",
    }


async def _provision(api: httpx2.AsyncClient, body: dict[str, Any]) -> httpx2.Response:
    """Provision with the suite's contract terms, under whatever the test itself states."""
    payload, headers = _signed(signed_contract() | body)
    return await api.post(PROVISION, content=payload, headers=headers)


async def _quote(api: httpx2.AsyncClient, seats: int) -> httpx2.Response:
    # A GET carries no body, so the signature is over the method, the path and the query
    # it sends, and empty bytes.
    return await api.get(
        QUOTE,
        params={"seats": seats, "tier": "plus"},
        headers={
            "X-Eulen-Admin-Signature": admin_signature(
                b"", method="GET", target=f"{QUOTE}?seats={seats}&tier=plus"
            )
        },
    )


# --------------------------------------------------------------- authentication ---


async def test_an_unsigned_request_is_refused(api: httpx2.AsyncClient) -> None:
    """A route that mints paid subscriptions admits nothing without a signature, and the
    refusal is a bare status: the caller is an operator's tooling, not a student, so
    §26.3's bilingual error envelope does not apply here."""
    response = await api.post(PROVISION, json={"name": "X", "tier": "plus", "seats": 10})

    assert response.status_code == 401


async def test_an_unsigned_request_is_refused_before_its_body_is_read(
    api: httpx2.AsyncClient,
) -> None:
    """The reason the check is a dependency rather than the handler's first line.

    FastAPI resolves dependencies before it validates a body, so this payload — which
    would certainly fail validation — must come back `401` and not `422`. A `422` here
    would be an unsigned caller learning the schema of the surface that mints seats.
    """
    response = await api.post(PROVISION, json={"nonsense": True})

    assert response.status_code == 401


async def test_a_forged_signature_is_refused(api: httpx2.AsyncClient) -> None:
    payload = json.dumps({"name": "X", "tier": "plus", "seats": 10}).encode("utf-8")
    forged = admin_signature(payload, method="POST", target=PROVISION, secret="not-the-secret")

    response = await api.post(
        PROVISION,
        content=payload,
        headers={"X-Eulen-Admin-Signature": forged, "Content-Type": "application/json"},
    )

    assert response.status_code == 401


async def test_a_body_altered_after_signing_is_refused(api: httpx2.AsyncClient) -> None:
    """The signature covers the body, so raising a ten-seat order to a thousand invalidates
    it. Signing only the timestamp would make the credential a bearer token with a clock."""
    payload, headers = _signed({"name": "X", "tier": "plus", "seats": 10})
    tampered = payload.replace(b'"seats": 10', b'"seats": 1000')

    response = await api.post(PROVISION, content=tampered, headers=headers)

    assert response.status_code == 401


async def test_a_stale_request_is_refused(api: httpx2.AsyncClient) -> None:
    """§23.2's tolerance: beyond five minutes a captured request stops being replayable,
    which is the whole reason the timestamp is inside the signed material."""
    payload, headers = _signed(
        {"name": "X", "tier": "plus", "seats": 10}, timestamp=int(time.time()) - 3600
    )

    response = await api.post(PROVISION, content=payload, headers=headers)

    assert response.status_code == 401


async def test_a_malformed_signature_header_is_refused(api: httpx2.AsyncClient) -> None:
    """One outcome for every failure. The differences between them are useful only to
    someone attacking the surface."""
    payload = json.dumps({"name": "X", "tier": "plus", "seats": 10}).encode("utf-8")

    response = await api.post(
        PROVISION,
        content=payload,
        headers={"X-Eulen-Admin-Signature": "garbage", "Content-Type": "application/json"},
    )

    assert response.status_code == 401


def test_a_non_ascii_signature_is_refused_rather_than_raising() -> None:
    """The scheme's own failure rule, at the input that used to break it (§23.2).

    `hmac.compare_digest` raises `TypeError` on two non-ASCII `str`s, and the `v1=` value is
    whatever an unauthenticated caller wrote in the header — a byte string HTTP happily
    carries. An exception is a 500 out of a verification routine that promises one outcome
    for every failure, on the one surface that mints paid subscriptions without a payment.
    Operator verification lives in `signed_requests.verify_operator` since #31, which signs
    the method and path as well as the body.
    """
    now = int(time.time())

    assert (
        signed_requests.verify_operator(
            ADMIN_API_SECRET,
            f"t={now},v1=héllo",
            method="POST",
            target=PROVISION,
            body=b"{}",
        )
        is False
    )


async def test_the_quote_is_signed_too(api: httpx2.AsyncClient) -> None:
    """Every route on the surface declares the dependency — a read that discloses the
    commercial schedule is still not public."""
    response = await api.get(QUOTE, params={"seats": 100})

    assert response.status_code == 401


# ------------------------------------------------------------------ provisioning ---


async def test_provisioning_creates_an_institution_and_returns_its_keys(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """§19.6: a deal closes, and someone has to produce N activation keys."""
    response = await _provision(
        api, {"name": "University of Jordan", "tier": Tier.PLUS.value, "seats": 12}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["seats"] == 12
    assert len(set(body["activation_keys"])) == 12

    async with database.session() as session:
        institution = await session.get(Institution, uuid.UUID(body["institution_id"]))
        assert institution is not None
        assert institution.name == "University of Jordan"
        assert institution.tier is Tier.PLUS
        # §19.6: a seat is a full **annual** subscription. There is no monthly seat.
        assert institution.billing_interval is BillingInterval.YEAR
        seats = await session.scalar(
            select(func.count(InstitutionSeat.id)).where(
                InstitutionSeat.institution_id == institution.id
            )
        )
    assert seats == 12


async def test_an_operator_whose_answer_was_lost_asks_again_and_sells_nothing_twice(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """The keys are shown once, in an answer that can be lost on the way. Under an id the
    operator chose, asking again is refused rather than sold as a second pool."""
    chosen = str(uuid.uuid4())
    sale = {"institution_id": chosen, "name": "X", "tier": Tier.PLUS.value, "seats": 2}

    sold = await _provision(api, sale)
    again = await _provision(api, sale)

    assert (sold.status_code, sold.json()["institution_id"]) == (200, chosen)
    assert again.status_code == 422
    assert "already provisioned" in again.json()["detail"]
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(InstitutionSeat)) == 2


async def test_a_stripe_customer_id_beyond_its_ceiling_is_refused(
    api: httpx2.AsyncClient,
) -> None:
    """The id the seat-pool invoice is raised against is an identifier, not free text: 255
    characters, the ceiling this codebase puts on third-party identifiers. Even a signed
    operator does not get to write arbitrary text into an id column."""
    response = await _provision(
        api,
        {
            "name": "University of Jordan",
            "tier": Tier.PLUS.value,
            "seats": 12,
            "stripe_customer_id": "x" * 256,
        },
    )

    assert response.status_code == 422


async def test_only_the_hash_of_a_key_is_stored(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """§19.6: keys are stored hashed, and the plaintext exists exactly once — in this
    response, in an operator's hands. A database read must not be a key read."""
    response = await _provision(api, {"name": "X", "tier": Tier.MAX.value, "seats": 3})
    keys = response.json()["activation_keys"]

    async with database.session() as session:
        stored = (await session.execute(select(InstitutionSeat))).scalars().all()

    hashes = {seat.activation_key_hash for seat in stored}
    assert hashes == {hash_key(key) for key in keys}
    assert hashes.isdisjoint(set(keys))


async def test_a_provisioned_seat_starts_available(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """Minted, not assigned. Who holds a seat is decided by whoever redeems its key."""
    await _provision(api, {"name": "X", "tier": Tier.PLUS.value, "seats": 2})

    async with database.session() as session:
        seats = (await session.execute(select(InstitutionSeat))).scalars().all()

    assert {seat.status for seat in seats} == {SeatStatus.AVAILABLE}
    assert all(seat.redeemed_by_user_id is None for seat in seats)


async def test_the_schedules_discount_is_applied_by_default(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """Sales tooling and provisioning read one schedule (§19.6), so a quote and the deal
    that follows it cannot drift apart."""
    response = await _provision(api, {"name": "X", "tier": Tier.PLUS.value, "seats": 60})

    assert response.status_code == 200
    # The schedule's 20%, held to what Plus's 62% ceiling allows (§32.107).
    assert 0.11 < response.json()["discount"] < 0.12


async def test_a_negotiated_rate_better_than_the_band_is_recorded(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """A closed deal can be better than the schedule, inside what the ceiling allows."""
    response = await _provision(
        api, {"name": "X", "tier": Tier.MAX.value, "seats": 5, "discount": 0.05}
    )

    assert response.status_code == 200
    assert response.json()["discount"] == pytest.approx(0.05)


async def test_a_discount_past_the_cost_ceiling_is_refused(api: httpx2.AsyncClient) -> None:
    """A seat keeps its plan's windows whatever it sold for (§32.107)."""
    response = await _provision(
        api, {"name": "X", "tier": Tier.MAX.value, "seats": 600, "discount": 0.40}
    )

    assert response.status_code == 422


async def test_a_rate_worse_than_the_band_is_refused(api: httpx2.AsyncClient) -> None:
    """Recording a discount the schedule would not have offered is almost always a typo
    rather than a negotiation, and it is the sort of typo that survives into an invoice."""
    response = await _provision(
        api, {"name": "X", "tier": Tier.PLUS.value, "seats": 600, "discount": 0.05}
    )

    assert response.status_code == 422


async def test_an_idle_institution_is_refused(api: httpx2.AsyncClient) -> None:
    """§19.6: an institutional seat is a Plus, Pro or Max subscription. There is no free
    seat pool to provision, and a licence for Idle would be a contract for nothing."""
    response = await _provision(api, {"name": "X", "tier": Tier.IDLE.value, "seats": 10})

    assert response.status_code == 422


async def test_a_seatless_order_is_refused(api: httpx2.AsyncClient) -> None:
    """Refused by the request model before the service is reached — an institution with
    no seats is not a deal that closed."""
    response = await _provision(api, {"name": "X", "tier": Tier.PLUS.value, "seats": 0})

    assert response.status_code == 422


async def test_a_refused_provisioning_leaves_nothing_behind(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """The institution row is written before the seats are minted, so a validation that
    fails late must still leave no half-provisioned institution."""
    await _provision(api, {"name": "X", "tier": Tier.PLUS.value, "seats": 600, "discount": 0.05})

    async with database.session() as session:
        institutions = (await session.execute(select(Institution))).scalars().all()

    assert institutions == []


@pytest.fixture
def unpriced(api_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment serving no chat model, so nothing to size a seat's ceiling from."""
    accounts = getattr(api_app.state, STATE_ATTRIBUTE)
    assert isinstance(accounts, AccountsRuntime)
    metering = accounts.credits
    monkeypatch.setattr(
        metering, "_settings", metering.settings.model_copy(update={"inference_model": None})
    )


async def test_provisioning_with_no_priced_model_is_unavailable_and_mints_nothing(
    api: httpx2.AsyncClient, database: Database, unpriced: None
) -> None:
    """The discount limit is computed from the served model's price (§32.107), so with none
    there is no limit to apply. Refused as unavailable rather than failing as an error or
    provisioning a seat past the ceiling — and nothing is written."""
    response = await _provision(api, {"name": "X", "tier": Tier.PLUS.value, "seats": 10})

    assert response.status_code == 503
    assert response.json()["detail"] == UNPRICED_DETAIL
    async with database.session() as session:
        assert (await session.execute(select(Institution))).scalars().all() == []


async def test_an_idle_order_is_refused_as_idle_even_with_no_priced_model(
    api: httpx2.AsyncClient, unpriced: None
) -> None:
    """Idle needs no price to be refused, so the answer stays the one about Idle."""
    response = await _provision(api, {"name": "X", "tier": Tier.IDLE.value, "seats": 10})

    assert response.status_code == 422


# ------------------------------------------------------------------------ quoting ---


@pytest.mark.parametrize(
    ("seats", "discount"),
    [(0, 0.0), (9, 0.0), (10, 0.10), (49, 0.10), (50, 0.20), (199, 0.20), (200, 0.30), (500, 0.35)],
)
async def test_the_quote_follows_the_published_schedule(
    api: httpx2.AsyncClient, seats: int, discount: float
) -> None:
    """The band boundaries as §19.6 states them: 10% at 10–49, 20% at 50–199, 30% at
    200–499, and the negotiable floor at 500+."""
    response = await _quote(api, seats)

    assert response.status_code == 200
    assert response.json()["seats"] == seats
    # The schedule, held to what Plus's 62% ceiling allows (§32.107).
    assert response.json()["discount"] <= discount
    assert response.json()["discount"] == pytest.approx(min(discount, 0.1169), abs=0.0002)
    assert response.json()["limited_by_cost_ceiling"] is (discount > 0.1169)


async def test_only_the_flagship_band_is_negotiable(api: httpx2.AsyncClient) -> None:
    """Every other band is the rate; the top one is a floor, and the figure is settled in
    a negotiation rather than by this endpoint."""
    top = await _quote(api, 500)
    below = await _quote(api, 499)

    assert top.json()["negotiable"] is True
    assert below.json()["negotiable"] is False
    assert [band.negotiable for band in VOLUME_SCHEDULE].count(True) == 1


async def test_a_quote_with_no_priced_model_is_unavailable(
    api: httpx2.AsyncClient, unpriced: None
) -> None:
    """Sales tooling is told why it cannot have the figure, rather than given a band the
    ceiling has not been checked against."""
    response = await _quote(api, 50)

    assert response.status_code == 503
    assert response.json()["detail"] == UNPRICED_DETAIL


async def test_a_negative_seat_count_is_refused(api: httpx2.AsyncClient) -> None:
    """There is no such order, and a schedule lookup that answered one would be a
    schedule lookup with an off-by-one hiding in it."""
    response = await _quote(api, -1)

    assert response.status_code == 422
