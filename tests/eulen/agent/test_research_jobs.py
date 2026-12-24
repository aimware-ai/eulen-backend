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

import asyncio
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
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.agent import council, jobs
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
from eulen.chat.streaming import TERMINAL, Event, EventKind, GenerationStream, ThreadActivity
from eulen.data.redis import RedisConnection
from eulen.inference.client import InferenceError
from eulen.knowledge import citations, corpus
from eulen.knowledge.models import DocumentKind
from eulen.services.models import Notification, NotificationCategory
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
from tests.eulen.chat.conftest import recorded

Subscribe = Callable[..., Awaitable[Subscription]]

TOKEN = "researcher"

PASSAGE = (
    "Mitosis is the process by which a eukaryotic cell separates the chromosomes in its "
    "nucleus into two identical sets in two nuclei."
)

PLAN = json.dumps({"angles": ["what mitosis separates", "how the nuclei form"]})

DEEP_RESEARCH_PLAN = Purpose.DEEP_RESEARCH_PLAN.value
DEEP_RESEARCH_ROUND = Purpose.DEEP_RESEARCH_ROUND.value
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


def _ctx(runtime: AgentRuntime, *, attempt: int | None = None) -> dict[str, Any]:
    """Exactly what `eulen/worker.py` puts in a job's context for this package.

    `attempt` is which try of the job this is (ARQ's `job_try`); by default the last one, the
    attempt on which a failure ends the run rather than being retried."""
    return {jobs.CONTEXT_AGENT: runtime, "job_try": attempt or runtime.max_tries}


async def _student(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, subscribe: Subscribe
) -> uuid.UUID:
    user_id = await signed_in(api, identity, TOKEN)
    await subscribe(user_id, Tier.MAX)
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
    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN))
    provider.say(
        DEEP_RESEARCH_ROUND,
        tool_call("mitosis chromosomes nuclei"),
        answer("Found a textbook passage on mitosis; the nuclei part is thin."),
    )
    provider.say(DEEP_RESEARCH_SYNTHESIS, answer('Mitosis "separates the chromosomes" [1].'))

    assert await jobs.run_deep_research(_ctx(bounded), str(run_id)) == "completed"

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
    first_batch = provider.bodies(DEEP_RESEARCH_ROUND)[0]
    # The search, and the skill loader every round offers whatever is active (§15.6).
    assert [tool["function"]["name"] for tool in first_batch["tools"]] == ["search", "load_skill"]

    [message] = await _assistant_messages(bounded, thread_id)
    assert message.id == run.message_id
    assert message.content == 'Mitosis "separates the chromosomes" [1].'
    async with bounded.database.session() as session:
        stored = (await session.execute(select(MessageCitation))).scalars().all()
    assert [(row.chunk_id, row.quote, row.verified) for row in stored] == [
        (chunk_id, "separates the chromosomes", True)
    ]
    assert await _ledger_status(bounded, run.reservation_id) is LedgerStatus.SETTLED


async def test_a_reports_citations_are_stored_in_the_order_its_markers_appear(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """A report's sources are in the order the report stated them.

    Both spans quote the one passage, so both verify; every row of one report is written in
    one transaction, so `created_at` is identical across them and cannot say which marker
    came first. `ordinal` is what the sources list and an export read.
    """
    await _student(api, identity, subscribe)
    await _corpus(bounded)
    run_id, _thread_id = await _started(api)
    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN))
    provider.say(
        DEEP_RESEARCH_ROUND,
        tool_call("mitosis chromosomes nuclei"),
        answer("Found a textbook passage on mitosis; the nuclei part is thin."),
    )
    provider.say(
        DEEP_RESEARCH_SYNTHESIS,
        answer('Mitosis "separates the chromosomes" [1] and "identical sets" [1].'),
    )

    assert await jobs.run_deep_research(_ctx(bounded), str(run_id)) == "completed"

    async with bounded.database.session() as session:
        stored = list(
            (await session.execute(select(MessageCitation).order_by(MessageCitation.ordinal)))
            .scalars()
            .all()
        )
    assert [(row.quote, row.ordinal) for row in stored] == [
        ("separates the chromosomes", 0),
        ("identical sets", 1),
    ]


