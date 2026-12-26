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

import asyncio
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import select, update

from eulen.accounts.metering import Action, CreditLedgerEntry, LedgerStatus
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Subscription, Tier, TransitionReason
from eulen.agent.jobs import RUN_COUNCIL, RUN_DEEP_RESEARCH
from eulen.agent.models import (
    CouncilSession,
    CouncilStatus,
    DeepResearchRun,
    DeepResearchStatus,
    DeepResearchStopReason,
)
from eulen.agent.runtime import AgentRuntime
from eulen.blocks import JobQueue
from eulen.chat import streaming
from tests.conftest import StubIdentityProvider, bearer, unreachable_broker
from tests.eulen.agent.conftest import (
    Provider,
    RecordingQueue,
    install,
    open_thread,
    signed_in,
    signed_in_fresh,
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
    user_id = await signed_in_fresh(api, identity, token)
    await subscribe(user_id, Tier.MAX)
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
    # Named by the run and its dispatch number: a retried dispatch is the same job.
    assert queue.ids == [f"{RUN_DEEP_RESEARCH}:{body['id']}:0"]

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


async def test_plus_starts_a_run_holding_only_its_opening_steps(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    queue: RecordingQueue,
) -> None:
    """A run is metered step by step (§12.5): it opens holding its plan, its first round
    and its report — never the whole run at a weight — so Plus's 5-hour window, smaller
    than a whole run could cost, can start one."""
    user_id = await signed_in(api, identity, TOKEN)
    await subscribe(user_id, Tier.PLUS)
    thread_id = await open_thread(api, TOKEN)
    before = await _remaining(api)

    response = await _start(api, thread_id, confirmed=True)

    assert response.status_code == status.HTTP_200_OK, response.text
    assert queue.jobs == [(RUN_DEEP_RESEARCH, (response.json()["id"],))]
    run = await _run(agent, uuid.UUID(response.json()["id"]))
    assert run.reservation_id is not None
    entry = await _ledger(agent, run.reservation_id)
    assert entry.held_credits <= before


async def test_plus_gets_one_run_per_rolling_five_days(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    queue: RecordingQueue,
) -> None:
    """§12.4's "limited", decided as one run per rolling 5 days
    (`deep_research_plus_run_cap_per_5d`). The second is refused before anything is held,
    and refused as what it is — not as a spent window, which would be untrue."""
    user_id = await signed_in(api, identity, TOKEN)
    await subscribe(user_id, Tier.PLUS)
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
    a use of the capability, so it does not burn the one run Plus gets per rolling five days —
    a provider outage or a deploy must not spend a student's whole allowance."""
    user_id = await signed_in(api, identity, TOKEN)
    await subscribe(user_id, Tier.PLUS)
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
    await subscribe(other_id, Tier.MAX)

    read = await api.get(f"/v1/deep-research/{run_id}", headers=bearer(OTHER))
    cancel = await api.post(f"/v1/deep-research/{run_id}/cancel", headers=bearer(OTHER))
    trail = await api.get(f"/v1/deep-research/{run_id}/trail", headers=bearer(OTHER))
    missing = await api.get(f"/v1/deep-research/{uuid.uuid4()}", headers=bearer(TOKEN))
    no_trail = await api.get(f"/v1/deep-research/{uuid.uuid4()}/trail", headers=bearer(TOKEN))

    assert read.status_code == status.HTTP_404_NOT_FOUND
    assert cancel.status_code == status.HTTP_404_NOT_FOUND
    assert trail.status_code == status.HTTP_404_NOT_FOUND
    assert missing.status_code == status.HTTP_404_NOT_FOUND
    assert no_trail.status_code == status.HTTP_404_NOT_FOUND
    assert (await _run(agent, uuid.UUID(run_id))).status is DeepResearchStatus.QUEUED


async def test_a_run_not_yet_started_has_an_empty_trail_to_its_student(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    run_id = (await _start(api, thread_id, confirmed=True)).json()["id"]

    read = await api.get(f"/v1/deep-research/{run_id}/trail", headers=bearer(TOKEN))

    assert read.status_code == status.HTTP_200_OK, read.text
    assert read.json() == {"run_id": run_id, "status": "queued", "items": [], "last_seq": 0}


async def _research_runs(api: httpx2.AsyncClient, thread_id: uuid.UUID) -> list[dict[str, object]]:
    read = await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))
    assert read.status_code == status.HTTP_200_OK, read.text
    runs: list[dict[str, object]] = read.json()["research_runs"]
    return runs


