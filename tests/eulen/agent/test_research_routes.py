"""Deep Research and Council over the wire: reserve in the request, run on a worker (§12, §13).

**Both routes reserve synchronously and dispatch the work** (§18.5, §24.1), so what these
tests pin is the part the request owns: who may start one, what is reserved, what is
dispatched and onto which queue — and **what happens to the reservation when the work never
reaches a worker**. §29.2 makes "a failed or cancelled operation never leaves a student
charged" a test that is not optional, and a queued run is exactly where it could: nothing
sweeps a queued row back into the queue, so a run no worker receives holds its credits
until somebody releases them.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from decimal import Decimal

import httpx2
from fastapi import FastAPI, status
from sqlalchemy import select

from eulen.accounts.metering import Action, CreditLedgerEntry, LedgerStatus
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.agent.jobs import RUN_COUNCIL, RUN_DEEP_RESEARCH
from eulen.agent.models import (
    CouncilSession,
    CouncilStatus,
    DeepResearchRun,
    DeepResearchStatus,
    DeepResearchStopReason,
)
from eulen.agent.runtime import AgentRuntime
from eulen.worker import JobQueue
from tests.conftest import StubIdentityProvider, bearer, unreachable_broker
from tests.eulen.agent.conftest import (
    Provider,
    RecordingQueue,
    install,
    open_thread,
    signed_in,
)

Subscribe = Callable[..., Awaitable[Subscription]]

TOKEN = "researcher"
OTHER = "someone-else"


async def _escape(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    token: str = TOKEN,
) -> uuid.UUID:
    user_id = await signed_in(api, identity, token)
    await subscribe(user_id, Tier.ESCAPE)
    return user_id


async def _start(api: httpx2.AsyncClient, thread_id: uuid.UUID, **body: object) -> httpx2.Response:
    payload = {"query": "What does the literature say about spaced repetition?", **body}
    return await api.post(
        f"/v1/threads/{thread_id}/deep-research", json=payload, headers=bearer(TOKEN)
    )


async def _ledger(runtime: AgentRuntime, reservation_id: uuid.UUID) -> CreditLedgerEntry:
    async with runtime.database.session() as session:
        found = await session.execute(
            select(CreditLedgerEntry).where(CreditLedgerEntry.reservation_id == reservation_id)
        )
        entry = found.scalars().one()
        session.expunge(entry)
        return entry


async def _remaining(api: httpx2.AsyncClient, token: str = TOKEN) -> Decimal:
    usage = (await api.get("/v1/usage", headers=bearer(token))).json()
    return Decimal(str(usage["general"]["remaining_5h"]))


async def _run(runtime: AgentRuntime, run_id: uuid.UUID) -> DeepResearchRun:
    async with runtime.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        assert run is not None
        session.expunge(run)
        return run


# ------------------------------------------------------------------- Deep Research ---


async def test_a_confirmed_run_is_reserved_and_dispatched_to_the_long_running_queue(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    queue: RecordingQueue,
) -> None:
    """§12.2: the reservation first, then the job — named onto §24.1's long-running class,
    because an unnamed dispatch lands on ARQ's default list, which no Eulen worker reads."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    before = await _remaining(api)

    response = await _start(api, thread_id, confirmed=True)

    assert response.status_code == status.HTTP_200_OK, response.text
    body = response.json()
    assert body["status"] == DeepResearchStatus.QUEUED.value
    assert body["thread_id"] == str(thread_id)
    assert queue.jobs == [(RUN_DEEP_RESEARCH, (body["id"],))]
    assert queue.queues == [JobQueue.LONG_RUNNING_AGENT.value]

    run = await _run(agent, uuid.UUID(body["id"]))
    assert run.reservation_id is not None
    entry = await _ledger(agent, run.reservation_id)
    assert entry.action is Action.DEEP_RESEARCH
    assert entry.status is LedgerStatus.RESERVED
    # The window refills continuously (§18.4), so between the two reads it gains back a
    # few hundredths: the drop is the reservation less whatever refilled meanwhile.
    dropped = before - await _remaining(api)
    assert entry.held_credits - Decimal(1) < dropped <= entry.held_credits

    read = await api.get(f"/v1/deep-research/{body['id']}", headers=bearer(TOKEN))
    assert read.status_code == status.HTTP_200_OK
    assert read.json()["id"] == body["id"]