async def test_a_reports_reference_list_keeps_only_the_labels_it_can_prove(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """The report passes its material to the label rule as a turn does (§32.112): the entry for
    the passage it quoted keeps its number, the entry for one it never quoted does not."""
    await _student(api, identity, subscribe)
    await _corpus(bounded)
    run_id, thread_id = await _started(api)
    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN))
    provider.say(
        DEEP_RESEARCH_ROUND,
        tool_call("mitosis chromosomes nuclei"),
        answer("Found a textbook passage on mitosis; the nuclei part is thin."),
    )
    provider.say(
        DEEP_RESEARCH_SYNTHESIS,
        answer(
            'Mitosis "separates the chromosomes" [1].\n\nReferences\n'
            "[1] Introduction to Cell Biology.\n[2] A book it never quoted."
        ),
    )

    assert await jobs.run_deep_research(_ctx(bounded), str(run_id)) == "completed"

    [message] = await _assistant_messages(bounded, thread_id)
    assert message.content == (
        'Mitosis "separates the chromosomes" [1].\n\nReferences\n'
        "[1] Introduction to Cell Biology.\n A book it never quoted."
    )


async def _first_events(
    runtime: AgentRuntime, key: str, stop: Callable[[Event], bool], *, after: str | None = None
) -> list[Event]:
    """What a client following `key` from the start, or past `after`, is sent, up to and including
    the first event `stop` accepts -- read through the same `StreamHub` the SSE routes follow
    with."""
    assert runtime.hub is not None
    seen: list[Event] = []
    events = runtime.hub.follow(key, after=after)
    try:
        async with asyncio.timeout(10):
            async for event in events:
                if event is None:
                    continue
                seen.append(event)
                if stop(event):
                    break
    finally:
        await events.aclose()
    return seen


