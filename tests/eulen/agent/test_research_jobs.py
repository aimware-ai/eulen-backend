"""Deep Research and Council, run the way the worker runs them (§12.3, §13.2, §24.1).

**These are the jobs, not a rebuilt copy of them**: each test starts the run through its
route — so the reservation, the row and the thread are the ones a student's request leaves —
and then calls the exact coroutine `eulen/worker.py` registers, with the exact `ctx` shape it
populates. The provider is answered at its transport (§29.3); retrieval walks the real,
database-backed rungs.

Three properties carry the module:

- **Settlement always happens, from real usage** (§18.5, §18.6) — on completion, on
  cancellation and on failure — and a refund returns credits to the ledger they came from.
- **§10.12's citation guarantee holds for a whole run's report**: a verified quote is stored
  as a citation, and a fabricated one never reaches the student.
- **Every job is idempotent** (§24.3): a redelivered job for a finished run is a no-op.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from eulen.accounts.buckets import _bucket_key, _overage_key
from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import (
    CreditBucket,
    CreditLedgerEntry,
    LedgerStatus,
    OverageBalance,
    Pool,
    Window,
)
from eulen.accounts.models import ReasoningTemperature, User
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.agent import council, deep_research, jobs
from eulen.agent.models import (
    CouncilSession,
    CouncilStage,
    CouncilStatus,
    CouncilTake,
    DeepResearchRun,
    DeepResearchStatus,
    DeepResearchStopReason,
)
from eulen.agent.runtime import AgentRuntime
from eulen.chat import service as chat_service
from eulen.chat.models import Message, MessageCitation, MessageRole, Thread
from eulen.data.redis import RedisConnection
from eulen.inference.client import InferenceError
from eulen.inference.reasoning import effort_for
from eulen.knowledge import citations, corpus
from eulen.knowledge.models import DocumentKind
from eulen.retention.models import Notification, NotificationCategory
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import (
    Provider,
    RecordingQueue,
    answer,
    install,
    open_thread,
    signed_in,
    tool_call,
    unavailable,
)

Subscribe = Callable[..., Awaitable[Subscription]]

# Distinct from `test_research_routes.py`'s token on purpose. `require_principal` rate-limits
# by identity subject in Redis — a minute's window shared across the whole run and never
# flushed — so two files signed in as the same student spend one bucket between them, and a
# random test order that put this file's requests beside that file's drove both into `429`.
TOKEN = "research-jobs"

PASSAGE = (
    "Mitosis is the process by which a eukaryotic cell separates the chromosomes in its "
    "nucleus into two identical sets in two nuclei."
)

PLAN = json.dumps({"angles": ["what mitosis separates", "how the nuclei form"]})

DEEP_RESEARCH_PLAN = Purpose.DEEP_RESEARCH_PLAN.value
DEEP_RESEARCH_SYNTHESIS = Purpose.DEEP_RESEARCH_SYNTHESIS.value


@pytest.fixture
def bounded(api_app: FastAPI, provider: Provider, queue: RecordingQueue) -> AgentRuntime:
    """The agent runtime, answered by `provider`, with a run bounded to two batches.

    Two rather than the configured ceiling, so a run whose stop signal never crosses the
    threshold still ends quickly — the batch ceiling is one of the two hard bounds §12.3
    requires, and it is exactly what these runs exercise when they do not saturate.
    """
    runtime = install(api_app, provider, queue=queue)
    settings = runtime.settings.model_copy(update={"deep_research_batch_ceiling": 2})
    return install(api_app, provider, queue=queue, settings=settings)


def _ctx(runtime: AgentRuntime) -> dict[str, Any]:
    """Exactly what `eulen/worker.py` puts in a job's context for this package."""
    return {jobs.CONTEXT_AGENT: runtime}


async def _student(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, subscribe: Subscribe
) -> uuid.UUID:
    user_id = await signed_in(api, identity, TOKEN)
    await subscribe(user_id, Tier.ESCAPE)
    return user_id


async def _started(api: httpx2.AsyncClient) -> tuple[uuid.UUID, uuid.UUID]:
    """A run started through its route: `(run_id, thread_id)`."""
    thread_id = await open_thread(api, TOKEN)
    response = await api.post(
        f"/v1/threads/{thread_id}/deep-research",
        json={"query": "How does mitosis separate chromosomes?", "confirmed": True},
        headers=bearer(TOKEN),
    )
    assert response.status_code == 200, response.text
    return uuid.UUID(response.json()["id"]), thread_id


async def _run(runtime: AgentRuntime, run_id: uuid.UUID) -> DeepResearchRun:
    async with runtime.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        assert run is not None
        session.expunge(run)
        return run


async def _ledger_status(runtime: AgentRuntime, reservation_id: uuid.UUID | None) -> LedgerStatus:
    assert reservation_id is not None
    async with runtime.database.session() as session:
        found = await session.execute(
            select(CreditLedgerEntry.status).where(
                CreditLedgerEntry.reservation_id == reservation_id
            )
        )
        return found.scalar_one()


async def _assistant_messages(runtime: AgentRuntime, thread_id: uuid.UUID) -> list[Message]:
    async with runtime.database.session() as session:
        found = await session.execute(
            select(Message).where(
                Message.thread_id == thread_id, Message.role == MessageRole.ASSISTANT
            )
        )
        return list(found.scalars().all())


async def _corpus(runtime: AgentRuntime) -> uuid.UUID:
    """One licence-cleared book passage the database-backed rungs can find."""
    async with runtime.database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.BOOK,
            title="Introduction to Cell Biology",
            language="en",
            licence_cleared_at=datetime.now(UTC),
        )
        chunk = await corpus.add_chunk(
            session,
            document,
            body=PASSAGE,
            order_index=0,
            page=41,
            bbox={"top": 0.1, "left": 0.1, "width": 0.5, "height": 0.05},
            english_configuration="english",
            arabic_configuration="arabic",
        )
        return chunk.id