async def test_an_unconfirmed_run_is_refused_before_anything_is_reserved(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    queue: RecordingQueue,
) -> None:
    """§12.2's precondition, enforced by the server rather than trusted to a client."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    before = await _remaining(api)

    response = await _start(api, thread_id)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["error"]["code"] == "confirmation_required"
    assert queue.jobs == []
    assert await _remaining(api) == before


async def test_idle_is_not_entitled_to_deep_research(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, agent: AgentRuntime
) -> None:
    await signed_in(api, identity, TOKEN)
    thread_id = await open_thread(api, TOKEN)

    response = await _start(api, thread_id, confirmed=True)

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json()["error"]["code"] == "not_entitled"


async def test_mach_starts_a_run_holding_only_its_opening_steps(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    queue: RecordingQueue,
) -> None:
    """A run is metered step by step (§12.5): it opens holding its plan, its first round
    and its report — never the whole run at a weight — so Mach's 5-hour window, smaller
    than a whole run could cost, can start one."""
    user_id = await signed_in(api, identity, TOKEN)
    await subscribe(user_id, Tier.MACH)
    thread_id = await open_thread(api, TOKEN)
    before = await _remaining(api)

    response = await _start(api, thread_id, confirmed=True)

    assert response.status_code == status.HTTP_200_OK, response.text
    assert queue.jobs == [(RUN_DEEP_RESEARCH, (response.json()["id"],))]
    run = await _run(agent, uuid.UUID(response.json()["id"]))
    assert run.reservation_id is not None
    entry = await _ledger(agent, run.reservation_id)
    assert entry.held_credits <= before


async def test_mach_gets_one_run_per_rolling_five_days(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    queue: RecordingQueue,
) -> None:
    """§12.4's "limited", decided as one run per rolling 5 days
    (`deep_research_mach_run_cap_per_5d`). The second is refused before anything is held,
    and refused as what it is — not as a spent window, which would be untrue."""
    user_id = await signed_in(api, identity, TOKEN)
    await subscribe(user_id, Tier.MACH)
    thread_id = await open_thread(api, TOKEN)
    first = await _start(api, thread_id, confirmed=True)
    assert first.status_code == status.HTTP_200_OK, first.text
    before = await _remaining(api)

    second = await _start(api, thread_id, confirmed=True)

    assert second.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert second.json()["error"]["code"] == "deep_research_allowance_exhausted"
    assert len(queue.jobs) == 1
    assert await _remaining(api) >= before


async def test_a_run_that_failed_on_eulens_side_does_not_consume_the_allowance(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    queue: RecordingQueue,
) -> None:
    """§12.4 (founder, 2026-10-13): a run that failed on Eulen's or the provider's side is not
    a use of the capability, so it does not burn the one run Mach gets per rolling five days —
    a provider outage or a deploy must not spend a student's whole allowance."""
    user_id = await signed_in(api, identity, TOKEN)
    await subscribe(user_id, Tier.MACH)
    thread_id = await open_thread(api, TOKEN)
    first = await _start(api, thread_id, confirmed=True)
    assert first.status_code == status.HTTP_200_OK, first.text

    async with agent.database.session() as session:
        run = await session.get(DeepResearchRun, uuid.UUID(first.json()["id"]))
        assert run is not None
        run.status = DeepResearchStatus.FAILED

    second = await _start(api, thread_id, confirmed=True)

    assert second.status_code == status.HTTP_200_OK, second.text
    assert len(queue.jobs) == 2


async def test_a_run_cannot_be_pointed_at_another_students_thread(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    queue: RecordingQueue,
) -> None:
    """§32.21: the tenant filter is application code, and it is the owner-checked lookup."""
    await signed_in(api, identity, OTHER)
    theirs = await open_thread(api, OTHER)
    await _escape(api, identity, subscribe)

    response = await _start(api, theirs, confirmed=True)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert queue.jobs == []