async def test_a_runs_progress_reaches_its_own_stream_and_the_threads_activity_channel(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """The audit's finding: `research_progress` was defined and never published to anything a
    client follows. Over the real Redis streams: each finished round is on the run's own stream,
    resumable, and on the thread's activity channel -- where everyone who shares the thread is
    already listening -- and the run's ending closes the first."""
    await _student(api, identity, subscribe)
    await _corpus(bounded)
    run_id, thread_id = await _started(api)
    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN))
    provider.say(
        DEEP_RESEARCH_ROUND,
        tool_call("mitosis chromosomes nuclei"),
        answer("Found a textbook passage on mitosis; the nuclei part is thin."),
    )
    provider.say(DEEP_RESEARCH_SYNTHESIS, answer('Mitosis "separates the chromosomes" [1].'))

    assert await jobs.run_deep_research(_ctx(bounded), str(run_id)) == "completed"

    own = await _first_events(
        bounded, GenerationStream.key(str(run_id)), lambda event: event.kind in TERMINAL
    )
    assert [event.kind for event in own][-1] is EventKind.DONE
    progress = [event for event in own if event.kind is EventKind.RESEARCH_PROGRESS]
    assert progress and all(event.data["run_id"] == str(run_id) for event in progress)
    assert [event.data["batches_completed"] for event in progress] == sorted(
        event.data["batches_completed"] for event in progress
    )
    # Resumable: a client that saw the first event is sent the rest and not the first again.
    assert own[0].id is not None
    resumed = await _first_events(
        bounded,
        GenerationStream.key(str(run_id)),
        lambda event: event.kind in TERMINAL,
        after=own[0].id,
    )
    assert resumed == own[1:]

    activity = await _first_events(
        bounded,
        ThreadActivity.key(str(thread_id)),
        lambda event: event.data.get("status") == "completed",
    )
    # The channel is the thread's, so it also carries whatever else the thread does; the run's
    # own events are the progress ones, and the last says how it ended.
    mine = [event for event in activity if event.kind is EventKind.RESEARCH_PROGRESS]
    assert mine and all(event.data["run_id"] == str(run_id) for event in mine)
    assert [event.data["status"] for event in mine][-1] == "completed"
    assert mine[-1].data["message_id"] is not None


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
    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN))
    provider.say(DEEP_RESEARCH_ROUND, answer("Nothing much turned up."))
    provider.say(
        DEEP_RESEARCH_SYNTHESIS,
        answer('It "was discovered in 1742 by nobody" [1].'),
        answer('It "was still discovered by nobody" [1].'),
    )

    await jobs.run_deep_research(_ctx(bounded), str(run_id))

    _, corrective = provider.bodies(DEEP_RESEARCH_SYNTHESIS)
    # The corrective request replays the rejected report and asks for it to be fixed.
    assert corrective["messages"][-2]["content"] == 'It "was discovered in 1742 by nobody" [1].'
    # It names the failed quotation and why (nothing was gathered, so there is no passage 1),
    # so the retry can drop or fix that one.
    assert corrective["messages"][-1]["content"] == citations.corrective(
        [
            citations.Citation(
                "was discovered in 1742 by nobody",
                1,
                None,
                (0, 0),
                verdict=citations.Verdict.UNKNOWN_PASSAGE,
            )
        ]
    )
    assert corrective["messages"][-1]["content"].endswith(
        '- "was discovered in 1742 by nobody" [1]: there is no passage 1.'
    )
    # The second violation is published with its attribution stripped — the words stay,
    # the reference to a passage that does not say them goes.
    [message] = await _assistant_messages(bounded, thread_id)
    assert message.content == 'It "was still discovered by nobody".'
    assert citations.extract(message.content) == ()
    async with bounded.database.session() as session:
        assert (await session.execute(select(MessageCitation))).scalars().all() == []
    assert (await _run(bounded, run_id)).status is DeepResearchStatus.COMPLETED


async def test_a_fabricated_quote_in_a_page_range_never_reaches_a_report(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """The same fail-closed rule on the report path: a page range is parsed, the quotation is
    checked against the passage and its page span, and the corrected report is what is
    published."""
    await _student(api, identity, subscribe)
    await _corpus(bounded)
    run_id, thread_id = await _started(api)
    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN))
    provider.say(
        DEEP_RESEARCH_ROUND,
        tool_call("mitosis chromosomes nuclei"),
        answer("Found a textbook passage on mitosis."),
    )
    provider.say(
        DEEP_RESEARCH_SYNTHESIS,
        answer('Mitosis "takes exactly four hours" [1, pp. 41–42].'),
        answer('Mitosis "separates the chromosomes" [1, p. 41].'),
    )

    await jobs.run_deep_research(_ctx(bounded), str(run_id))

    [message] = await _assistant_messages(bounded, thread_id)
    assert "four hours" not in message.content
    assert "pp. 41–42" not in message.content
    assert "separates the chromosomes" in message.content


async def test_a_marker_a_report_cannot_read_is_corrected_before_publication(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """An unreadable numeric marker is a violation on the report path too, so it is
    corrected once rather than published as prose."""
    await _student(api, identity, subscribe)
    await _corpus(bounded)
    run_id, thread_id = await _started(api)
    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN))
    provider.say(
        DEEP_RESEARCH_ROUND,
        tool_call("mitosis chromosomes nuclei"),
        answer("Found a textbook passage on mitosis."),
    )
    provider.say(
        DEEP_RESEARCH_SYNTHESIS,
        answer('Mitosis "separates the chromosomes" [1, ch. 3].'),
        answer('Mitosis "separates the chromosomes" [1, p. 41].'),
    )

    await jobs.run_deep_research(_ctx(bounded), str(run_id))

    [message] = await _assistant_messages(bounded, thread_id)
    assert "ch. 3" not in message.content
    assert "separates the chromosomes" in message.content