# ------------------------------------------------------------------- Deep Research ---


async def test_a_run_plans_searches_and_publishes_a_verified_report(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """End to end: the plan is stored, the model's own search reaches the corpus, the
    passage it found is in front of the synthesis, and the quote it makes is verified and
    stored as a citation on the thread's new message (§10.12, §12.3)."""
    await _student(api, identity, subscribe)
    chunk_id = await _corpus(bounded)
    run_id, thread_id = await _started(api)
    provider.say(
        DEEP_RESEARCH_PLAN,
        answer(PLAN),
        tool_call("mitosis chromosomes nuclei"),
        answer("Found a textbook passage on mitosis; the nuclei part is thin."),
    )
    provider.say(DEEP_RESEARCH_SYNTHESIS, answer('Mitosis "separates the chromosomes" [1].'))

    assert await jobs.run_deep_research(_ctx(bounded), str(run_id)) == "done"

    run = await _run(bounded, run_id)
    assert run.status is DeepResearchStatus.COMPLETED
    assert run.stop_reason in (
        DeepResearchStopReason.SATURATED,
        DeepResearchStopReason.BATCH_CEILING,
    )
    assert run.plan == json.loads(PLAN)
    assert run.batches_completed >= 1
    assert run.confidence is not None
    assert run.started_at is not None and run.finished_at is not None

    # The tool call was executed and its result — the found passage — is what the
    # synthesis was written from.
    [synthesis] = provider.bodies(DEEP_RESEARCH_SYNTHESIS)
    assert PASSAGE in json.dumps(synthesis, ensure_ascii=False)
    first_batch = provider.bodies(DEEP_RESEARCH_PLAN)[1]
    assert [tool["function"]["name"] for tool in first_batch["tools"]] == ["search"]

    [message] = await _assistant_messages(bounded, thread_id)
    assert message.id == run.message_id
    assert message.content == 'Mitosis "separates the chromosomes" [1].'
    async with bounded.database.session() as session:
        stored = (await session.execute(select(MessageCitation))).scalars().all()
    assert [(row.chunk_id, row.quote, row.verified) for row in stored] == [
        (chunk_id, "separates the chromosomes", True)
    ]
    assert await _ledger_status(bounded, run.reservation_id) is LedgerStatus.SETTLED


async def test_a_fabricated_quote_in_a_report_never_reaches_the_student(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """§29.2's citation-enforcement test, applied to Deep Research: one corrective
    regeneration is asked for, and a second violation degrades to an uncited report."""
    await _student(api, identity, subscribe)
    run_id, thread_id = await _started(api)
    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN), answer("Nothing much turned up."))
    provider.say(
        DEEP_RESEARCH_SYNTHESIS,
        answer('It "was discovered in 1742 by nobody" [1].'),
        answer('It "was still discovered by nobody" [1].'),
    )

    await jobs.run_deep_research(_ctx(bounded), str(run_id))

    _, corrective = provider.bodies(DEEP_RESEARCH_SYNTHESIS)
    # The corrective request replays the rejected report and asks for it to be fixed.
    assert corrective["messages"][-2]["content"] == 'It "was discovered in 1742 by nobody" [1].'
    assert corrective["messages"][-1]["content"] == citations.CORRECTIVE_INSTRUCTION
    # The second violation is published with its attribution stripped — the words stay,
    # the reference to a passage that does not say them goes.
    [message] = await _assistant_messages(bounded, thread_id)
    assert message.content == 'It "was still discovered by nobody".'
    assert citations.extract(message.content) == ()
    async with bounded.database.session() as session:
        assert (await session.execute(select(MessageCitation))).scalars().all() == []
    assert (await _run(bounded, run_id)).status is DeepResearchStatus.COMPLETED


async def test_a_run_cancelled_mid_flight_settles_for_what_it_did(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """The student cancels while the plan is being written. The job notices before its
    first batch (§12.3), publishes nothing, and settles against the one call it made —
    never a hard stop that leaves the reservation open."""
    await _student(api, identity, subscribe)
    run_id, thread_id = await _started(api)

    async def cancel() -> None:
        response = await api.post(f"/v1/deep-research/{run_id}/cancel", headers=bearer(TOKEN))
        assert response.json()["status"] == DeepResearchStatus.CANCELLED.value

    provider.before(DEEP_RESEARCH_PLAN, cancel)
    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN))

    await jobs.run_deep_research(_ctx(bounded), str(run_id))

    run = await _run(bounded, run_id)
    assert run.status is DeepResearchStatus.CANCELLED
    assert run.stop_reason is DeepResearchStopReason.CANCELLED
    assert run.message_id is None
    assert len(provider.bodies(DEEP_RESEARCH_PLAN)) == 1
    assert provider.bodies(DEEP_RESEARCH_SYNTHESIS) == []
    assert await _assistant_messages(bounded, thread_id) == []
    assert await _ledger_status(bounded, run.reservation_id) is LedgerStatus.SETTLED


async def test_a_failed_plan_is_survived_and_the_question_itself_is_researched(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    await _student(api, identity, subscribe)
    run_id, _ = await _started(api)
    provider.say(DEEP_RESEARCH_PLAN, unavailable(), answer("A first look."))

    await jobs.run_deep_research(_ctx(bounded), str(run_id))

    run = await _run(bounded, run_id)
    assert run.status is DeepResearchStatus.COMPLETED
    assert run.plan == {"angles": ["How does mitosis separate chromosomes?"]}


async def test_a_provider_failure_fails_the_run_and_releases_its_hold(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    await _student(api, identity, subscribe)
    run_id, thread_id = await _started(api)
    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN), answer("Found little."))
    provider.fail(DEEP_RESEARCH_SYNTHESIS)

    with pytest.raises(InferenceError):
        await jobs.run_deep_research(_ctx(bounded), str(run_id))

    run = await _run(bounded, run_id)
    assert run.status is DeepResearchStatus.FAILED
    assert run.stop_reason is DeepResearchStopReason.FAILED
    assert await _assistant_messages(bounded, thread_id) == []
    # A provider failure is Eulen's side (§20.5): the whole hold goes back, and what the run
    # had already cost is recorded as Eulen's rather than charged.
    assert await _ledger_status(bounded, run.reservation_id) is LedgerStatus.RELEASED


