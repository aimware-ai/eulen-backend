"""An operator adds seats to an institution and replaces keys it lost (§19.6; the founders'
answers of 2026-12-21).

These two routes hand out paid plans, so most of what is asserted is what must *not* happen:

- **A repeated addition mints nothing.** The request states the pool's new total, so a retry after
  a timeout, a replay, or two operators at once cannot sell the same seats twice.
- **An added seat ends with the rest.** One term per institution is what the sweep, the renewal
  and the usage view rest on.
- **A replaced key is dead the moment its successor exists**, and a student already on a seat is
  not touched by either route.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from sqlalchemy import select, update

from eulen.accounts.institutions import (
    Institution,
    InstitutionSeat,
    SeatStatus,
    hash_key,
    redeem,
)
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Tier
from eulen.data.engine import Database
from tests.conftest import admin_signature
from tests.eulen.accounts.institution_terms import EVIDENCE, OPERATOR, signed_contract

INSTITUTIONS = "/internal/v1/admin/institutions"


async def _send(
    api: httpx2.AsyncClient, method: str, path: str, body: dict[str, Any] | None = None
) -> httpx2.Response:
    payload = b"" if body is None else json.dumps(body).encode("utf-8")
    headers = {
        "X-Eulen-Admin-Signature": admin_signature(payload, method=method, target=path),
        "Content-Type": "application/json",
    }
    return await api.request(method, path, content=payload, headers=headers)


def _act(**fields: Any) -> dict[str, Any]:
    return {"operator": OPERATOR, "evidence": EVIDENCE} | fields


async def _provision(api: httpx2.AsyncClient, seats: int = 2) -> tuple[str, list[str]]:
    response = await _send(
        api,
        "POST",
        INSTITUTIONS,
        signed_contract() | {"name": "University of Jordan", "tier": "plus", "seats": seats},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    return body["institution_id"], body["activation_keys"]


async def _add(
    api: httpx2.AsyncClient, institution_id: str, seats: int, **fields: Any
) -> httpx2.Response:
    return await _send(
        api, "PUT", f"{INSTITUTIONS}/{institution_id}/seats", _act(seats=seats, **fields)
    )


async def _replace(api: httpx2.AsyncClient, institution_id: str, **fields: Any) -> httpx2.Response:
    return await _send(api, "POST", f"{INSTITUTIONS}/{institution_id}/keys", _act(**fields))


async def _history(api: httpx2.AsyncClient, institution_id: str) -> list[dict[str, Any]]:
    response = await _send(api, "GET", f"{INSTITUTIONS}/{institution_id}")
    events: list[dict[str, Any]] = response.json()["events"]
    return events


async def _seats(database: Database, institution_id: str) -> dict[str, InstitutionSeat]:
    """The institution's seats, by the hash of their key."""
    async with database.session() as session:
        rows = await session.scalars(
            select(InstitutionSeat).where(
                InstitutionSeat.institution_id == uuid.UUID(institution_id)
            )
        )
        found = {seat.activation_key_hash: seat for seat in rows}
        session.expunge_all()
        return found


async def _account(database: Database) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


async def _claims(database: Database, key: str) -> bool:
    """Whether a new student can claim a seat with `key`."""
    user_id = await _account(database)
    async with database.session() as session:
        return await redeem(session, key=key, user_id=user_id, now=datetime.now(UTC)) is not None


# ------------------------------------------------------------------- adding seats ---


async def test_added_seats_come_with_new_keys_and_end_with_the_rest(
    api: httpx2.AsyncClient, database: Database
) -> None:
    institution_id, first = await _provision(api, seats=2)

    response = await _add(api, institution_id, 5, evidence="Order form ORD-0002")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["changed"] is True
    added = body["activation_keys"]
    assert len(set(added)) == 3
    assert not set(added) & set(first)
    assert body["institution"]["seats"] == 5

    seats = await _seats(database, institution_id)
    assert set(seats) == {hash_key(key) for key in [*first, *added]}
    assert len({seat.paid_through for seat in seats.values()}) == 1

    provisioned, addition = body["institution"]["events"]
    assert (provisioned["kind"], provisioned["seats"]) == ("provisioned", 2)
    assert (addition["kind"], addition["seats"]) == ("seats_added", 3)
    assert (addition["actor"], addition["evidence"]) == (OPERATOR, "Order form ORD-0002")
    assert await _claims(database, added[0])
    assert await _claims(database, first[0])


