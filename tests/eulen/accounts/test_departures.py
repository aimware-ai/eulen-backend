"""`compose_departures`: several packages' account-deletion work as one hook (§4.6, §21.6).

The contract that matters is ordering — every package's in-transaction half runs before any
package's aftermath — because an aftermath is documented as running *after* the deletion has
committed, and one that ran early would act on a transaction that could still roll back.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from eulen.accounts.service import compose_departures


async def test_every_departure_runs_its_transactional_half_then_its_aftermath() -> None:
    order: list[str] = []
    session = object()
    user_id, now = uuid.uuid4(), datetime.now(UTC)

    def departure(name: str, *, fails: bool = False) -> object:
        async def run(_session: object, _user: uuid.UUID, _now: datetime) -> object:
            order.append(f"{name}:transaction")
            if fails:
                raise RuntimeError(name)

            async def after() -> None:
                order.append(f"{name}:aftermath")

            return after

        return run

    composed = compose_departures(departure("a"), departure("b"))  # type: ignore[arg-type]
    after = await composed(session, user_id, now)  # type: ignore[arg-type]
    assert order == ["a:transaction", "b:transaction"]

    await after()

    assert order == ["a:transaction", "b:transaction", "a:aftermath", "b:aftermath"]


async def test_a_failing_transactional_half_stops_the_others_and_returns_none() -> None:
    """A departure that raises must abort the deletion's transaction, so the composed hook
    must not swallow it and must not have run a later package's work."""
    order: list[str] = []
    session = object()

    async def first(_s: object, _u: uuid.UUID, _n: datetime) -> object:
        order.append("first")
        raise RuntimeError("first")

    async def second(_s: object, _u: uuid.UUID, _n: datetime) -> object:
        order.append("second")

        async def after() -> None:  # pragma: no cover — never reached
            order.append("second:aftermath")

        return after

    composed = compose_departures(first, second)  # type: ignore[arg-type, list-item]

    try:
        await composed(session, uuid.uuid4(), datetime.now(UTC))  # type: ignore[arg-type]
    except RuntimeError:
        pass
    else:  # pragma: no cover — the assertion below is the contract
        raise AssertionError("a failing departure must propagate")

    assert order == ["first"]