async def test_a_redelivered_job_for_a_finished_run_does_nothing(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """§24.3 assumes at-least-once execution."""
    await _student(api, identity, subscribe)
    run_id, thread_id = await _started(api)
    await jobs.run_deep_research(_ctx(bounded), str(run_id))
    calls = len(provider.requests)

    await jobs.run_deep_research(_ctx(bounded), str(run_id))
    await jobs.run_deep_research(_ctx(bounded), str(uuid.uuid4()))

    assert len(provider.requests) == calls
    assert len(await _assistant_messages(bounded, thread_id)) == 1


async def test_a_run_whose_reservation_is_already_closed_is_not_run_unpaid(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """Nothing is left to charge the work to, so doing it would be unpaid work."""
    await _student(api, identity, subscribe)
    run_id, _ = await _started(api)
    reservation_id = (await _run(bounded, run_id)).reservation_id
    async with bounded.database.session() as session:
        entry = (
            await session.execute(
                select(CreditLedgerEntry).where(CreditLedgerEntry.reservation_id == reservation_id)
            )
        ).scalar_one()
        entry.status = LedgerStatus.RELEASED

    await jobs.run_deep_research(_ctx(bounded), str(run_id))

    assert provider.requests == []
    assert (await _run(bounded, run_id)).status is DeepResearchStatus.FAILED


async def test_an_overage_funded_run_refunds_to_the_overage_it_came_from(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
    redis: RedisConnection,
) -> None:
    """The regression: the job rebuilt its reservation with `from_overage=False`, so the
    unused part of a run paid for with purchased credits was refunded into the rolling
    window — a purchase silently converted into an allowance (`ledger.Reservation`).

    Both windows are empty and the student holds purchased credits, so the reservation is
    drawn from overage; after settlement the windows are still empty and the difference is
    back in the overage balance.
    """
    user_id = await _student(api, identity, subscribe)
    now = datetime.now(UTC)
    purchased = Decimal("1000")
    async with bounded.database.session() as session:
        await bounded.credits.usage(session, (await _subscription(bounded, user_id)), now)
        buckets = (
            (await session.execute(select(CreditBucket).where(CreditBucket.user_id == user_id)))
            .scalars()
            .all()
        )
        for bucket in buckets:
            bucket.balance = Decimal(0)
            bucket.last_refill_at = now
        overage = (
            await session.execute(select(OverageBalance).where(OverageBalance.user_id == user_id))
        ).scalar_one()
        overage.balance = purchased
    await redis.client.delete(
        _bucket_key(user_id, Pool.GENERAL, Window.FIVE_HOURS),
        _bucket_key(user_id, Pool.GENERAL, Window.FIVE_DAYS),
        _overage_key(user_id),
    )
    run_id, _ = await _started(api)
    run = await _run(bounded, run_id)
    async with bounded.database.session() as session:
        entry = (
            await session.execute(
                select(CreditLedgerEntry).where(
                    CreditLedgerEntry.reservation_id == run.reservation_id
                )
            )
        ).scalar_one()
    assert entry.from_overage is True
    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN), answer("Found little."))

    await jobs.run_deep_research(_ctx(bounded), str(run_id))

    async with bounded.database.session() as session:
        entry = (
            await session.execute(
                select(CreditLedgerEntry).where(
                    CreditLedgerEntry.reservation_id == run.reservation_id
                )
            )
        ).scalar_one()
        usage = await bounded.credits.usage(
            session, await _subscription(bounded, user_id), datetime.now(UTC)
        )
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits is not None
    # §18.6's charge: exactly what the run's calls cost, below what it held.
    charged = entry.charged_credits
    assert charged < entry.held_credits
    # Everything not charged went back to what paid for it ...
    assert usage.overage_credits == purchased - charged
    # ... and none of it to the windows, which hold only what refilled meanwhile.
    assert usage.general.remaining_5h < Decimal(1)


async def _subscription(runtime: AgentRuntime, user_id: uuid.UUID) -> Subscription:
    from eulen.accounts.subscriptions import resolve

    async with runtime.database.session() as session:
        found = await resolve(session, user_id)
        session.expunge_all()
        return found


# ------------------------------------------------------------------------- Council ---


async def _council(api: httpx2.AsyncClient) -> uuid.UUID:
    response = await api.post(
        "/v1/council/sessions",
        json={"question": "Is dark matter a particle?"},
        headers=bearer(TOKEN),
    )
    assert response.status_code == 200, response.text
    return uuid.UUID(response.json()["id"])


async def _takes(runtime: AgentRuntime, session_id: uuid.UUID) -> list[CouncilTake]:
    async with runtime.database.session() as session:
        found = await session.execute(
            select(CouncilTake).where(CouncilTake.session_id == session_id)
        )
        return list(found.scalars().all())