async def test_a_report_released_uncited_shows_no_source_even_for_a_span_that_verified(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """One span verifies and one never does, twice: the report is published uncited, so the
    span that verified must not survive as a verified citation the thread would render. The
    one that failed is kept, unverified, for §25.3's failure rate."""
    await _student(api, identity, subscribe)
    chunk_id = await _corpus(bounded)
    run_id, thread_id = await _started(api)
    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN))
    provider.say(
        DEEP_RESEARCH_ROUND,
        tool_call("mitosis chromosomes nuclei"),
        answer("Found a textbook passage on mitosis."),
    )
    report = 'Mitosis "separates the chromosomes" [1] and "takes four hours" [1].'
    provider.say(DEEP_RESEARCH_SYNTHESIS, answer(report), answer(report))

    assert await jobs.run_deep_research(_ctx(bounded), str(run_id)) == "completed"

    [message] = await _assistant_messages(bounded, thread_id)
    assert message.content == 'Mitosis "separates the chromosomes" and "takes four hours".'
    async with bounded.database.session() as session:
        stored = (await session.execute(select(MessageCitation))).scalars().all()
    assert [(row.chunk_id, row.quote, row.verified) for row in stored] == [
        (chunk_id, "takes four hours", False)
    ]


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
        # A worker holds the run, so the request is recorded and the worker closes the run.
        assert response.json()["status"] == DeepResearchStatus.RUNNING.value
        assert response.json()["cancel_requested"] is True

    provider.before(DEEP_RESEARCH_PLAN, cancel)
    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN))

    await jobs.run_deep_research(_ctx(bounded), str(run_id))

    run = await _run(bounded, run_id)
    assert run.status is DeepResearchStatus.CANCELLED
    assert run.stop_reason is DeepResearchStopReason.CANCELLED
    assert run.message_id is None
    assert len(provider.bodies(DEEP_RESEARCH_PLAN)) == 1
    assert provider.bodies(DEEP_RESEARCH_ROUND) == []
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
    provider.say(DEEP_RESEARCH_PLAN, unavailable())
    provider.say(DEEP_RESEARCH_ROUND, answer("A first look."))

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
    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN))
    provider.say(DEEP_RESEARCH_ROUND, answer("Found little."))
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
    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN))
    provider.say(DEEP_RESEARCH_ROUND, answer("Found little."))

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
    thread_id = await open_thread(api, TOKEN)
    response = await api.post(
        f"/v1/threads/{thread_id}/council",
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

    assert await jobs.run_council(_ctx(bounded), str(session_id)) == "completed"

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
    # §26.3's disclosure rule on a session's surface: a take or review names its panelist by
    # a short label, never by the role prompt itself.
    panel = [take for take in stored if take.stage is not CouncilStage.SYNTHESIS]
    assert {take.agent_role for take in panel} <= set(council.PANELIST_LABELS)
    assert not any(take.agent_role in council.PANELIST_ROLES for take in panel)

    read = await api.get(f"/v1/council/sessions/{session_id}", headers=bearer(TOKEN))
    assert read.json()["status"] == CouncilStatus.COMPLETED.value
    rows = read.json()["takes"]
    assert len(rows) == 2 * count + 1
    # §13.2's stable order, returned rather than only ordered by: `position` is what a review's
    # "Take N" refers to, so a client resolves that reference from the row carrying it instead of
    # from where the row happens to sit in the list.
    assert [(row["stage"], row["position"]) for row in rows] == (
        [(CouncilStage.TAKE.value, index) for index in range(count)]
        + [(CouncilStage.REVIEW.value, index) for index in range(count)]
        + [(CouncilStage.SYNTHESIS.value, 0)]
    )

    # The answer is a message in the thread it was asked in, named on the session; nothing rides
    # the student's own channel any more (the trail replaced `council_stage`).
    assert read.json()["message_id"] is not None
    assert [
        event
        for event in await recorded(bounded.notifications, str(user_id))
        if event.kind is not EventKind.NOTIFICATION
    ] == []

    async with bounded.database.session() as session:
        council_row = await session.get(CouncilSession, session_id)
        assert council_row is not None
        notified = (
            (await session.execute(select(Notification).where(Notification.user_id == user_id)))
            .scalars()
            .all()
        )
    assert [row.category for row in notified] == [NotificationCategory.COUNCIL_READY]
    # "Your session is ready" leads into the thread it was asked in, to the answer there.
    [notice] = (await api.get("/v1/notifications", headers=bearer(TOKEN))).json()
    assert notice["category"] == "council_ready"
    assert notice["payload"]["message_id"] == read.json()["message_id"]
    assert notice["thread_id"] == read.json()["thread_id"] == str(council_row.thread_id)
    thread = (await api.get(f"/v1/threads/{council_row.thread_id}", headers=bearer(TOKEN))).json()
    [delivered] = thread["messages"]
    assert delivered["id"] == notice["payload"]["message_id"]
    assert delivered["content"] == "The considered answer."
    assert delivered["report"] == "council"
    assert delivered["council_session_id"] == str(session_id)
    assert delivered["council_question"] == "Is dark matter a particle?"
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
    # A session with no answer delivers nothing and says nothing is ready.
    assert row.message_id is None
    assert await recorded(bounded.notifications, str(row.user_id)) == []


async def test_a_council_synthesis_reads_back_with_its_diagrams_judged(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """§16.4.1 on Council's surface: a take's diagram blocks are judged as a chat answer's
    are, so a client shows a valid one's pictures and an invalid one as code."""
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

    assert await jobs.run_council(_ctx(bounded), str(session_id)) == "completed"

    read = (await api.get(f"/v1/council/sessions/{session_id}", headers=bearer(TOKEN))).json()
    (final,) = [take for take in read["takes"] if take["stage"] == CouncilStage.SYNTHESIS.value]
    chart, mermaid = final["diagrams"]
    assert (chart["format"], chart["status"], chart["reason"]) == ("chart", "valid", None)
    assert set(chart) == {"ordinal", "format", "status", "reason"}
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


# ------------------------------------------- founder decisions of 2026-10-13, ported ---


@pytest.mark.parametrize("status", ["completed", "failed"])
async def test_an_allowance_is_consumed_only_by_a_run_the_student_received(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
    status: str,
) -> None:
    """**Plus's single slot survives an Eulen-side failure** (founder, 2026-10-13): a run the
    student never received a report from does not spend it, while a run that did — or that the
    student cancelled — does. Plus is the tier whose allowance is a number, so it is the one
    this is about."""
    user_id = await signed_in(api, identity, TOKEN)
    await subscribe(user_id, Tier.PLUS)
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
        provider.say(DEEP_RESEARCH_PLAN, answer(PLAN))
        provider.say(DEEP_RESEARCH_ROUND, answer("found nothing"))
        provider.say(DEEP_RESEARCH_SYNTHESIS, answer("A report."))
        assert await jobs.run_deep_research(_ctx(bounded), str(run_id)) == "completed"

    expected = DeepResearchStatus.FAILED if status == "failed" else DeepResearchStatus.COMPLETED
    assert (await _run(bounded, run_id)).status is expected

    second = await api.post(
        f"/v1/threads/{thread_id}/deep-research",
        json={"query": "And meiosis?", "confirmed": True},
        headers=bearer(TOKEN),
    )
    # A failed run gave the slot back; a completed one used it.
    assert (second.status_code == 200) is (status == "failed"), second.text


async def _said(
    runtime: AgentRuntime,
    thread_id: uuid.UUID,
    user_id: uuid.UUID,
    content: str,
    parent: Message | None,
) -> Message:
    """One student message appended to the thread's active path."""
    async with runtime.database.session() as session:
        thread = await session.get(Thread, thread_id)
        assert thread is not None
        if parent is not None:
            parent = await session.get(Message, parent.id)
        return await chat_service.append(
            session,
            thread,
            role=MessageRole.USER,
            content=content,
            parent=parent,
            author=user_id,
        )


async def test_a_council_session_grounds_its_question_in_the_threads_conversation(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """§13.2 with founder decision 2026-10-13: a session may be asked in the context of a
    conversation, and its recent messages travel with the question — region C and nothing else,
    so no memory, no profile, no personal material a shared thread would not already have shown.

    **What travels is what the thread said when the session was admitted**: the hold was sized
    against it, so a message posted while the session waits is not sent."""
    user_id = await _student(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    earlier = await _said(
        bounded,
        thread_id,
        user_id,
        "Earlier: is dark energy the same as the cosmological constant?",
        None,
    )
    started = await api.post(
        f"/v1/threads/{thread_id}/council",
        json={"question": "What follows for the expansion of the universe?"},
        headers=bearer(TOKEN),
    )
    assert started.status_code == 200, started.text
    session_id = uuid.UUID(started.json()["id"])
    await _said(bounded, thread_id, user_id, "Later: what about quintessence?", earlier)

    count = bounded.settings.council_panelist_count
    provider.say(Purpose.COUNCIL_TAKE.value, *(answer(f"take {i}") for i in range(count)))
    provider.say(Purpose.COUNCIL_REVIEW.value, answer("a review"))
    provider.say(Purpose.COUNCIL_SYNTHESIS.value, answer("The considered answer."))

    assert await jobs.run_council(_ctx(bounded), str(session_id)) == "completed"

    takes = provider.bodies(Purpose.COUNCIL_TAKE.value)
    assert takes
    for take in takes:
        rendered = json.dumps(take["messages"], ensure_ascii=False)
        assert "cosmological constant" in rendered
        assert "quintessence" not in rendered
        # Nothing private: the context is the thread's words, not an internal identifier.
        assert str(user_id) not in rendered


async def test_a_run_carries_the_conversation_it_was_admitted_with(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    bounded: AgentRuntime,
    provider: Provider,
) -> None:
    """§12.2 with founder decision 2026-10-13: a Deep Research run asked in a conversation plans
    from it — region C ahead of the question. It is read once, at admission, and kept on the
    run's checkpoint: a message posted while the run waits changes neither what it sends nor
    what its hold covers."""
    user_id = await _student(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    earlier = await _said(
        bounded, thread_id, user_id, "Earlier: we compared mitosis with binary fission.", None
    )
    started = await api.post(
        f"/v1/threads/{thread_id}/deep-research",
        json={"query": "How does mitosis separate chromosomes?", "confirmed": True},
        headers=bearer(TOKEN),
    )
    assert started.status_code == 200, started.text
    run_id = uuid.UUID(started.json()["id"])
    await _said(bounded, thread_id, user_id, "Later: and what about meiosis?", earlier)

    provider.say(DEEP_RESEARCH_PLAN, answer(PLAN))
    provider.say(DEEP_RESEARCH_ROUND, answer("found nothing"))
    provider.say(DEEP_RESEARCH_SYNTHESIS, answer("A report."))
    assert await jobs.run_deep_research(_ctx(bounded), str(run_id)) == "completed"

    planned = provider.bodies(DEEP_RESEARCH_PLAN)
    researched = provider.bodies(DEEP_RESEARCH_ROUND)
    assert planned
    assert researched
    for body in (*planned, *researched):
        rendered = json.dumps(body["messages"], ensure_ascii=False)
        assert "binary fission" in rendered
        assert "what about meiosis" not in rendered