async def test_repeating_an_addition_mints_and_records_nothing(
    api: httpx2.AsyncClient, database: Database
) -> None:
    institution_id, _ = await _provision(api)
    await _add(api, institution_id, 4)

    again = await _add(api, institution_id, 4)

    assert again.status_code == 200
    assert (again.json()["changed"], again.json()["activation_keys"]) == (False, [])
    assert len(await _seats(database, institution_id)) == 4
    assert [event["kind"] for event in await _history(api, institution_id)] == [
        "provisioned",
        "seats_added",
    ]


async def test_one_addition_sent_several_times_at_once_is_one_addition(
    api: httpx2.AsyncClient, database: Database
) -> None:
    institution_id, _ = await _provision(api)

    answers = await asyncio.gather(*(_add(api, institution_id, 5) for _ in range(4)))

    assert sorted(len(answer.json()["activation_keys"]) for answer in answers) == [0, 0, 0, 3]
    assert len(await _seats(database, institution_id)) == 5


async def test_a_pool_never_shrinks(api: httpx2.AsyncClient, database: Database) -> None:
    """Also what an operator who typed the number to add, rather than the total, is told."""
    institution_id, _ = await _provision(api, seats=5)

    response = await _add(api, institution_id, 3)

    assert response.status_code == 422
    assert "new total" in response.json()["detail"]
    assert len(await _seats(database, institution_id)) == 5