async def test_another_students_run_is_not_found_to_read_or_to_cancel(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """`404` for both, never `403`, which would confirm the run exists (§21.2)."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    run_id = (await _start(api, thread_id, confirmed=True)).json()["id"]
    other_id = await signed_in(api, identity, OTHER)
    await subscribe(other_id, Tier.ESCAPE)

    read = await api.get(f"/v1/deep-research/{run_id}", headers=bearer(OTHER))
    cancel = await api.post(f"/v1/deep-research/{run_id}/cancel", headers=bearer(OTHER))
    missing = await api.get(f"/v1/deep-research/{uuid.uuid4()}", headers=bearer(TOKEN))

    assert read.status_code == status.HTTP_404_NOT_FOUND
    assert cancel.status_code == status.HTTP_404_NOT_FOUND
    assert missing.status_code == status.HTTP_404_NOT_FOUND
    assert (await _run(agent, uuid.UUID(run_id))).status is DeepResearchStatus.QUEUED


async def test_cancelling_a_queued_run_returns_its_whole_reservation(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """The regression: a run cancelled before its job started was never settled by anyone.

    `execute` returns at once for a run that is no longer queued or running, so the
    settlement in its `finally` is never reached; the cancel route is the only party left
    that can give the reservation back, and it has to (§18.5).
    """
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    before = await _remaining(api)
    run_id = uuid.UUID((await _start(api, thread_id, confirmed=True)).json()["id"])

    cancelled = await api.post(f"/v1/deep-research/{run_id}/cancel", headers=bearer(TOKEN))

    assert cancelled.status_code == status.HTTP_200_OK
    assert cancelled.json()["status"] == DeepResearchStatus.CANCELLED.value
    assert cancelled.json()["stop_reason"] == DeepResearchStopReason.CANCELLED.value
    assert cancelled.json()["finished_at"] is not None
    run = await _run(agent, run_id)
    assert run.reservation_id is not None
    assert (await _ledger(agent, run.reservation_id)).status is LedgerStatus.RELEASED
    assert await _remaining(api) == before

    # Cancelling again changes nothing and releases nothing twice.
    again = await api.post(f"/v1/deep-research/{run_id}/cancel", headers=bearer(TOKEN))
    assert again.json()["status"] == DeepResearchStatus.CANCELLED.value
    assert await _remaining(api) == before


async def test_cancelling_a_running_run_leaves_its_settlement_to_the_worker(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """A running job settles against the work it actually did (§12.3), so the route only
    flags the run; releasing here too would refund work that was performed."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    run_id = uuid.UUID((await _start(api, thread_id, confirmed=True)).json()["id"])
    async with agent.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        assert run is not None
        run.status = DeepResearchStatus.RUNNING

    cancelled = await api.post(f"/v1/deep-research/{run_id}/cancel", headers=bearer(TOKEN))

    assert cancelled.json()["status"] == DeepResearchStatus.CANCELLED.value
    run = await _run(agent, run_id)
    assert run.reservation_id is not None
    assert (await _ledger(agent, run.reservation_id)).status is LedgerStatus.RESERVED


async def test_an_unreachable_broker_fails_the_run_and_charges_nothing(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    provider: Provider,
) -> None:
    """A real pool against a port nothing listens on. The run cannot reach a worker, so the
    student is told so — `503`, retryable — and the reservation goes back in full."""
    runtime = install(api_app, provider, queue=unreachable_broker())
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    before = await _remaining(api)

    response = await _start(api, thread_id, confirmed=True)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["error"]["code"] == "provider_unavailable"
    assert await _remaining(api) == before
    async with runtime.database.session() as session:
        runs = (await session.execute(select(DeepResearchRun))).scalars().all()
    assert [run.status for run in runs] == [DeepResearchStatus.FAILED]
    assert runs[0].stop_reason is DeepResearchStopReason.FAILED
    assert runs[0].reservation_id is not None
    assert (await _ledger(runtime, runs[0].reservation_id)).status is LedgerStatus.RELEASED


async def test_a_deployment_with_no_broker_charges_nothing_either(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    provider: Provider,
) -> None:
    """No queue at all is the same fact as an unreachable one: nothing will run this."""
    install(api_app, provider, queue=None)
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    before = await _remaining(api)

    response = await _start(api, thread_id, confirmed=True)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert await _remaining(api) == before


# ------------------------------------------------------------------------- Council ---


async def test_a_council_session_is_reserved_and_dispatched(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    queue: RecordingQueue,
) -> None:
    await _escape(api, identity, subscribe)

    response = await api.post(
        "/v1/council/sessions", json={"question": "Is P equal to NP?"}, headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_200_OK, response.text
    body = response.json()
    assert body["status"] == CouncilStatus.QUEUED.value
    assert body["takes"] == []
    assert queue.jobs == [(RUN_COUNCIL, (body["id"],))]
    assert queue.queues == [JobQueue.LONG_RUNNING_AGENT.value]

    read = await api.get(f"/v1/council/sessions/{body['id']}", headers=bearer(TOKEN))
    assert read.status_code == status.HTTP_200_OK
    assert read.json()["question"] == "Is P equal to NP?"


async def test_council_is_escape_only(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    queue: RecordingQueue,
) -> None:
    """A product gate, not a cost one (`entitlements.py`), and refused before reserving."""
    user_id = await signed_in(api, identity, TOKEN)
    await subscribe(user_id, Tier.MACH)

    response = await api.post(
        "/v1/council/sessions", json={"question": "Why?"}, headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert queue.jobs == []


async def test_another_students_council_session_is_not_found(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    created = await api.post(
        "/v1/council/sessions", json={"question": "Why?"}, headers=bearer(TOKEN)
    )
    await signed_in(api, identity, OTHER)

    theirs = await api.get(f"/v1/council/sessions/{created.json()['id']}", headers=bearer(OTHER))

    assert theirs.status_code == status.HTTP_404_NOT_FOUND


async def test_a_council_session_no_worker_receives_charges_nothing(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    provider: Provider,
) -> None:
    runtime = install(api_app, provider, queue=unreachable_broker())
    await _escape(api, identity, subscribe)
    before = await _remaining(api)

    response = await api.post(
        "/v1/council/sessions", json={"question": "Why?"}, headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert await _remaining(api) == before
    async with runtime.database.session() as session:
        sessions = (await session.execute(select(CouncilSession))).scalars().all()
    assert [found.status for found in sessions] == [CouncilStatus.FAILED]
    assert sessions[0].reservation_id is not None
    assert (await _ledger(runtime, sessions[0].reservation_id)).status is LedgerStatus.RELEASED