async def test_a_thread_read_lists_its_working_runs_as_each_is_read_alone(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """A reload finds a queued or running run without waiting for its next round (§7.1, §12.3):
    oldest first, each exactly as `GET /v1/deep-research/{id}` describes it — whose it is and
    whether it was asked to stop included — and only this thread's."""
    user_id = await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    elsewhere = await open_thread(api, TOKEN)
    started = (await _start(api, thread_id, confirmed=True)).json()
    queued = started["id"]
    running = (await _start(api, thread_id, confirmed=True)).json()["id"]
    await _start(api, elsewhere, confirmed=True)
    await _running(agent, uuid.UUID(running), lease_seconds=60)
    asked = await api.post(f"/v1/deep-research/{running}/cancel", headers=bearer(TOKEN))
    assert asked.json()["status"] == DeepResearchStatus.RUNNING.value

    listed = await _research_runs(api, thread_id)

    described = [
        (await api.get(f"/v1/deep-research/{run_id}", headers=bearer(TOKEN))).json()
        for run_id in (queued, running)
    ]
    assert listed == described
    assert [run["status"] for run in listed] == ["queued", "running"]
    assert [run["user_id"] for run in listed] == [str(user_id)] * 2
    assert [run["cancel_requested"] for run in listed] == [False, True]
    assert [run["thread_id"] for run in listed] == [str(thread_id)] * 2
    # When each was asked, which a queued run has before it has started: what a client orders a
    # thread's runs and Council sessions by.
    created = [await _run(agent, uuid.UUID(run_id)) for run_id in (queued, running)]
    assert [datetime.fromisoformat(str(run["created_at"])) for run in listed] == [
        run.created_at for run in created
    ]
    assert started["created_at"] == listed[0]["created_at"]
    assert started["started_at"] is None


@pytest.mark.parametrize(
    "ended", [DeepResearchStatus.COMPLETED, DeepResearchStatus.CANCELLED, DeepResearchStatus.FAILED]
)
async def test_a_run_that_has_ended_leaves_the_thread_read(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    ended: DeepResearchStatus,
) -> None:
    """An ended run is not working in the thread any more: a completed one is its report, a
    message on the thread, and a cancelled or failed one left nothing to show."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    assert await _research_runs(api, thread_id) == []
    run_id = uuid.UUID((await _start(api, thread_id, confirmed=True)).json()["id"])
    assert [run["id"] for run in await _research_runs(api, thread_id)] == [str(run_id)]

    async with agent.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        assert run is not None
        run.status = ended
        run.finished_at = datetime.now(UTC)

    assert await _research_runs(api, thread_id) == []


async def test_a_thread_read_shows_no_run_to_someone_who_cannot_read_the_thread(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """The runs travel with the thread and only with it: a student who may not read the thread
    is told it does not exist, never that something is working in it (§21.2)."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    await _start(api, thread_id, confirmed=True)
    await signed_in(api, identity, OTHER)

    read = await api.get(f"/v1/threads/{thread_id}", headers=bearer(OTHER))

    assert read.status_code == status.HTTP_404_NOT_FOUND
    assert read.json()["error"]["code"] == "not_found"
    assert "research_runs" not in read.json()


async def test_a_started_run_is_announced_on_its_threads_activity_at_once(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """Everyone watching the thread learns of the run when it starts, not a round later: its
    progress is published only when a round finishes, and nothing else said it existed."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)

    run_id = (await _start(api, thread_id, confirmed=True)).json()["id"]

    assert agent.hub is not None
    events = agent.hub.follow(streaming.ThreadActivity.key(str(thread_id)), after=None)
    try:
        async with asyncio.timeout(10):
            async for event in events:
                if event is not None and event.kind is streaming.EventKind.RESEARCH_PROGRESS:
                    break
    finally:
        await events.aclose()
    assert event is not None
    assert event.data == {
        "run_id": run_id,
        "status": DeepResearchStatus.QUEUED.value,
        "batches_completed": 0,
        "confidence": 0.0,
    }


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


async def _running(agent: AgentRuntime, run_id: uuid.UUID, *, lease_seconds: float | None) -> None:
    """Put a started run into `running`, held by a worker whose lease lasts `lease_seconds`
    from now (negative: a worker that died and let it lapse), or by none."""
    async with agent.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        assert run is not None
        run.status = DeepResearchStatus.RUNNING
        if lease_seconds is not None:
            run.lease_token = uuid.uuid4()
            run.lease_expires_at = datetime.now(UTC) + timedelta(seconds=lease_seconds)


async def test_cancelling_a_run_a_worker_holds_records_the_request_and_leaves_the_ending_to_it(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """A running job settles against the work it actually did (§12.3), so the route only
    records the request; releasing here too would refund work that was performed, and a
    status written here would be one the worker then has to overwrite — the race that let a
    cancelled run be completed and delivered."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    run_id = uuid.UUID((await _start(api, thread_id, confirmed=True)).json()["id"])
    await _running(agent, run_id, lease_seconds=60)

    cancelled = await api.post(f"/v1/deep-research/{run_id}/cancel", headers=bearer(TOKEN))

    assert cancelled.json()["status"] == DeepResearchStatus.RUNNING.value
    assert cancelled.json()["cancel_requested"] is True
    run = await _run(agent, run_id)
    assert run.status is DeepResearchStatus.RUNNING
    assert run.cancel_requested_at is not None
    assert run.reservation_id is not None
    assert (await _ledger(agent, run.reservation_id)).status is LedgerStatus.RESERVED


async def test_cancelling_a_run_no_worker_holds_closes_it_here(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """A worker that died has no one to see the request, and the next job may be minutes
    away: the route closes the run itself, under the same lock, and the hold goes back."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    before = await _remaining(api)
    run_id = uuid.UUID((await _start(api, thread_id, confirmed=True)).json()["id"])
    await _running(agent, run_id, lease_seconds=-5)

    cancelled = await api.post(f"/v1/deep-research/{run_id}/cancel", headers=bearer(TOKEN))

    assert cancelled.json()["status"] == DeepResearchStatus.CANCELLED.value
    run = await _run(agent, run_id)
    assert run.lease_token is None
    assert run.reservation_id is not None
    assert (await _ledger(agent, run.reservation_id)).status is LedgerStatus.RELEASED
    assert await _remaining(api) == before


async def test_cancelling_a_finished_run_changes_nothing(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    run_id = uuid.UUID((await _start(api, thread_id, confirmed=True)).json()["id"])
    async with agent.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        assert run is not None
        run.status = DeepResearchStatus.COMPLETED

    cancelled = await api.post(f"/v1/deep-research/{run_id}/cancel", headers=bearer(TOKEN))

    assert cancelled.json()["status"] == DeepResearchStatus.COMPLETED.value
    assert cancelled.json()["cancel_requested"] is False
    assert (await _run(agent, run_id)).cancel_requested_at is None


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

QUESTION = "Is P equal to NP?"


async def _ask(
    api: httpx2.AsyncClient, thread_id: uuid.UUID, question: str = QUESTION, token: str = TOKEN
) -> httpx2.Response:
    return await api.post(
        f"/v1/threads/{thread_id}/council", json={"question": question}, headers=bearer(token)
    )


async def _council(api: httpx2.AsyncClient) -> uuid.UUID:
    """A session asked in a new chat — a thread first, as the composer opens one."""
    created = await _ask(api, await open_thread(api, TOKEN))
    assert created.status_code == status.HTTP_200_OK, created.text
    return uuid.UUID(created.json()["id"])


async def test_a_council_session_is_asked_in_a_thread_reserved_and_dispatched(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    queue: RecordingQueue,
) -> None:
    user_id = await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)

    response = await _ask(api, thread_id)

    assert response.status_code == status.HTTP_200_OK, response.text
    body = response.json()
    assert body["status"] == CouncilStatus.QUEUED.value
    assert body["thread_id"] == str(thread_id)
    assert body["user_id"] == str(user_id)
    assert body["message_id"] is None
    assert body["takes"] == []
    assert queue.jobs == [(RUN_COUNCIL, (body["id"],))]
    assert queue.queues == [JobQueue.LONG_RUNNING_AGENT.value]

    read = await api.get(f"/v1/council/sessions/{body['id']}", headers=bearer(TOKEN))
    assert read.status_code == status.HTTP_200_OK
    assert read.json() == body
    # No message is posted for the question: the thread holds nothing until the answer lands,
    # and a reload finds the deliberation under way in the thread's read.
    thread = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()
    assert thread["messages"] == []
    [working] = thread["council_sessions"]
    assert working == {
        "id": body["id"],
        "thread_id": str(thread_id),
        "user_id": str(user_id),
        "status": CouncilStatus.QUEUED.value,
        "created_at": body["created_at"],
        "cancel_requested": False,
    }


async def test_a_council_sessions_start_is_announced_on_its_threads_activity(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """Everyone watching a shared thread learns that a deliberation is under way in it."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)

    session_id = (await _ask(api, thread_id)).json()["id"]

    assert agent.hub is not None
    events = agent.hub.follow(streaming.ThreadActivity.key(str(thread_id)), after=None)
    try:
        async with asyncio.timeout(10):
            async for event in events:
                if event is not None and event.kind is streaming.EventKind.COUNCIL_PROGRESS:
                    break
    finally:
        await events.aclose()
    assert event is not None
    assert event.data == {"session_id": session_id, "status": CouncilStatus.QUEUED.value}


async def test_council_cannot_be_asked_in_another_students_thread(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    queue: RecordingQueue,
) -> None:
    """Deep Research's thread rule (§32.21): the caller must be able to post in the thread the
    answer will be delivered to, and a thread they cannot reach is `not_found`."""
    await signed_in(api, identity, OTHER)
    theirs = await open_thread(api, OTHER)
    await _escape(api, identity, subscribe)

    response = await _ask(api, theirs)
    nowhere = await _ask(api, uuid.uuid4())

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert nowhere.status_code == status.HTTP_404_NOT_FOUND
    assert queue.jobs == []


async def test_a_retried_council_request_is_the_same_session(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    queue: RecordingQueue,
) -> None:
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    headers = {**bearer(TOKEN), "Idempotency-Key": "convene-once"}

    first = await api.post(
        f"/v1/threads/{thread_id}/council", json={"question": QUESTION}, headers=headers
    )
    again = await api.post(
        f"/v1/threads/{thread_id}/council", json={"question": QUESTION}, headers=headers
    )

    assert first.status_code == again.status_code == status.HTTP_200_OK, again.text
    assert first.json()["id"] == again.json()["id"]
    async with agent.database.session() as session:
        assert len((await session.execute(select(CouncilSession))).scalars().all()) == 1


async def test_council_is_no_longer_asked_or_listed_outside_a_thread(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    queue: RecordingQueue,
) -> None:
    """Council is a mode of Chat (founder, 2026-12-15): the top-level start and list are gone."""
    await _escape(api, identity, subscribe)

    started = await api.post(
        "/v1/council/sessions", json={"question": QUESTION}, headers=bearer(TOKEN)
    )
    listed = await api.get("/v1/council/sessions", headers=bearer(TOKEN))

    assert started.status_code == status.HTTP_404_NOT_FOUND
    assert listed.status_code == status.HTTP_404_NOT_FOUND
    assert queue.jobs == []


async def test_a_council_session_runs_at_the_dial_the_student_set_for_council(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    queue: RecordingQueue,
) -> None:
    """§13.4 end to end: Council's own dial, set through `PATCH /v1/me/preferences`, is the
    setting a session is sized and run at — not the Chat dial, and not the default."""
    await _escape(api, identity, subscribe)
    dialled = await api.patch(
        "/v1/me/preferences",
        json={"reasoning_default": "max", "council_reasoning_default": "low"},
        headers=bearer(TOKEN),
    )
    assert dialled.status_code == status.HTTP_200_OK, dialled.text

    session_id = await _council(api)

    async with agent.database.session() as session:
        row = await session.get(CouncilSession, session_id)
        assert row is not None
        assert row.reasoning_effort == "low"


async def test_council_is_max_only(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    queue: RecordingQueue,
) -> None:
    """A product gate, not a cost one (`entitlements.py`), and refused before reserving."""
    user_id = await signed_in(api, identity, TOKEN)
    await subscribe(user_id, Tier.PLUS)
    thread_id = await open_thread(api, TOKEN)

    response = await _ask(api, thread_id, "Why?")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert queue.jobs == []


async def test_another_students_council_session_is_not_found(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """`404` to read, read the trail of, cancel or follow, never `403`, which would confirm the
    session exists (§21.2)."""
    await _escape(api, identity, subscribe)
    session_id = await _council(api)
    other_id = await signed_in(api, identity, OTHER)
    await subscribe(other_id, Tier.MAX)

    read = await api.get(f"/v1/council/sessions/{session_id}", headers=bearer(OTHER))
    trail = await api.get(f"/v1/council/sessions/{session_id}/trail", headers=bearer(OTHER))
    cancel = await api.post(f"/v1/council/sessions/{session_id}/cancel", headers=bearer(OTHER))
    follow = await api.get(f"/v1/council/sessions/{session_id}/stream", headers=bearer(OTHER))
    no_trail = await api.get(f"/v1/council/sessions/{uuid.uuid4()}/trail", headers=bearer(TOKEN))

    for refused in (read, trail, cancel, follow, no_trail):
        assert refused.status_code == status.HTTP_404_NOT_FOUND
    async with agent.database.session() as session:
        row = await session.get(CouncilSession, session_id)
    assert row is not None and row.status is CouncilStatus.QUEUED


async def test_a_council_session_not_yet_started_has_an_empty_trail_to_its_student(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    session_id = await _council(api)

    read = await api.get(f"/v1/council/sessions/{session_id}/trail", headers=bearer(TOKEN))

    assert read.status_code == status.HTTP_200_OK, read.text
    assert read.json() == {
        "session_id": str(session_id),
        "status": "queued",
        "items": [],
        "last_seq": 0,
    }


async def test_a_downgraded_students_council_session_stays_readable(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§19.5: Council access goes dormant on downgrade and nothing is deleted. The gate is on
    *asking*, never on reading back a deliberation the student already asked for."""
    user_id = await _escape(api, identity, subscribe)
    session_id = await _council(api)
    await subscribe(user_id, Tier.PLUS, reason=TransitionReason.DOWNGRADE)

    read = await api.get(f"/v1/council/sessions/{session_id}", headers=bearer(TOKEN))
    trail = await api.get(f"/v1/council/sessions/{session_id}/trail", headers=bearer(TOKEN))

    assert read.status_code == status.HTTP_200_OK, read.text
    assert trail.status_code == status.HTTP_200_OK, trail.text


async def test_a_council_session_no_worker_receives_charges_nothing(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    provider: Provider,
) -> None:
    runtime = install(api_app, provider, queue=unreachable_broker())
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    before = await _remaining(api)

    response = await _ask(api, thread_id, "Why?")

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert await _remaining(api) == before
    async with runtime.database.session() as session:
        sessions = (await session.execute(select(CouncilSession))).scalars().all()
    assert [found.status for found in sessions] == [CouncilStatus.FAILED]
    assert sessions[0].reservation_id is not None
    assert (await _ledger(runtime, sessions[0].reservation_id)).status is LedgerStatus.RELEASED


# ------------------------------------------------------------- progress and cancel ---


def _frames(body: str) -> list[tuple[str, str | None, dict[str, object]]]:
    """An SSE body as `(event, id, data)` triples."""
    frames: list[tuple[str, str | None, dict[str, object]]] = []
    for block in re.split(r"\n\n", body.strip()):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        if "event" in fields:
            frames.append((fields["event"], fields.get("id"), json.loads(fields["data"])))
    return frames


async def test_a_runs_progress_is_followed_live_and_resumed_from_the_last_event_seen(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """The audit's finding: `research_progress` was defined and never emitted to anything a
    client could follow. The run publishes under its own id; this is the route that serves it."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    run_id = uuid.UUID((await _start(api, thread_id, confirmed=True)).json()["id"])
    published = [
        await agent.stream.publish(
            str(run_id), streaming.research_progress(batches_completed=1, confidence=0.4)
        ),
        await agent.stream.publish(
            str(run_id), streaming.research_progress(batches_completed=2, confidence=0.7)
        ),
        await agent.stream.publish(str(run_id), streaming.done(message_id="m-1")),
    ]

    whole = await api.get(f"/v1/deep-research/{run_id}/stream", headers=bearer(TOKEN))

    assert whole.status_code == status.HTTP_200_OK
    assert whole.headers["content-type"].startswith("text/event-stream")
    assert [frame[0] for frame in _frames(whole.text)] == [
        streaming.EventKind.RESEARCH_PROGRESS.value,
        streaming.EventKind.RESEARCH_PROGRESS.value,
        streaming.EventKind.DONE.value,
    ]
    resumed = await api.get(
        f"/v1/deep-research/{run_id}/stream",
        headers={**bearer(TOKEN), "Last-Event-ID": str(published[0].id)},
    )
    assert [frame[2].get("batches_completed") for frame in _frames(resumed.text)] == [2, None]


async def test_a_runs_stream_is_its_students_alone(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    run_id = (await _start(api, thread_id, confirmed=True)).json()["id"]
    await signed_in(api, identity, OTHER)

    theirs = await api.get(f"/v1/deep-research/{run_id}/stream", headers=bearer(OTHER))
    nobody = await api.get(f"/v1/deep-research/{uuid.uuid4()}/stream", headers=bearer(TOKEN))

    assert theirs.status_code == status.HTTP_404_NOT_FOUND
    assert nobody.status_code == status.HTTP_404_NOT_FOUND


async def test_a_run_whose_buffer_expired_is_still_told_how_it_ended(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    run_id = uuid.UUID((await _start(api, thread_id, confirmed=True)).json()["id"])
    async with agent.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        assert run is not None
        run.status = DeepResearchStatus.CANCELLED

    response = await api.get(f"/v1/deep-research/{run_id}/stream", headers=bearer(TOKEN))

    assert [frame[0] for frame in _frames(response.text)] == [streaming.EventKind.STOPPED.value]


async def test_a_progress_buffer_without_terminal_publish_ends_from_the_durable_outcome(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    run_id = uuid.UUID((await _start(api, thread_id, confirmed=True)).json()["id"])
    await agent.stream.publish(
        str(run_id), streaming.research_progress(batches_completed=1, confidence=0.4)
    )
    async with agent.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        assert run is not None
        run.status = DeepResearchStatus.CANCELLED
    monkeypatch.setattr(streaming, "KEEP_ALIVE_SECONDS", 0.1)
    async with asyncio.timeout(5):
        response = await api.get(f"/v1/deep-research/{run_id}/stream", headers=bearer(TOKEN))
    assert [frame[0] for frame in _frames(response.text)] == [
        streaming.EventKind.RESEARCH_PROGRESS.value,
        streaming.EventKind.STOPPED.value,
    ]


async def test_cancelling_a_council_session_no_worker_holds_closes_it_and_returns_the_hold(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """The audit's finding: Council had no cancel at all, so a deliberation ran, and charged,
    to the end however the student felt about it."""
    await _escape(api, identity, subscribe)
    before = await _remaining(api)
    session_id = await _council(api)

    cancelled = await api.post(f"/v1/council/sessions/{session_id}/cancel", headers=bearer(TOKEN))

    assert cancelled.status_code == status.HTTP_200_OK, cancelled.text
    assert cancelled.json()["status"] == CouncilStatus.CANCELLED.value
    async with agent.database.session() as session:
        row = await session.get(CouncilSession, session_id)
    assert row is not None and row.reservation_id is not None
    assert (await _ledger(agent, row.reservation_id)).status is LedgerStatus.RELEASED
    assert await _remaining(api) == before
    followed = await api.get(f"/v1/council/sessions/{session_id}/stream", headers=bearer(TOKEN))
    assert [frame[0] for frame in _frames(followed.text)] == [streaming.EventKind.STOPPED.value]
    # And everyone watching its thread learns it ended, as from the worker.
    assert row.thread_id is not None
    assert agent.hub is not None
    seen = agent.hub.follow(streaming.ThreadActivity.key(str(row.thread_id)), after=None)
    progress: list[dict[str, object]] = []
    try:
        async with asyncio.timeout(10):
            async for event in seen:
                if event is not None and event.kind is streaming.EventKind.COUNCIL_PROGRESS:
                    progress.append(dict(event.data))
                    if event.data["status"] == CouncilStatus.CANCELLED.value:
                        break
    finally:
        await seen.aclose()
    assert progress[-1] == {"session_id": str(session_id), "status": "cancelled"}


async def test_cancelling_a_council_session_a_worker_holds_records_the_request(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    session_id = await _council(api)
    async with agent.database.session() as session:
        row = await session.get(CouncilSession, session_id)
        assert row is not None
        row.status = CouncilStatus.RUNNING
        row.lease_token = uuid.uuid4()
        row.lease_expires_at = datetime.now(UTC) + timedelta(seconds=60)

    cancelled = await api.post(f"/v1/council/sessions/{session_id}/cancel", headers=bearer(TOKEN))

    assert cancelled.json()["status"] == CouncilStatus.RUNNING.value
    assert cancelled.json()["cancel_requested"] is True
    async with agent.database.session() as session:
        row = await session.get(CouncilSession, session_id)
    assert row is not None and row.cancel_requested_at is not None
    assert row.reservation_id is not None
    assert (await _ledger(agent, row.reservation_id)).status is LedgerStatus.RESERVED


async def test_a_follower_of_a_working_run_with_no_buffer_is_kept_alive_until_it_ends(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing published yet and the run still working: the follower is kept alive rather
    than told an ending that has not happened, and is told the real one when it comes."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    run_id = uuid.UUID((await _start(api, thread_id, confirmed=True)).json()["id"])
    monkeypatch.setattr(streaming, "KEEP_ALIVE_SECONDS", 0.1)

    async def fail_later() -> None:
        await asyncio.sleep(0.5)
        async with agent.database.session() as session:
            run = await session.get(DeepResearchRun, run_id)
            assert run is not None
            run.status = DeepResearchStatus.FAILED

    ending = asyncio.create_task(fail_later())
    async with asyncio.timeout(10):
        response = await api.get(f"/v1/deep-research/{run_id}/stream", headers=bearer(TOKEN))
    await ending

    assert response.text.startswith(":")  # at least one keep-alive comment came first
    assert [frame[0] for frame in _frames(response.text)] == [streaming.EventKind.ERROR.value]


async def _shut_out_soon(agent: AgentRuntime) -> None:
    await asyncio.sleep(0.5)
    async with agent.database.session() as session:
        await session.execute(update(User).values(suspended_at=datetime.now(UTC)))


@pytest.mark.parametrize("kind", ["deep-research", "council/sessions"])
async def test_a_follower_shut_out_meanwhile_is_sent_nothing_more(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    """§5.8: the run is still working, and its stream ends without an ending."""
    await _escape(api, identity, subscribe)
    if kind == "deep-research":
        thread_id = await open_thread(api, TOKEN)
        followed = uuid.UUID((await _start(api, thread_id, confirmed=True)).json()["id"])
    else:
        followed = await _council(api)
    monkeypatch.setattr(streaming, "KEEP_ALIVE_SECONDS", 0.1)
    shutting = asyncio.create_task(_shut_out_soon(agent))

    async with asyncio.timeout(10):
        response = await api.get(f"/v1/{kind}/{followed}/stream", headers=bearer(TOKEN))
    await shutting

    assert response.text.startswith(":")
    assert _frames(response.text) == []


@pytest.mark.parametrize(
    ("ended", "kind"),
    [
        (CouncilStatus.COMPLETED, streaming.EventKind.DONE),
        (CouncilStatus.CANCELLED, streaming.EventKind.STOPPED),
        (CouncilStatus.FAILED, streaming.EventKind.ERROR),
    ],
)
async def test_a_council_session_whose_buffer_expired_is_still_told_how_it_ended(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    ended: CouncilStatus,
    kind: streaming.EventKind,
) -> None:
    await _escape(api, identity, subscribe)
    session_id = await _council(api)
    answer = uuid.uuid4()
    async with agent.database.session() as session:
        row = await session.get(CouncilSession, session_id)
        assert row is not None
        row.status = ended
        if ended is CouncilStatus.COMPLETED:
            row.message_id = answer

    response = await api.get(f"/v1/council/sessions/{session_id}/stream", headers=bearer(TOKEN))

    frames = _frames(response.text)
    assert [frame[0] for frame in frames] == [kind.value]
    if kind is streaming.EventKind.DONE:
        # The answer's message, never the session: `done` names what the thread now holds.
        assert frames[0][2]["message_id"] == str(answer)