async def test_seats_are_added_only_to_a_term_in_force(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """A key minted for a lapsed institution, or past its term, could not be redeemed."""
    institution_id, _ = await _provision(api)
    await _send(api, "POST", f"{INSTITUTIONS}/{institution_id}/lapse", _act())
    lapsed = await _add(api, institution_id, 4)

    renewed_to = (datetime.now(UTC) + timedelta(days=500)).isoformat()
    await _send(
        api, "POST", f"{INSTITUTIONS}/{institution_id}/renew", _act(paid_through=renewed_to)
    )
    renewed = await _add(api, institution_id, 4)
    async with database.session() as session:
        await session.execute(
            update(InstitutionSeat).values(paid_through=datetime.now(UTC) - timedelta(days=1))
        )
    ended = await _add(api, institution_id, 6)

    assert (lapsed.status_code, renewed.status_code, ended.status_code) == (422, 200, 422)
    assert len(await _seats(database, institution_id)) == 4


async def test_added_seats_are_priced_for_the_pool_they_make(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """Two seats earn no discount and twelve earn the first band. The addition records its own
    rate, and the seats already sold keep theirs, so each reconciles with its own invoice."""
    institution_id, _ = await _provision(api, seats=2)

    too_deep = await _add(api, institution_id, 12, discount=0.5)
    too_little = await _add(api, institution_id, 12, discount=0.01)
    agreed = await _add(api, institution_id, 12)

    assert (too_deep.status_code, too_little.status_code) == (422, 422)
    assert [event["discount"] for event in agreed.json()["institution"]["events"]] == [0.0, 0.1]
    async with database.session() as session:
        institution = await session.get(Institution, uuid.UUID(institution_id))
        assert institution is not None
        assert (institution.seat_count, float(institution.discount)) == (12, 0.0)


# ----------------------------------------------------------------- replacing keys ---


async def test_replacing_a_lost_list_kills_its_keys_and_leaves_students_alone(
    api: httpx2.AsyncClient, database: Database
) -> None:
    institution_id, old = await _provision(api, seats=3)
    assert await _claims(database, old[0])
    held = (await _seats(database, institution_id))[hash_key(old[0])]

    response = await _replace(api, institution_id, evidence="Registrar wrote: list lost")

    assert response.status_code == 200, response.text
    body = response.json()
    new = body["activation_keys"]
    assert len(new) == 2
    assert body["institution"]["seats"] == 3
    event = body["institution"]["events"][-1]
    assert (event["kind"], event["seats"], event["discount"]) == ("keys_replaced", 2, None)

    seats = await _seats(database, institution_id)
    assert set(seats) == {hash_key(key) for key in [old[0], *new]}
    still = seats[hash_key(old[0])]
    assert (still.id, still.status, still.redeemed_by_user_id) == (
        held.id,
        SeatStatus.REDEEMED,
        held.redeemed_by_user_id,
    )
    assert not await _claims(database, old[1])
    assert await _claims(database, new[0])


async def test_a_list_that_never_arrived_is_replaced_without_touching_the_others(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """The first list's keys are already with students who have not used them yet."""
    institution_id, first = await _provision(api, seats=2)
    lost = (await _add(api, institution_id, 4)).json()
    addition = lost["institution"]["events"][-1]["event_id"]

    response = await _replace(api, institution_id, event_id=addition)

    new = response.json()["activation_keys"]
    assert len(new) == 2
    assert set(await _seats(database, institution_id)) == {hash_key(key) for key in [*first, *new]}


async def test_an_event_that_added_no_seats_here_is_refused(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """Another institution's event, one that minted nothing, and one that does not exist."""
    institution_id, keys = await _provision(api)
    other_id, _ = await _provision(api)
    await _send(api, "POST", f"{INSTITUTIONS}/{institution_id}/lapse", _act())
    lapse = (await _history(api, institution_id))[-1]["event_id"]
    elsewhere = (await _history(api, other_id))[0]["event_id"]

    for event_id in (lapse, elsewhere, str(uuid.uuid4())):
        response = await _replace(api, institution_id, event_id=event_id)
        assert response.status_code == 422, event_id

    assert set(await _seats(database, institution_id)) == {hash_key(key) for key in keys}


async def test_a_pool_with_nothing_unredeemed_has_no_keys_to_replace(
    api: httpx2.AsyncClient, database: Database
) -> None:
    institution_id, keys = await _provision(api, seats=1)
    assert await _claims(database, keys[0])

    response = await _replace(api, institution_id)

    assert (response.json()["changed"], response.json()["activation_keys"]) == (False, [])
    assert [event["kind"] for event in await _history(api, institution_id)] == ["provisioned"]


async def test_a_key_redeemed_as_it_is_replaced_does_one_or_the_other(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """Whichever takes the seat's row first wins: the student is on it and it has no new key, or
    the key is refused and its successor works. Never both, which would be two plans for one."""
    institution_id, keys = await _provision(api, seats=6)

    *claimed, replaced = await asyncio.gather(
        *(_claims(database, key) for key in keys), _replace(api, institution_id)
    )

    assert isinstance(replaced, httpx2.Response)
    new = replaced.json()["activation_keys"]
    assert sum(1 for claim in claimed if claim is True) + len(new) == 6
    assert all([await _claims(database, key) for key in new])


# --------------------------------------------------------------------- the surface ---


@pytest.mark.parametrize(("method", "path"), [("PUT", "seats"), ("POST", "keys")])
async def test_an_unsigned_or_misdirected_request_does_nothing(
    api: httpx2.AsyncClient, database: Database, method: str, path: str
) -> None:
    institution_id, keys = await _provision(api)
    body = _act(seats=50) if path == "seats" else _act()

    unsigned = await api.request(
        method, f"{INSTITUTIONS}/{institution_id}/{path}", json={"nonsense": True}
    )
    unknown = await _send(api, method, f"{INSTITUTIONS}/{uuid.uuid4()}/{path}", body)

    assert (unsigned.status_code, unknown.status_code) == (401, 404)
    assert set(await _seats(database, institution_id)) == {hash_key(key) for key in keys}


async def test_the_tier_is_the_institutions_and_cannot_be_sent(api: httpx2.AsyncClient) -> None:
    """§19.6: one tier per institution, not a mix."""
    institution_id, _ = await _provision(api)

    response = await _add(api, institution_id, 4, tier=Tier.MAX.value)

    assert response.status_code == 422