async def test_council_takes_review_the_others_and_synthesises_in_one_voice(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    user_id = await _student(api, identity, subscribe)
    session_id = await _council(api)
    count = bounded.settings.council_panelist_count
    provider.say(Purpose.COUNCIL_TAKE.value, *(answer(f"take number {i}") for i in range(count)))
    provider.say(Purpose.COUNCIL_REVIEW.value, answer("a review"))
    provider.say(Purpose.COUNCIL_SYNTHESIS.value, answer("The considered answer."))

    assert await jobs.run_council(_ctx(bounded), str(session_id)) == "done"

    takes = provider.bodies(Purpose.COUNCIL_TAKE.value)
    assert len(takes) == count
    # §32.32: panelists differ by a trailing role message, never by system prompt — every
    # take replays one identical prefix, which is what lets the provider cache it.
    prefixes = {json.dumps(body["messages"][:-1], sort_keys=True) for body in takes}
    assert len(prefixes) == 1
    assert len({body["messages"][-1]["content"] for body in takes}) == min(
        count, len(council.PANELIST_ROLES)
    )

    # §13.2 step 3: each review lists every take but the reviewer's own.
    reviews = provider.bodies(Purpose.COUNCIL_REVIEW.value)
    listed = [
        {
            f"take number {i}"
            for i in range(count)
            if f"take number {i}" in body["messages"][-1]["content"]
        }
        for body in reviews
    ]
    assert all(len(seen) == count - 1 for seen in listed)
    omitted = [({f"take number {i}" for i in range(count)} - seen).pop() for seen in listed]
    assert sorted(omitted) == sorted(f"take number {i}" for i in range(count))

    stored = await _takes(bounded, session_id)
    assert sorted(take.stage.value for take in stored) == sorted(
        [CouncilStage.TAKE.value] * count
        + [CouncilStage.REVIEW.value] * count
        + [CouncilStage.SYNTHESIS.value]
    )
    [synthesis] = [take for take in stored if take.stage is CouncilStage.SYNTHESIS]
    assert synthesis.content == "The considered answer."
    assert synthesis.agent_role is None

    read = await api.get(f"/v1/council/sessions/{session_id}", headers=bearer(TOKEN))
    assert read.json()["status"] == CouncilStatus.COMPLETED.value
    assert len(read.json()["takes"]) == 2 * count + 1

    async with bounded.database.session() as session:
        council_row = await session.get(CouncilSession, session_id)
        assert council_row is not None
        notified = (
            (await session.execute(select(Notification).where(Notification.user_id == user_id)))
            .scalars()
            .all()
        )
    assert [row.category for row in notified] == [NotificationCategory.COUNCIL_READY]
    assert await _ledger_status(bounded, council_row.reservation_id) is LedgerStatus.SETTLED


async def test_a_failed_review_fails_the_session_and_releases_its_hold(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    await _student(api, identity, subscribe)
    session_id = await _council(api)
    provider.fail(Purpose.COUNCIL_REVIEW.value)

    with pytest.raises(InferenceError):
        await jobs.run_council(_ctx(bounded), str(session_id))

    async with bounded.database.session() as session:
        row = await session.get(CouncilSession, session_id)
        assert row is not None
        assert row.status is CouncilStatus.FAILED
        assert row.finished_at is not None
        reservation_id = row.reservation_id
    assert await _ledger_status(bounded, reservation_id) is LedgerStatus.RELEASED
    stages = {take.stage for take in await _takes(bounded, session_id)}
    assert stages == {CouncilStage.TAKE}


async def test_a_council_synthesis_reads_back_with_its_diagrams_judged(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """§16.4.1 on Council's surface: a take's diagram blocks are judged as a chat answer's
    are, so a client draws a valid one and shows an invalid one as code."""
    await _student(api, identity, subscribe)
    session_id = await _council(api)
    count = bounded.settings.council_panelist_count
    synthesis = (
        "The evidence, side by side.\n\n"
        '```chart\n{"kind": "pie", "categories": ["particle", "modified gravity"], '
        '"series": [{"name": "support", "values": [3, 1]}]}\n```\n\n'
        "```mermaid\npie title unsupported\n```\n"
    )
    provider.say(Purpose.COUNCIL_TAKE.value, *(answer(f"take {i}") for i in range(count)))
    provider.say(Purpose.COUNCIL_REVIEW.value, answer("a review"))
    provider.say(Purpose.COUNCIL_SYNTHESIS.value, answer(synthesis))

    assert await jobs.run_council(_ctx(bounded), str(session_id)) == "done"

    read = (await api.get(f"/v1/council/sessions/{session_id}", headers=bearer(TOKEN))).json()
    (final,) = [take for take in read["takes"] if take["stage"] == CouncilStage.SYNTHESIS.value]
    chart, mermaid = final["diagrams"]
    assert (chart["format"], chart["status"]) == ("chart", "valid")
    assert chart["svg"].startswith("<svg")
    assert (mermaid["format"], mermaid["status"], mermaid["reason"]) == (
        "mermaid",
        "invalid",
        "unsupported_kind",
    )
    assert all(
        take["diagrams"] == []
        for take in read["takes"]
        if take["stage"] != CouncilStage.SYNTHESIS.value
    )


async def test_a_redelivered_council_job_does_nothing(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    await _student(api, identity, subscribe)
    session_id = await _council(api)
    await jobs.run_council(_ctx(bounded), str(session_id))
    calls = len(provider.requests)

    await jobs.run_council(_ctx(bounded), str(session_id))
    await jobs.run_council(_ctx(bounded), str(uuid.uuid4()))

    assert len(provider.requests) == calls


async def test_a_council_session_whose_reservation_is_closed_is_not_run_unpaid(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    await _student(api, identity, subscribe)
    session_id = await _council(api)
    async with bounded.database.session() as session:
        row = await session.get(CouncilSession, session_id)
        assert row is not None
        entry = (
            await session.execute(
                select(CreditLedgerEntry).where(
                    CreditLedgerEntry.reservation_id == row.reservation_id
                )
            )
        ).scalar_one()
        entry.status = LedgerStatus.RELEASED

    await jobs.run_council(_ctx(bounded), str(session_id))

    assert provider.requests == []
    async with bounded.database.session() as session:
        row = await session.get(CouncilSession, session_id)
        assert row is not None
        assert row.status is CouncilStatus.FAILED


# ---------------------------------------------------------------------- resumption ---
#
# §12.3's "durable, resumable", and founder decision 2026-10-13: a run redelivered after a
# crash continues from its checkpoint rather than starting over, making no call it had already
# made and delivering, and charging for, nothing twice.


@pytest.fixture
def never_saturates(api_app: FastAPI, provider: Provider, queue: RecordingQueue) -> AgentRuntime:
    """A runtime whose stop signal never crosses — so every batch ceiling binds, and a resume
    is exercised rather than a run that stopped on its own at batch one."""
    runtime = install(api_app, provider, queue=queue)
    settings = runtime.settings.model_copy(
        update={
            "deep_research_batch_ceiling": 2,
            "deep_research_stop_threshold": 1.0,
            "deep_research_stop_threshold_ar": 1.0,
        }
    )
    return install(api_app, provider, queue=queue, settings=settings)


async def test_a_run_resumes_from_its_checkpoint_without_repeating_completed_work(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    never_saturates: AgentRuntime,
    provider: Provider,
) -> None:
    runtime = never_saturates
    await _student(api, identity, subscribe)
    run_id, _ = await _started(api)
    # Attempt one: the plan and the first batch succeed; the second batch's first round fails.
    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN), tool_call("q1"), answer("note1"))
    provider.say(DEEP_RESEARCH_PLAN, unavailable())
    resumable = {jobs.CONTEXT_AGENT: runtime, "job_try": 1}

    with pytest.raises(InferenceError):
        await jobs.run_deep_research(resumable, str(run_id))

    run = await _run(runtime, run_id)
    assert run.status is DeepResearchStatus.RUNNING
    assert run.checkpoint is not None
    assert run.batches_completed == 1
    first_attempt_calls = len(provider.bodies(DEEP_RESEARCH_PLAN))
    assert first_attempt_calls == 4

    # Attempt two: resume. The plan is not re-asked and batch one is not re-run — only batch
    # two, and the report.
    provider.answers[DEEP_RESEARCH_PLAN] = [tool_call("q2"), answer("note2")]
    provider.say(DEEP_RESEARCH_SYNTHESIS, answer("The report."))
    assert await jobs.run_deep_research(resumable, str(run_id)) == "done"

    run = await _run(runtime, run_id)
    assert run.status is DeepResearchStatus.COMPLETED
    assert run.checkpoint is None
    assert run.batches_completed == 2
    # The planning instruction was asked exactly once across both attempts, and the resumed
    # attempt made only batch two's two calls.
    plan_bodies = provider.bodies(DEEP_RESEARCH_PLAN)
    # `ensure_ascii=False`: the instruction carries an em dash, which the default escaping would
    # turn into `\u2014` and hide from a substring match.
    assert (
        sum(
            deep_research.PLANNING_INSTRUCTION in json.dumps(b, ensure_ascii=False)
            for b in plan_bodies
        )
        == 1
    )
    assert len(plan_bodies) == first_attempt_calls + 2
    assert await _ledger_status(runtime, run.reservation_id) is LedgerStatus.SETTLED


@pytest.mark.parametrize("status", ["completed", "failed"])
async def test_an_allowance_is_consumed_only_by_a_run_the_student_received(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
    status: str,
) -> None:
    """**Mach's single slot survives an Eulen-side failure** (founder, 2026-10-13): a run the
    student never received a report from does not spend it, while a run that did — or that the
    student cancelled — does. Mach is the tier whose allowance is a number, so it is the one
    this is about."""
    user_id = await signed_in(api, identity, TOKEN)
    await subscribe(user_id, Tier.MACH)
    thread_id = await open_thread(api, TOKEN)

    first = await api.post(
        f"/v1/threads/{thread_id}/deep-research",
        json={"query": "How does mitosis separate chromosomes?", "confirmed": True},
        headers=bearer(TOKEN),
    )
    assert first.status_code == 200, first.text
    run_id = uuid.UUID(first.json()["id"])
    if status == "failed":
        provider.fail(DEEP_RESEARCH_SYNTHESIS)
        with pytest.raises(InferenceError):
            await jobs.run_deep_research(_ctx(bounded), str(run_id))
    else:
        provider.say(DEEP_RESEARCH_PLAN, answer(PLAN), answer("found nothing"))
        provider.say(DEEP_RESEARCH_SYNTHESIS, answer("A report."))
        assert await jobs.run_deep_research(_ctx(bounded), str(run_id)) == "done"

    expected = DeepResearchStatus.FAILED if status == "failed" else DeepResearchStatus.COMPLETED
    assert (await _run(bounded, run_id)).status is expected

    second = await api.post(
        f"/v1/threads/{thread_id}/deep-research",
        json={"query": "And meiosis?", "confirmed": True},
        headers=bearer(TOKEN),
    )
    # A failed run gave the slot back; a completed one used it.
    assert (second.status_code == 200) is (status == "failed"), second.text


# ------------------------------------------------------------ Council thread context ---


async def test_a_council_session_grounds_its_question_in_the_threads_conversation(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """§13.2 with founder decision 2026-10-13: a session may be asked in the context of a
    conversation, and its recent messages travel with the question — region C and nothing else,
    so no memory, no profile, no personal material a shared thread would not already have shown."""
    user_id = await _student(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    async with bounded.database.session() as session:
        thread = await session.get(Thread, thread_id)
        assert thread is not None
        await chat_service.append(
            session,
            thread,
            role=MessageRole.USER,
            content="Earlier: is dark energy the same as the cosmological constant?",
            parent=None,
            author=user_id,
        )
    started = await api.post(
        "/v1/council/sessions",
        json={
            "question": "What follows for the expansion of the universe?",
            "thread_id": str(thread_id),
        },
        headers=bearer(TOKEN),
    )
    assert started.status_code == 200, started.text
    session_id = uuid.UUID(started.json()["id"])

    count = bounded.settings.council_panelist_count
    provider.say(Purpose.COUNCIL_TAKE.value, *(answer(f"take {i}") for i in range(count)))
    provider.say(Purpose.COUNCIL_REVIEW.value, answer("a review"))
    provider.say(Purpose.COUNCIL_SYNTHESIS.value, answer("The considered answer."))

    assert await jobs.run_council(_ctx(bounded), str(session_id)) == "done"

    takes = provider.bodies(Purpose.COUNCIL_TAKE.value)
    assert takes
    for take in takes:
        rendered = json.dumps(take["messages"], ensure_ascii=False)
        assert "cosmological constant" in rendered
        # Nothing private: the context is the thread's words, not an internal identifier.
        assert str(user_id) not in rendered


# ------------------------------------------------------- immutable reasoning & report ---
#
# Founder decision 2026-10-13: the reason a run or session was admitted at is the reason it is
# served at — a dial moved between the request and the worker must not make it serve an intensity
# its hold does not cover — and the report itself is crash-safe and delivered exactly once.


async def test_a_run_serves_the_dial_its_hold_was_taken_at(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """A dial raised between the request and the run does not reach the run: its plan call carries
    the effort of the dial the opening hold was computed at, so the calls it makes are the calls
    that hold covers (founder, 2026-10-13)."""
    user_id = await _student(api, identity, subscribe)
    async with bounded.database.session() as session:
        user = await session.get(User, user_id)
        assert user is not None
        user.reasoning_default = ReasoningTemperature.LOW
    run_id, _ = await _started(api)
    async with bounded.database.session() as session:
        user = await session.get(User, user_id)
        assert user is not None
        user.reasoning_default = ReasoningTemperature.HIGH

    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN), answer("done"))
    provider.say(DEEP_RESEARCH_SYNTHESIS, answer("The report."))
    assert await jobs.run_deep_research(_ctx(bounded), str(run_id)) == "done"

    low = effort_for(Purpose.DEEP_RESEARCH_PLAN, ReasoningTemperature.LOW).value
    plan_bodies = provider.bodies(DEEP_RESEARCH_PLAN)
    assert plan_bodies  # the planning call and at least one batch
    assert all(body["reasoning_effort"] == low for body in plan_bodies)
    run = await _run(bounded, run_id)
    assert run.reasoning_temperature == ReasoningTemperature.LOW.value


async def test_a_council_session_serves_the_dial_its_hold_was_taken_at(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """Council's own half of the same rule, on its own dial (§13.4)."""
    user_id = await _student(api, identity, subscribe)
    async with bounded.database.session() as session:
        user = await session.get(User, user_id)
        assert user is not None
        user.council_reasoning_default = ReasoningTemperature.LOW
    session_id = await _council(api)
    async with bounded.database.session() as session:
        user = await session.get(User, user_id)
        assert user is not None
        user.council_reasoning_default = ReasoningTemperature.HIGH

    count = bounded.settings.council_panelist_count
    provider.say(Purpose.COUNCIL_TAKE.value, *(answer(f"take {i}") for i in range(count)))
    provider.say(Purpose.COUNCIL_REVIEW.value, answer("a review"))
    provider.say(Purpose.COUNCIL_SYNTHESIS.value, answer("The considered answer."))
    assert await jobs.run_council(_ctx(bounded), str(session_id)) == "done"

    low = effort_for(Purpose.COUNCIL_TAKE, ReasoningTemperature.LOW).value
    takes = provider.bodies(Purpose.COUNCIL_TAKE.value)
    assert takes
    assert all(take["reasoning_effort"] == low for take in takes)
    async with bounded.database.session() as session:
        row = await session.get(CouncilSession, session_id)
        assert row is not None
        assert row.reasoning_temperature == ReasoningTemperature.LOW.value


async def test_a_report_written_before_a_crash_is_delivered_without_a_second_call(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    never_saturates: AgentRuntime,
    provider: Provider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The report is crash-safe too (founder, 2026-10-13).

    A crash between the synthesis call and the delivery reuses the text the checkpoint kept —
    making no second synthesis call — and delivers it once, because the message and the run's
    `message_id` are written together."""
    runtime = never_saturates
    await _student(api, identity, subscribe)
    chunk_id = await _corpus(runtime)
    run_id, thread_id = await _started(api)
    provider.say(
        DEEP_RESEARCH_PLAN,
        answer(PLAN),
        tool_call("mitosis chromosomes nuclei"),
        answer("Found the passage."),
        tool_call("nuclei"),
        answer("Nothing more."),
    )
    report = 'Mitosis "separates the chromosomes" [1].'
    provider.say(DEEP_RESEARCH_SYNTHESIS, answer(report))

    real = chat_service.deliver
    deliveries = {"count": 0}

    async def flaky(
        session: Any, target: uuid.UUID, *, author: Any, content: Any, title: Any
    ) -> Any:
        deliveries["count"] += 1
        if deliveries["count"] == 1:
            raise ConnectionError("the thread write failed")
        return await real(session, target, author=author, content=content, title=title)

    monkeypatch.setattr(chat_service, "deliver", flaky)
    resumable = {jobs.CONTEXT_AGENT: runtime, "job_try": 1}

    with pytest.raises(ConnectionError):
        await jobs.run_deep_research(resumable, str(run_id))

    run = await _run(runtime, run_id)
    assert run.status is DeepResearchStatus.RUNNING
    assert run.message_id is None
    assert run.checkpoint is not None
    assert run.checkpoint["report"] == report
    assert run.checkpoint["report_done"] is True
    synthesis_calls = len(provider.bodies(DEEP_RESEARCH_SYNTHESIS))
    assert synthesis_calls == 1

    # Resume: the checkpoint's report is delivered, and the synthesis is not called again.
    assert await jobs.run_deep_research(resumable, str(run_id)) == "done"

    run = await _run(runtime, run_id)
    assert run.status is DeepResearchStatus.COMPLETED
    assert run.message_id is not None
    assert len(provider.bodies(DEEP_RESEARCH_SYNTHESIS)) == synthesis_calls
    [message] = await _assistant_messages(runtime, thread_id)
    assert message.content == report
    async with runtime.database.session() as session:
        stored = (await session.execute(select(MessageCitation))).scalars().all()
    assert [(row.chunk_id, row.quote) for row in stored] == [
        (chunk_id, "separates the chromosomes")
    ]
    assert await _ledger_status(runtime, run.reservation_id) is LedgerStatus.SETTLED


async def test_a_cancelled_run_is_not_overwritten_by_a_finishing_attempt(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
) -> None:
    """A cancel takes the run's row under the same lock the finishing attempt does, so the
    terminal state that happened first stands (founder, 2026-10-13): a run the student stopped
    is never rewritten to `completed`, the way it was when `_finish` wrote unconditionally."""
    await _student(api, identity, subscribe)
    run_id, _ = await _started(api)
    async with bounded.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        assert run is not None
        run.status = DeepResearchStatus.CANCELLED

    # The attempt that was still finishing would have marked it completed.
    await deep_research._finish(
        bounded.database,
        run_id=run_id,
        status=DeepResearchStatus.COMPLETED,
        stop_reason=DeepResearchStopReason.SATURATED,
        message_id=uuid.uuid4(),
    )

    assert (await _run(bounded, run_id)).status is DeepResearchStatus.CANCELLED


async def test_a_cancelled_run_is_settled_and_delivers_nothing(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """A run cancelled before its worker reached it is settled against the work it performed —
    none — and no report is written into the thread (§12.3)."""
    await _student(api, identity, subscribe)
    run_id, thread_id = await _started(api)
    async with bounded.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        assert run is not None
        run.status = DeepResearchStatus.CANCELLED

    await jobs.run_deep_research(_ctx(bounded), str(run_id))

    assert provider.requests == []
    assert await _assistant_messages(bounded, thread_id) == []
    run = await _run(bounded, run_id)
    assert run.status is DeepResearchStatus.CANCELLED
    assert await _ledger_status(bounded, run.reservation_id) is LedgerStatus.SETTLED


async def test_a_failed_council_session_raises_no_ready_notification(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """§26.3: a session that failed and was refunded never told the student it was ready.

    The notification was raised from a `finally`, so it fired on failures too — a claim about a
    session that did not complete. It now belongs where the session actually finished."""
    user_id = await _student(api, identity, subscribe)
    session_id = await _council(api)
    provider.fail(Purpose.COUNCIL_REVIEW.value)

    with pytest.raises(InferenceError):
        await jobs.run_council(_ctx(bounded), str(session_id))

    async with bounded.database.session() as session:
        notified = (
            (await session.execute(select(Notification).where(Notification.user_id == user_id)))
            .scalars()
            .all()
        )
    assert [row.category for row in notified] == []
    async with bounded.database.session() as session:
        row = await session.get(CouncilSession, session_id)
        assert row is not None
        assert row.status is CouncilStatus.FAILED


async def test_council_takes_are_ordered_by_position_within_a_stage(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """A stage's rows are ordered by their panelist position, which is what the reviews'
    "Take N" refers to (§13.2, founder 2026-10-13)."""
    await _student(api, identity, subscribe)
    session_id = await _council(api)
    count = bounded.settings.council_panelist_count
    provider.say(Purpose.COUNCIL_TAKE.value, *(answer(f"take {i}") for i in range(count)))
    provider.say(Purpose.COUNCIL_REVIEW.value, answer("a review"))
    provider.say(Purpose.COUNCIL_SYNTHESIS.value, answer("The considered answer."))

    assert await jobs.run_council(_ctx(bounded), str(session_id)) == "done"

    stored = await _takes(bounded, session_id)
    takes = [take for take in stored if take.stage is CouncilStage.TAKE]
    assert len(takes) == count
    assert sorted(take.position for take in takes if take.position is not None) == list(
        range(count)
    )
    # The API returns a stage in that order — the order the reviews' "Take N" refers to — not in
    # the arbitrary order a shared `created_at` leaves.
    by_position = sorted(takes, key=lambda take: take.position or 0)

    read = (await api.get(f"/v1/council/sessions/{session_id}", headers=bearer(TOKEN))).json()
    take_entries = [entry for entry in read["takes"] if entry["stage"] == CouncilStage.TAKE.value]
    assert [entry["content"] for entry in take_entries] == [take.content for take in by_position]


# ----------------------------------------------------- recovery, billing and stream ---


async def _entry(runtime: AgentRuntime, reservation_id: uuid.UUID | None) -> CreditLedgerEntry:
    assert reservation_id is not None
    async with runtime.database.session() as session:
        found = await session.execute(
            select(CreditLedgerEntry).where(CreditLedgerEntry.reservation_id == reservation_id)
        )
        entry = found.scalar_one()
        session.expunge(entry)
    return entry


async def test_a_settlement_a_crash_interrupted_is_finished_from_the_checkpoint(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run's calls live in its checkpoint, not the ledger, so the settlement a crash
    interrupted reads them from there.

    The redelivery of a run the report reached settles from `checkpoint.calls` — and it must,
    because a model call is priced only at settlement, so the ledger holds none of them. A list
    of bare `ModelCall`s where the ledger wants `Recorded` did nothing but raise, leaving the run
    delivered and never charged (founder, 2026-10-13)."""
    runtime = bounded
    await _student(api, identity, subscribe)
    run_id, _ = await _started(api)
    await _corpus(runtime)
    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN), answer("Mitosis is the thing."))
    provider.say(DEEP_RESEARCH_SYNTHESIS, answer('Mitosis "separates the chromosomes" [1].'))

    real = runtime.credits.settle
    attempts = {"count": 0}

    async def flaky(*args: Any, **kwargs: Any) -> Any:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise ConnectionError("the ledger write failed")
        return await real(*args, **kwargs)

    monkeypatch.setattr(runtime.credits, "settle", flaky)

    with pytest.raises(ConnectionError):
        await jobs.run_deep_research(_ctx(runtime), str(run_id))

    run = await _run(runtime, run_id)
    # The report was delivered and the run marked complete; only its charge is outstanding, and
    # the checkpoint is still there for the redelivery to read.
    assert run.status is DeepResearchStatus.COMPLETED
    assert run.message_id is not None
    assert run.checkpoint is not None
    assert await _ledger_status(runtime, run.reservation_id) is LedgerStatus.RESERVED

    # The redelivery finishes the settlement, from the checkpoint's recorded calls.
    await jobs.run_deep_research(_ctx(runtime), str(run_id))
    assert await _ledger_status(runtime, run.reservation_id) is LedgerStatus.SETTLED


async def test_a_failed_runs_calls_are_recorded_as_eulens(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """§20.5: a run that fails charges the student nothing, and what it spent is in the register.

    The calls are handed to the release because the ledger does not hold them yet — a release
    that named none of them refunded the hold and dropped the run's real cost out of the register
    entirely (founder, 2026-10-13)."""
    runtime = bounded
    await _student(api, identity, subscribe)
    run_id, _ = await _started(api)
    await _corpus(runtime)
    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN), answer("Mitosis is the thing."))
    provider.say(DEEP_RESEARCH_SYNTHESIS, unavailable())

    with pytest.raises(InferenceError):
        await jobs.run_deep_research(_ctx(runtime), str(run_id))

    run = await _run(runtime, run_id)
    assert run.status is DeepResearchStatus.FAILED

    entry = await _entry(runtime, run.reservation_id)
    assert entry.status is LedgerStatus.RELEASED
    assert entry.charged_credits == 0
    assert entry.absorbed_usd is not None and entry.absorbed_usd > 0, (
        "the calls the run made are Eulen's, and in the register"
    )


async def test_a_run_is_followable_over_its_own_stream(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """§12.3's progress reaches a client through the run's own stream (founder, 2026-10-13).

    The batches it publishes, and the terminal event that ends the follow — before this route
    existed the events were written to a key nothing read, so progress was pollable only."""
    runtime = bounded
    await _student(api, identity, subscribe)
    run_id, _ = await _started(api)
    await _corpus(runtime)
    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN), answer("Mitosis is the thing."))
    provider.say(DEEP_RESEARCH_SYNTHESIS, answer('Mitosis "separates the chromosomes" [1].'))
    assert await jobs.run_deep_research(_ctx(runtime), str(run_id)) == "done"

    response = await api.get(f"/v1/deep-research/{run_id}/events", headers=bearer(TOKEN))

    assert response.status_code == 200
    kinds = [
        line[len("event: ") :] for line in response.text.splitlines() if line.startswith("event: ")
    ]
    assert "research_progress" in kinds, "the batch progress the run published"
    assert kinds[-1] == "done", "and the terminal event, which ends the follow"


async def test_cancelling_a_queued_session_releases_it_and_publishes_cancelled(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
) -> None:
    """§13.2, founder 2026-10-13: a session cancelled before its job started is released here,
    because nothing else will settle it, and the stream says so rather than going quiet."""
    runtime = bounded
    await _student(api, identity, subscribe)
    session_id = await _council(api)

    response = await api.post(f"/v1/council/sessions/{session_id}/cancel", headers=bearer(TOKEN))

    assert response.status_code == 200
    assert response.json()["status"] == CouncilStatus.CANCELLED.value
    async with runtime.database.session() as session:
        found = await session.get(CouncilSession, session_id)
        assert found is not None
        assert found.status is CouncilStatus.CANCELLED
        reservation_id = found.reservation_id
    assert await _ledger_status(runtime, reservation_id) is LedgerStatus.RELEASED

    events = await runtime.stream.replay(str(session_id), after=None)
    assert [event.kind.value for event in events][-1] == "cancelled"


async def test_a_cancelled_session_stops_at_a_boundary_and_pays_for_what_it_did(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """§13.2, founder 2026-10-13: a session cancelled while its takes are in flight stops before
    the reviews, delivers no answer, is charged for the takes it made, and never says it is
    ready."""
    runtime = bounded
    user_id = await _student(api, identity, subscribe)
    session_id = await _council(api)

    async def cancel() -> None:
        async with runtime.database.session() as session:
            row = await session.get(CouncilSession, session_id)
            assert row is not None
            row.status = CouncilStatus.CANCELLED

    provider.before(Purpose.COUNCIL_TAKE.value, cancel)
    provider.say(
        Purpose.COUNCIL_TAKE.value,
        *(answer(f"take {index}") for index in range(bounded.settings.council_panelist_count)),
    )
    provider.say(Purpose.COUNCIL_REVIEW.value, answer("a review"))
    provider.say(Purpose.COUNCIL_SYNTHESIS.value, answer("The considered answer."))

    assert await jobs.run_council(_ctx(runtime), str(session_id)) == "done"

    async with runtime.database.session() as session:
        found = await session.get(CouncilSession, session_id)
        assert found is not None
        assert found.status is CouncilStatus.CANCELLED
        reservation_id = found.reservation_id
    # The take stage ran; the review and synthesis stages did not.
    assert provider.bodies(Purpose.COUNCIL_REVIEW.value) == []
    assert provider.bodies(Purpose.COUNCIL_SYNTHESIS.value) == []
    assert await _ledger_status(runtime, reservation_id) is LedgerStatus.SETTLED
    async with runtime.database.session() as session:
        notifications = (
            (await session.execute(select(Notification).where(Notification.user_id == user_id)))
            .scalars()
            .all()
        )
    assert list(notifications) == [], "a cancelled session is not 'ready'"
    events = await runtime.stream.replay(str(session_id), after=None)
    assert [event.kind.value for event in events][-1] == "cancelled"
