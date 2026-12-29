"""A Deep Research run's whole lifecycle — resumed, cancelled, settled once (F1, F5, F6 of the
agentic-boundary audit), against real Postgres and the doubles in `harness`.

The properties, each stated as what the audit found missing:

- **Nothing is lost when a run is interrupted.** A call is in the ledger when it completes; a
  round is a checkpoint; a restarted executor reuses completed rounds and stopping vectors.
  Work in an
  interrupted, uncommitted round may be retried; each distinct paid call remains accounted.
- **Settlement happens once, and with the delivery.** A report and the end of its run are one
  transaction; a redelivered job charges nothing; an executor that lost its lease writes nothing.
- **A Cancel is honoured exactly.** Seen before the next provider call; decided against a
  delivery under one lock; charged for what was done; nothing delivered after it.
- **One executor at a time.**
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from config.base import AppSettings
from eulen.accounts.credits import Recorded
from eulen.accounts.errors import ApiError, ErrorCode
from eulen.accounts.ledger import ComputePurpose, ModelCall, Purpose
from eulen.accounts.metering import (
    AbsorbedCause,
    Attribution,
    CreditLedgerEntry,
    LedgerLine,
    LedgerStatus,
)
from eulen.accounts.models import Language, User
from eulen.agent import deep_research, runs, study_groups
from eulen.agent.checkpoint import RunCheckpoint
from eulen.agent.findings import MAX_ANGLES
from eulen.agent.models import (
    DeepResearchRun,
    DeepResearchStatus,
    DeepResearchStopReason,
    ScheduledTask,
    ScheduleKind,
    TaskKind,
    TaskRun,
    TaskRunFailure,
    TaskRunStatus,
    TaskStatus,
)
from eulen.chat import script_guard
from eulen.chat import service as chat_service
from eulen.chat.models import Message, MessageRole, Thread
from eulen.chat.streaming import EventKind
from eulen.data.engine import Database
from eulen.inference.client import InferenceError, ProviderError
from eulen.inference.metered import HoldExhaustedError
from eulen.inference.prompt import region_a
from eulen.knowledge import retrieval
from eulen.knowledge.corpus import Embedded
from eulen.knowledge.passages import Passage
from eulen.services import skills as skill_library
from eulen.services.models import Notification, NotificationCategory
from tests.conftest import until_waiting_on_a_lock
from tests.eulen.agent.harness import (
    EMBEDDING_MODEL,
    Call,
    Embedder,
    Fail,
    Interrupt,
    Load,
    RecordingNotifier,
    RecordingStream,
    Retrieval,
    Say,
    World,
    build_world,
    leave_room,
    passage,
)
from tests.eulen.agent.stop_corpus import AR, EN, Corpus
from tests.eulen.inference.conftest import LEVELS

PLAN = '{"angles": ["what mitosis separates", "how the nuclei form"]}'
QUERY = "How does mitosis separate chromosomes?"
PLAN_PURPOSE = "deep_research_plan"
ROUND_PURPOSE = "deep_research_round"
SYNTHESIS_PURPOSE = "deep_research_synthesis"
FOUND = 'Mitosis divides a nucleus: "mitosis separates chromosomes into nuclei"'
"""A finding any `harness.passage` supports, as a task's note states it."""


@pytest.fixture
async def world(
    database: Database, database_settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> World:
    built = await build_world(database, database_settings)
    index = Retrieval()
    built.retrieval = index
    monkeypatch.setattr(retrieval, "descend", index.descend)
    return built


def _index(world: World) -> Retrieval:
    assert isinstance(world.retrieval, Retrieval)
    return world.retrieval


def _collaborators(world: World, embed: Embedder | None = None) -> deep_research.RunCollaborators:
    return deep_research.RunCollaborators(
        embed=embed,
        database=world.database,
        client=world.client,  # type: ignore[arg-type]
        structured=world.structured,  # type: ignore[arg-type]
        admission=world.admission,  # type: ignore[arg-type]
        credit_service=world.credits,
        knowledge=world.knowledge,
        stream=world.stream,  # type: ignore[arg-type]
        notifications=world.notifications,  # type: ignore[arg-type]
        activity=world.activity,  # type: ignore[arg-type]
        settings=world.settings,
        notifier=world.notifier,  # type: ignore[arg-type]
    )


async def _start(
    world: World,
    *,
    query: str = QUERY,
    origin: dict[str, str] | None = None,
    skills: tuple[str, ...] = (),
    key: str | None = None,
) -> uuid.UUID:
    async with world.database.session() as session:
        user = await session.get(User, world.user.id)
        assert user is not None
        run = await deep_research.start(
            session,
            user=user,
            subscription=world.subscription(),
            thread_id=world.thread_id,
            query=query,
            confirmed=True,
            credit_service=world.credits,
            client=world.client,  # type: ignore[arg-type]
            settings=world.settings,
            origin=origin,
            skills=skill_library.checked(skills),
            idempotency_key=key,
        )
        return run.id


async def _run(world: World, run_id: uuid.UUID) -> DeepResearchRun:
    async with world.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        assert run is not None
        session.expunge(run)
        return run


@pytest.mark.parametrize(
    "preference,query,language",
    [
        (Language.AR, EN.query, "en"),
        (Language.EN, AR.query, "ar"),
    ],
)
async def test_research_calibration_uses_question_language_and_preserves_response_language(
    world: World,
    preference: Language,
    query: str,
    language: str,
) -> None:
    async with world.database.session() as session:
        user = await session.get(User, world.user.id)
        assert user is not None
        user.preferred_language = preference
    run_id = await _start(world, query=query)
    collaborators = _collaborators(world)
    claimed = await deep_research._claim(run_id, collaborators)
    assert isinstance(claimed, deep_research._Claimed)
    execution = deep_research._Execution(collaborators, claimed)
    assert execution.research_language == language
    assert execution.weights == deep_research._stop_weights(world.settings, arabic=language == "ar")
    statistics = await execution._load_statistics()
    assert statistics.query_terms
    assert statistics.arabic == (language == "ar")
    assert execution.prefix[0] == region_a(preference)
    assert (await execution._cancel()).status == "cancelled"


async def _entry(world: World, run: DeepResearchRun) -> CreditLedgerEntry:
    async with world.database.session() as session:
        found = await session.execute(
            select(CreditLedgerEntry).where(CreditLedgerEntry.reservation_id == run.reservation_id)
        )
        entry = found.scalar_one()
        session.expunge(entry)
        return entry


async def _lines(world: World, run: DeepResearchRun) -> list[LedgerLine]:
    async with world.database.session() as session:
        found = await session.execute(
            select(LedgerLine).where(LedgerLine.reservation_id == run.reservation_id)
        )
        rows = list(found.scalars().all())
        session.expunge_all()
        return rows


async def _messages(world: World) -> list[Message]:
    async with world.database.session() as session:
        found = await session.execute(
            select(Message).where(
                Message.thread_id == world.thread_id, Message.role == MessageRole.ASSISTANT
            )
        )
        return list(found.scalars().all())


def _student_credits(lines: list[LedgerLine]) -> Decimal:
    return sum(
        (line.credits for line in lines if line.attribution is Attribution.STUDENT), Decimal(0)
    )


def _script_two_rounds(world: World) -> None:
    world.client.say("plan", Say(PLAN))
    world.client.say(
        ROUND_PURPOSE,
        Call(("mitosis",)),
        Say("note one"),
        Call(("nuclei",)),
        Say("note two"),
    )
    world.client.say(SYNTHESIS_PURPOSE, Say("The report."))
    _index(world).table = {
        "mitosis": [passage("m1"), passage("m2")],
        "nuclei": [passage("n1")],
    }


def _plan_calls(world: World) -> int:
    from eulen.agent.deep_research import PLANNING_INSTRUCTION

    return sum(
        1
        for request in world.client.calls(PLAN_PURPOSE)
        if request.messages[-1].content.startswith(PLANNING_INSTRUCTION)
    )


# ----------------------------------------------------------------- the whole run ---


async def test_a_run_completes_delivers_once_and_charges_exactly_what_its_calls_cost(
    world: World,
) -> None:
    _script_two_rounds(world)
    world.client.script[ROUND_PURPOSE].extend([Say("note three")])
    run_id = await _start(world)

    outcome = await deep_research.execute(run_id, _collaborators(world))

    assert outcome.status == "completed"
    run = await _run(world, run_id)
    assert run.status is DeepResearchStatus.COMPLETED
    assert run.finished_at is not None
    assert run.lease_token is None and run.lease_expires_at is None
    assert run.batches_completed == 3
    assert run.stop_reason is DeepResearchStopReason.BATCH_CEILING
    [message] = await _messages(world)
    assert message.id == run.message_id and message.content == "The report."

    entry = await _entry(world, run)
    lines = await _lines(world, run)
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits == _student_credits(lines)
    assert entry.charged_credits > 0
    assert entry.charged_credits < entry.held_credits
    # One line per call the provider answered — the plan, six model calls, the report —
    # never zero (lost) and never two (charged twice).
    provider_calls = len(world.client.requests)
    assert len([line for line in lines if line.model_requested]) == provider_calls
    assert len({line.step_key for line in lines}) == len(lines)


async def test_progress_reaches_the_runs_stream_and_its_threads_activity(world: World) -> None:
    _script_two_rounds(world)
    run_id = await _start(world)

    await deep_research.execute(run_id, _collaborators(world))

    key = str(run_id)
    # The run's own stream: a progress event per finished round, then the ending.
    kinds = world.stream.kinds(key)
    assert kinds.count(EventKind.RESEARCH_PROGRESS.value) == 4  # three rounds, then "completed"
    assert kinds[-1] == EventKind.DONE.value
    # The thread's activity stream — what a study group watching the thread follows.
    thread_events = [event for _, event in world.activity.published]
    assert {event.kind for event in thread_events} == {EventKind.RESEARCH_PROGRESS}
    assert [event.data["status"] for event in thread_events] == [
        "running",
        "running",
        "running",
        "completed",
    ]
    assert all(event.data["run_id"] == key for event in thread_events)
    assert thread_events[-1].data["message_id"] is not None
    assert [event.data["batches_completed"] for event in thread_events[:3]] == [1, 2, 3]


# ----------------------------------------------------------------- resumability ---


async def test_every_call_is_in_the_ledger_when_it_completes_not_when_the_run_ends(
    world: World,
) -> None:
    world.client.say("plan", Say(PLAN))
    world.client.say(ROUND_PURPOSE, Call(("mitosis",)), Say("note one"), Fail())
    _index(world).table = {"mitosis": [passage("m1")]}
    run_id = await _start(world)

    with pytest.raises(ProviderError):
        await deep_research.execute(run_id, _collaborators(world), final_attempt=False)

    run = await _run(world, run_id)
    entry = await _entry(world, run)
    lines = await _lines(world, run)
    # The run is not over — its hold is open — but what it spent is already on the ledger:
    # the plan and the two calls of round one.
    assert entry.status is LedgerStatus.RESERVED
    assert len(lines) == 3
    assert _student_credits(lines) > 0


async def test_a_transient_failure_is_retried_from_the_last_finished_round(world: World) -> None:
    world.client.say("plan", Say(PLAN))
    world.client.say(
        ROUND_PURPOSE,
        Call(("mitosis",)),
        Say(f"- {FOUND}"),
        Fail(),
        Call(("nuclei",)),
        Say("note two"),
    )
    world.client.say(SYNTHESIS_PURPOSE, Say("The report."))
    _index(world).table = {"mitosis": [passage("m1")], "nuclei": [passage("n1")]}
    run_id = await _start(world)
    collaborators = _collaborators(world)

    with pytest.raises(ProviderError):
        await deep_research.execute(run_id, collaborators, final_attempt=False)

    interrupted = await _run(world, run_id)
    assert interrupted.status is DeepResearchStatus.RUNNING
    assert interrupted.lease_token is None  # handed back, so the retry can take it at once
    assert interrupted.batches_completed == 1
    checkpoint = RunCheckpoint.from_json(interrupted.checkpoint)
    assert checkpoint.rounds_done == 1 and checkpoint.planned
    assert len(checkpoint.passages) == 1

    outcome = await deep_research.execute(run_id, collaborators, final_attempt=False)

    assert outcome.status == "completed"
    # Resumed, not restarted: one plan, round one's search run once, never repeated.
    assert _plan_calls(world) == 1
    assert _index(world).asked == ["mitosis", "nuclei"]
    # The resumed round started from what round one established, not from nothing.
    resumed = [
        request
        for request in world.client.calls(ROUND_PURPOSE)
        if any(FOUND in message.content for message in request.messages)
    ]
    assert resumed
    run = await _run(world, run_id)
    assert run.status is DeepResearchStatus.COMPLETED
    assert run.batches_completed == 3
    entry = await _entry(world, run)
    lines = await _lines(world, run)
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits == _student_credits(lines)
    # Every call the provider answered is charged once; the one it refused cost nothing.
    answered = len(world.client.requests) - 1
    assert len([line for line in lines if line.model_requested]) == answered


async def test_work_an_interruption_lost_is_done_again_at_eulens_cost(world: World) -> None:
    """A student pays for a piece of work once, however many attempts it took."""
    world.client.say("plan", Say(PLAN))
    world.client.say(ROUND_PURPOSE, Call(("mitosis",)), Fail(), Call(("mitosis",)), Say("note one"))
    world.client.say(SYNTHESIS_PURPOSE, Say(""), Say("The report."))
    _index(world).table = {"mitosis": [passage("m1")]}
    run_id = await _start(world)
    collaborators = _collaborators(world)

    for _ in range(2):  # its first round is cut short, and then its report comes back empty
        with pytest.raises(InferenceError):
            await deep_research.execute(run_id, collaborators, final_attempt=False)
    assert (await deep_research.execute(run_id, collaborators)).status == "completed"

    run = await _run(world, run_id)
    lines = await _lines(world, run)
    lost = [line for line in lines if line.attribution is Attribution.PLATFORM]
    assert sorted(line.purpose for line in lost) == [ROUND_PURPOSE, SYNTHESIS_PURPOSE]
    assert {line.cause for line in lost} == {AbsorbedCause.FAILED_ACTION}
    assert (await _entry(world, run)).charged_credits == _student_credits(lines)
    # Whoever pays for it, every call the provider answered is on the ledger once.
    assert len(lines) == len(world.client.requests) - 1


@pytest.mark.parametrize("ending", ["completed", "cancelled"])
async def test_a_call_a_replaced_executor_finishes_late_is_eulens_cost(
    world: World, ending: str
) -> None:
    """It was still out when another executor took the run over and did its work again."""
    _script_two_rounds(world)
    run_id = await _start(world)
    run = await _run(world, run_id)
    reservation_id = run.reservation_id
    assert reservation_id is not None
    late = ModelCall(
        purpose=Purpose.DEEP_RESEARCH_ROUND,
        model_requested=world.client.model,
        occurred_at=datetime.now(UTC),
        input_tokens=1_000,
        output_tokens=200,
        provider_request_id="late",
    )

    async def reports() -> None:
        await world.credits.record_calls(reservation_id, [Recorded(call=late)])
        if ending == "cancelled":
            async with world.database.session() as session:
                row = await session.get(DeepResearchRun, run_id)
                assert row is not None
                row.cancel_requested_at = datetime.now(UTC)

    world.client.script[SYNTHESIS_PURPOSE] = [Say("The report.", before=reports)]

    assert (await deep_research.execute(run_id, _collaborators(world))).status == ending

    lines = await _lines(world, run)
    [lost] = [line for line in lines if line.attribution is Attribution.PLATFORM]
    assert (lost.provider_request_id, lost.cause) == ("late", AbsorbedCause.FAILED_ACTION)
    assert (await _entry(world, run)).charged_credits == _student_credits(lines)


async def test_the_last_attempt_failing_fails_the_run_and_returns_the_whole_hold(
    world: World,
) -> None:
    world.client.say("plan", Say(PLAN))
    world.client.say(ROUND_PURPOSE, Call(("mitosis",)), Say("note one"), Fail())
    _index(world).table = {"mitosis": [passage("m1")]}
    run_id = await _start(world)
    held = (await _entry(world, await _run(world, run_id))).held_credits
    before = world.buckets.credits_of(world.user.id)

    with pytest.raises(ProviderError):
        await deep_research.execute(run_id, _collaborators(world), final_attempt=True)

    run = await _run(world, run_id)
    assert run.status is DeepResearchStatus.FAILED
    assert run.stop_reason is DeepResearchStopReason.FAILED
    assert await _messages(world) == []
    entry = await _entry(world, run)
    assert entry.status is LedgerStatus.RELEASED and entry.charged_credits == 0
    # What it had cost is Eulen's (§20.5), not the student's.
    lines = await _lines(world, run)
    assert lines and all(line.attribution is Attribution.PLATFORM for line in lines)
    assert world.buckets.credits_of(world.user.id) == before + held
    assert world.stream.kinds(str(run_id))[-1] == EventKind.ERROR.value


async def test_a_worker_shutdown_hands_the_run_back_and_the_next_worker_continues(
    world: World,
) -> None:
    world.client.say("plan", Say(PLAN))
    world.client.say(
        ROUND_PURPOSE,
        Call(("mitosis",)),
        Say("note one"),
        Interrupt(),
        Call(("nuclei",)),
        Say("note two"),
    )
    world.client.say(SYNTHESIS_PURPOSE, Say("The report."))
    _index(world).table = {"mitosis": [passage("m1")], "nuclei": [passage("n1")]}
    run_id = await _start(world)
    collaborators = _collaborators(world)

    with pytest.raises(asyncio.CancelledError):
        await deep_research.execute(run_id, collaborators, final_attempt=True)

    # Cancelled by its worker is not failed by it: the run is still running, unleased,
    # nothing refunded, and its first round is kept.
    stopped = await _run(world, run_id)
    assert stopped.status is DeepResearchStatus.RUNNING and stopped.lease_token is None
    assert stopped.batches_completed == 1
    assert (await _entry(world, stopped)).status is LedgerStatus.RESERVED

    outcome = await deep_research.execute(run_id, collaborators)

    assert outcome.status == "completed"
    assert _plan_calls(world) == 1
    assert (await _entry(world, await _run(world, run_id))).status is LedgerStatus.SETTLED


async def test_a_failure_after_the_report_was_written_delivers_it_without_writing_it_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The most expensive call a run makes is the report, and the ending that follows it is a
    transaction that can fail. The draft is checkpointed first, so the retry delivers it."""
    _script_two_rounds(world)
    run_id = await _start(world)
    collaborators = _collaborators(world)
    real_settle = world.credits.settle
    failures = {"left": 1}

    async def settle_then_fail(*args: Any, **kwargs: Any) -> Any:
        settled = await real_settle(*args, **kwargs)
        if failures["left"]:
            failures["left"] -= 1
            raise RuntimeError("the connection dropped before the commit")
        return settled

    monkeypatch.setattr(world.credits, "settle", settle_then_fail)

    with pytest.raises(RuntimeError):
        await deep_research.execute(run_id, collaborators, final_attempt=False)

    # The whole ending rolled back together: no message, no settlement, run still running.
    pending = await _run(world, run_id)
    assert pending.status is DeepResearchStatus.RUNNING
    assert await _messages(world) == []
    assert (await _entry(world, pending)).status is LedgerStatus.RESERVED
    assert RunCheckpoint.from_json(pending.checkpoint).draft == "The report."
    syntheses = len(world.client.calls(SYNTHESIS_PURPOSE))

    outcome = await deep_research.execute(run_id, collaborators, final_attempt=False)

    assert outcome.status == "completed"
    assert len(world.client.calls(SYNTHESIS_PURPOSE)) == syntheses
    [message] = await _messages(world)
    assert message.content == "The report."
    run = await _run(world, run_id)
    entry = await _entry(world, run)
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits == _student_credits(await _lines(world, run))


async def test_a_job_redelivered_after_completion_charges_nothing_and_delivers_nothing(
    world: World,
) -> None:
    _script_two_rounds(world)
    run_id = await _start(world)
    collaborators = _collaborators(world)
    await deep_research.execute(run_id, collaborators)
    charged = (await _entry(world, await _run(world, run_id))).charged_credits
    calls = len(world.client.requests)

    again = await deep_research.execute(run_id, collaborators)

    assert again.status == "terminal"
    assert len(world.client.requests) == calls
    assert len(await _messages(world)) == 1
    assert (await _entry(world, await _run(world, run_id))).charged_credits == charged


async def test_a_run_whose_hold_was_closed_by_someone_else_is_failed_not_run_unpaid(
    world: World,
) -> None:
    run_id = await _start(world)
    run = await _run(world, run_id)
    async with world.database.session() as session:
        entry = (
            await session.execute(
                select(CreditLedgerEntry).where(
                    CreditLedgerEntry.reservation_id == run.reservation_id
                )
            )
        ).scalar_one()
        entry.status = LedgerStatus.RELEASED

    outcome = await deep_research.execute(run_id, _collaborators(world))

    assert outcome.status == "failed"
    assert world.client.requests == []
    assert (await _run(world, run_id)).status is DeepResearchStatus.FAILED


# --------------------------------------------------------- one executor at a time ---


async def test_a_run_another_executor_holds_is_left_to_it(world: World) -> None:
    _script_two_rounds(world)
    run_id = await _start(world)
    async with world.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        assert run is not None
        run.status = DeepResearchStatus.RUNNING
        runs.grant(run, datetime.now(UTC), 120)

    outcome = await deep_research.execute(run_id, _collaborators(world))

    assert outcome.status == "leased"
    assert outcome.retry_after is not None and 100 < outcome.retry_after < 125
    assert world.client.requests == []


async def test_a_second_executor_started_while_the_first_works_does_nothing(
    world: World,
) -> None:
    """The lease is taken under the row lock, so of any number of jobs sent to one run — a
    redelivery, a recovery sweep's, the original — exactly one works it. Staged: the second
    executor runs to its end while the first is held inside its first provider call."""
    _script_two_rounds(world)
    collaborators = _collaborators(world)
    second: list[runs.Outcome] = []

    async def start_the_second() -> None:
        second.append(await deep_research.execute(run_id, collaborators))

    world.client.script["plan"] = [Say(PLAN, before=start_the_second)]
    run_id = await _start(world)

    first = await deep_research.execute(run_id, collaborators)

    assert first.status == "completed"
    assert [outcome.status for outcome in second] == ["leased"]
    assert _plan_calls(world) == 1
    assert len(await _messages(world)) == 1
    run = await _run(world, run_id)
    assert (await _entry(world, run)).charged_credits == _student_credits(await _lines(world, run))


async def test_an_executor_that_lost_its_lease_writes_nothing_more(world: World) -> None:
    """Another executor takes the run over while this one is inside a provider call; when the
    call returns, this one finds it is not the executor and stops without touching the run."""
    thief = uuid.uuid4()

    async def take_over() -> None:
        async with world.database.session() as session:
            run = await session.get(DeepResearchRun, run_id)
            assert run is not None
            run.lease_token = thief
            run.lease_expires_at = datetime.now(UTC) + timedelta(seconds=60)

    world.client.say("plan", Say(PLAN))
    world.client.say(ROUND_PURPOSE, Call(("mitosis",), before=take_over), Say("note one"))
    world.client.say(SYNTHESIS_PURPOSE, Say("The report."))
    _index(world).table = {"mitosis": [passage("m1")]}
    run_id = await _start(world)

    outcome = await deep_research.execute(run_id, _collaborators(world))

    assert outcome.status == "lost"
    run = await _run(world, run_id)
    assert run.status is DeepResearchStatus.RUNNING and run.lease_token == thief
    assert run.batches_completed == 0
    assert await _messages(world) == []
    assert (await _entry(world, run)).status is LedgerStatus.RESERVED


# ------------------------------------------------------------------ cancellation ---


async def _cancel(world: World, run_id: uuid.UUID) -> bool:
    """The route's part of a Cancel: the request, under the row lock."""
    async with world.database.session() as session:
        run = await session.get(DeepResearchRun, run_id, with_for_update=True)
        assert run is not None
        return await deep_research.request_cancel(world.credits, session, run, world.subscription())


async def test_a_cancel_is_seen_before_the_next_provider_call(world: World) -> None:
    async def cancel_during_plan() -> None:
        assert await _cancel(world, run_id) is False  # a live executor will close it

    world.client.say("plan", Say(PLAN, before=cancel_during_plan))
    world.client.say(ROUND_PURPOSE, Call(("mitosis",)), Say("note one"))
    run_id = await _start(world)

    outcome = await deep_research.execute(run_id, _collaborators(world))

    assert outcome.status == "cancelled"
    run = await _run(world, run_id)
    assert run.status is DeepResearchStatus.CANCELLED
    assert run.stop_reason is DeepResearchStopReason.CANCELLED
    assert run.message_id is None and run.lease_token is None
    # The one call in flight finished; not one more was made.
    assert len(world.client.requests) == 1
    assert await _messages(world) == []
    entry = await _entry(world, run)
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits == _student_credits(await _lines(world, run)) > 0
    assert world.stream.kinds(str(run_id))[-1] == EventKind.STOPPED.value
    assert world.activity.published[-1][1].data["status"] == "cancelled"


async def test_a_cancel_that_lands_after_the_report_was_written_still_beats_the_delivery(
    world: World,
) -> None:
    """The race the audit found: a run cancelled during its synthesis was overwritten as
    completed and its report delivered. The cancellation is read under the same row lock the
    delivery is written under, so the report is not delivered — and is still charged for,
    because it was written."""

    async def cancel_during_report() -> None:
        await _cancel(world, run_id)

    world.client.say("plan", Say(PLAN))
    world.client.say(ROUND_PURPOSE, Call(("mitosis",)), Say("note one"))
    world.client.say(SYNTHESIS_PURPOSE, Say("The report.", before=cancel_during_report))
    _index(world).table = {"mitosis": [passage("m1")]}
    run_id = await _start(world)

    outcome = await deep_research.execute(run_id, _collaborators(world))

    assert outcome.status == "cancelled"
    run = await _run(world, run_id)
    assert run.status is DeepResearchStatus.CANCELLED and run.message_id is None
    assert await _messages(world) == []
    lines = await _lines(world, run)
    entry = await _entry(world, run)
    assert any(line.purpose == SYNTHESIS_PURPOSE for line in lines)
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits == _student_credits(lines)


async def test_a_cancel_that_arrives_during_the_ending_waits_for_it_and_changes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Staged, not hoped for: the cancel is started while the executor's ending holds the row
    lock, and Postgres is asked to confirm it is blocked behind it. The delivery commits first;
    the cancel then finds a finished run and does nothing — exactly one of the two happened."""
    _script_two_rounds(world)
    run_id = await _start(world)
    real_deliver = chat_service.deliver
    attempts: list[asyncio.Task[bool]] = []

    async def deliver_while_a_cancel_waits(*args: Any, **kwargs: Any) -> Any:
        attempts.append(asyncio.create_task(_cancel(world, run_id)))
        await until_waiting_on_a_lock(world.database)
        return await real_deliver(*args, **kwargs)

    monkeypatch.setattr(chat_service, "deliver", deliver_while_a_cancel_waits)

    outcome = await deep_research.execute(run_id, _collaborators(world))

    assert outcome.status == "completed"
    assert await attempts[0] is False
    run = await _run(world, run_id)
    assert run.status is DeepResearchStatus.COMPLETED and run.cancel_requested_at is None
    assert len(await _messages(world)) == 1


async def test_a_cancel_of_a_finished_run_changes_nothing(world: World) -> None:
    _script_two_rounds(world)
    run_id = await _start(world)
    await deep_research.execute(run_id, _collaborators(world))

    assert await _cancel(world, run_id) is False

    run = await _run(world, run_id)
    assert run.status is DeepResearchStatus.COMPLETED and run.cancel_requested_at is None


async def test_a_cancel_with_no_executor_alive_closes_the_run_and_returns_the_hold(
    world: World,
) -> None:
    run_id = await _start(world)
    before = world.buckets.credits_of(world.user.id)
    held = (await _entry(world, await _run(world, run_id))).held_credits
    assert world.buckets.credits_of(world.user.id) == before

    assert await _cancel(world, run_id) is True

    run = await _run(world, run_id)
    assert run.status is DeepResearchStatus.CANCELLED
    assert (await _entry(world, run)).status is LedgerStatus.RELEASED
    assert world.buckets.credits_of(world.user.id) == before + held


async def test_a_run_cancelled_while_its_worker_was_dead_is_closed_by_the_next_one(
    world: World,
) -> None:
    run_id = await _start(world)
    async with world.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        assert run is not None
        run.status = DeepResearchStatus.RUNNING
        run.cancel_requested_at = datetime.now(UTC)
        run.lease_token = uuid.uuid4()
        run.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)

    outcome = await deep_research.execute(run_id, _collaborators(world))

    assert outcome.status == "cancelled"
    assert world.client.requests == []
    assert (await _run(world, run_id)).status is DeepResearchStatus.CANCELLED


async def test_a_queued_run_of_an_account_shut_out_is_closed_unstarted(world: World) -> None:
    """§5.8: nothing works for it, nothing is spent on it, and its hold goes back."""
    run_id = await _start(world)
    held = (await _entry(world, await _run(world, run_id))).held_credits
    before = world.buckets.credits_of(world.user.id)
    async with world.database.session() as session:
        user = await session.get(User, world.user.id)
        assert user is not None
        user.closed_at = datetime.now(UTC)

    assert (await deep_research.execute(run_id, _collaborators(world))).status == "cancelled"

    assert world.client.requests == []
    assert (await _run(world, run_id)).status is DeepResearchStatus.CANCELLED
    assert world.buckets.credits_of(world.user.id) == before + held


# ------------------------------------------------------------- stopping, honestly ---


async def test_a_run_that_cannot_search_any_more_ends_on_its_allowance_not_on_saturation(
    database: Database, database_settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit's F3 and F2 together: a run that spent its searches used to read the empty
    rounds after as "nothing new" and stop as saturated."""
    built = await build_world(
        database,
        database_settings,
        deep_research_batch_ceiling=6,
        deep_research_query_budget=2,
        deep_research_search_result_budget=30,
    )
    index = Retrieval()
    index.table = {"a": [passage("a1")], "b": [passage("b1")]}
    monkeypatch.setattr(retrieval, "descend", index.descend)
    built.client.say("plan", Say(PLAN))
    built.client.say(
        ROUND_PURPOSE,
        Call(("a",)),
        Say("one"),
        Call(("b",)),
        Say("two"),
        Call(("c",)),
        Say("three"),
    )
    built.client.say(SYNTHESIS_PURPOSE, Say("The report."))
    run_id = await _start(built)

    await deep_research.execute(run_id, _collaborators(built))

    run = await _run(built, run_id)
    assert run.status is DeepResearchStatus.COMPLETED
    assert run.stop_reason is DeepResearchStopReason.SEARCH_CEILING
    assert run.batches_completed == 2  # not six, and not "saturated"
    assert index.asked == ["a", "b"]


async def _saturating_run(
    database: Database,
    database_settings: AppSettings,
    monkeypatch: pytest.MonkeyPatch,
    corpus: Corpus,
) -> tuple[World, uuid.UUID]:
    built = await build_world(
        database,
        database_settings,
        deep_research_batch_ceiling=6,
        deep_research_query_budget=24,
        deep_research_search_result_budget=60,
    )
    index = Retrieval()
    topic = corpus.topic

    def of(slice_: Any) -> list[Any]:
        return [
            Passage(
                chunk_id=uuid.uuid4(),
                document_id=uuid.uuid5(uuid.NAMESPACE_URL, item.source),
                document_title=f"Title {item.source}",
                text=item.text,
                disclosure="Course material",
                score=1.0,
            )
            for item in slice_
        ]

    index.table = {"q1": of(topic[:3]), "q2": of(topic[3:5]), "q3": of(topic[5:]), "q4": of(topic)}
    monkeypatch.setattr(retrieval, "descend", index.descend)
    built.client.say("plan", Say(PLAN))
    built.client.say(
        ROUND_PURPOSE,
        Call(("q1",)),
        Say("one"),
        Call(("q2",)),
        Say("two"),
        Call(("q3",)),
        Say("three"),
        Call(("q4",)),
        Say("four"),
    )
    built.client.say(SYNTHESIS_PURPOSE, Say("The report."))
    built.retrieval = index
    # The language is the student's, fixed for the run when it starts.
    async with database.session() as session:
        user = await session.get(User, built.user.id)
        assert user is not None
        user.preferred_language = type(user.preferred_language)(corpus.language)
    return built, await _start(built, query=corpus.query)


@pytest.mark.parametrize("corpus", [EN, AR], ids=lambda corpus: corpus.language)
async def test_a_topic_read_until_it_repeats_ends_saturated_before_the_ceiling(
    database: Database,
    database_settings: AppSettings,
    monkeypatch: pytest.MonkeyPatch,
    corpus: Corpus,
) -> None:
    built, run_id = await _saturating_run(database, database_settings, monkeypatch, corpus)

    await deep_research.execute(run_id, _collaborators(built, Embedder()))

    run = await _run(built, run_id)
    assert run.status is DeepResearchStatus.COMPLETED
    assert run.stop_reason is DeepResearchStopReason.SATURATED
    assert 2 <= run.batches_completed < 6
    threshold = (
        database_settings.deep_research_stop_threshold_ar
        if corpus.language == "ar"
        else database_settings.deep_research_stop_threshold
    )
    assert run.confidence is not None and run.confidence >= Decimal(str(threshold))


@pytest.mark.parametrize("corpus", [EN, AR], ids=lambda corpus: corpus.language)
async def test_a_saturating_topic_never_ends_saturated_when_stopping_cannot_be_measured(
    database: Database,
    database_settings: AppSettings,
    monkeypatch: pytest.MonkeyPatch,
    corpus: Corpus,
) -> None:
    """The same evidence that saturates a measured run, with the embedding provider down:
    the semantic calibration cannot be applied to lexical coverage, so the run keeps
    researching to its ceiling instead of stopping on a signal it was not calibrated for."""
    built, run_id = await _saturating_run(database, database_settings, monkeypatch, corpus)

    await deep_research.execute(run_id, _collaborators(built, Embedder(fails=True)))

    run = await _run(built, run_id)
    assert run.status is DeepResearchStatus.COMPLETED
    assert run.stop_reason is not DeepResearchStopReason.SATURATED
    assert run.batches_completed == 6


# ------------------------------------------------------------------- task origin ---


@pytest.mark.parametrize("crash_after_commit", [False, True])
async def test_a_run_a_task_launched_reports_back_to_the_occurrence_that_launched_it(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    crash_after_commit: bool,
) -> None:
    async with world.database.session() as session:
        task = ScheduledTask(
            user_id=world.user.id,
            thread_id=world.thread_id,
            kind=TaskKind.PARALLEL_RESEARCH,
            instruction="Compare theories of motivation",
            schedule_kind=ScheduleKind.DEADLINE,
            timezone="UTC",
            next_run_at=datetime.now(UTC),
            status=TaskStatus.ACTIVE,
        )
        session.add(task)
        await session.flush()
        occurrence = TaskRun(
            task_id=task.id, scheduled_instant=datetime.now(UTC), status=TaskRunStatus.SUCCEEDED
        )
        session.add(occurrence)
        await session.flush()
        task_id, occurrence_id = task.id, occurrence.id
    _script_two_rounds(world)
    run_id = await _start(
        world,
        origin={"task_id": str(task_id), "task_run_id": str(occurrence_id), "label": "Motivation"},
    )
    async with world.database.session() as session:
        # What the occurrence's own launch records (`tasks._run_parallel_research`).
        launched = await session.get(TaskRun, occurrence_id)
        assert launched is not None
        launched.result_ref = str(run_id)
        launched.research_run_id = run_id

    if crash_after_commit:

        async def crash(*args: Any, **kwargs: Any) -> None:
            raise asyncio.CancelledError

        monkeypatch.setattr(world.notifier, "deliver", crash)
        with pytest.raises(asyncio.CancelledError):
            await deep_research.execute(run_id, _collaborators(world))
    else:
        await deep_research.execute(run_id, _collaborators(world))

    async with world.database.session() as session:
        reported = await session.get(TaskRun, occurrence_id)
        found = await session.execute(
            select(Notification).where(Notification.user_id == world.user.id)
        )
        [notice] = found.scalars().all()
    run = await _run(world, run_id)
    assert reported is not None
    assert reported.surfaced is True and reported.result_ref == str(run.message_id)
    # Typed: the report's message, and the run it came from still named beside it.
    assert reported.result_message_id == run.message_id is not None
    assert reported.research_run_id == run_id
    assert reported.failure_code is None
    assert notice.category is NotificationCategory.AGENT_TASK_RESULT
    assert notice.payload["task"] == "Motivation"
    assert notice.payload["degraded"] is False
    assert notice.payload["result_ref"] == str(run.message_id)
    assert len(world.notifier.raised) == int(not crash_after_commit)
    assert (await deep_research.execute(run_id, _collaborators(world))).status == "terminal"
    async with world.database.session() as session:
        found = await session.execute(
            select(Notification).where(Notification.user_id == world.user.id)
        )
        assert len(found.scalars().all()) == 1


async def test_a_run_a_task_launched_that_fails_gives_its_occurrence_the_honest_reason(
    world: World,
) -> None:
    async with world.database.session() as session:
        task = ScheduledTask(
            user_id=world.user.id,
            thread_id=world.thread_id,
            kind=TaskKind.PARALLEL_RESEARCH,
            instruction="x",
            schedule_kind=ScheduleKind.DEADLINE,
            timezone="UTC",
            next_run_at=datetime.now(UTC),
            status=TaskStatus.ACTIVE,
        )
        session.add(task)
        await session.flush()
        occurrence = TaskRun(
            task_id=task.id, scheduled_instant=datetime.now(UTC), status=TaskRunStatus.SUCCEEDED
        )
        session.add(occurrence)
        await session.flush()
        task_id, occurrence_id = task.id, occurrence.id
    world.client.say("plan", Say(PLAN))
    world.client.say(ROUND_PURPOSE, Fail())
    run_id = await _start(
        world, origin={"task_id": str(task_id), "task_run_id": str(occurrence_id), "label": "X"}
    )

    with pytest.raises(ProviderError):
        await deep_research.execute(run_id, _collaborators(world), final_attempt=True)

    async with world.database.session() as session:
        reported = await session.get(TaskRun, occurrence_id)
    assert reported is not None
    assert reported.failure_reason == deep_research.RESEARCH_FAILED_REASON
    assert reported.failure_code == TaskRunFailure.RESEARCH_FAILED
    assert reported.result_message_id is None
    assert reported.surfaced is False
    [notice] = world.notifier.raised
    assert notice["payload"]["degraded"] is True


async def test_a_skill_shapes_the_report_and_never_what_the_run_searches_for(
    world: World,
) -> None:
    """A skill is an instruction about how to write the report (§15.6): it reaches the synthesis,
    and nothing the run plans, searches for or asks retrieval carries it."""
    body = skill_library.get("apa").body
    _script_two_rounds(world)
    run_id = await _start(world, skills=("apa",))

    await deep_research.execute(run_id, _collaborators(world))

    report = world.client.calls(SYNTHESIS_PURPOSE)[0]
    assert (
        report.messages[-1].content.rstrip().endswith(deep_research.SYNTHESIS_INSTRUCTION.rstrip())
    )
    assert body + "\n\n" + deep_research.SYNTHESIS_INSTRUCTION in report.messages[-1].content
    others = [
        request
        for purpose in (PLAN_PURPOSE, ROUND_PURPOSE)
        for request in world.client.calls(purpose)
    ]
    assert others
    for request in others:
        assert all(body not in message.content for message in request.messages)
    assert _index(world).asked == ["mitosis", "nuclei"]
    run = await _run(world, run_id)
    assert run.query == QUERY
    assert deep_research.skills_of(run) == ("apa",)


async def test_the_plan_picks_a_skill_for_a_free_category_and_the_report_follows_it(
    world: World,
) -> None:
    """The run's automatic choice rides the plan it already makes (§15.6): the planning call is
    offered the skill menu, and what it names — read against the library — shapes the report."""
    world.client.say("plan", Say(json.dumps({"angles": ["mitosis"], "skills": ["MLA", "nope"]})))
    world.client.say(ROUND_PURPOSE, Call(("mitosis",)), Say("note one"))
    world.client.say(SYNTHESIS_PURPOSE, Say("The report."))
    _index(world).table = {"mitosis": [passage("m1")]}
    run_id = await _start(world)

    await deep_research.execute(run_id, _collaborators(world))

    [plan] = world.client.calls(PLAN_PURPOSE)
    assert skill_library.MENU in plan.messages[-1].content
    report = world.client.calls(SYNTHESIS_PURPOSE)[0]
    assert report.messages[-1].content.find(skill_library.get("mla").body) >= 0
    assert deep_research.skills_of(await _run(world, run_id)) == ("mla",)


async def test_a_round_loads_a_skill_mid_run_and_the_report_follows_it(world: World) -> None:
    """Dynamic loading (§15.6): research that finds the report needs a style loads it while it
    runs. The tool answers like any other, the searches go on, and the report follows the skill."""
    world.client.say("plan", Say(PLAN))
    world.client.say(ROUND_PURPOSE, Load("ieee"), Call(("mitosis",)), Say("note one"))
    world.client.say(SYNTHESIS_PURPOSE, Say("The report."))
    _index(world).table = {"mitosis": [passage("m1")]}
    run_id = await _start(world)

    await deep_research.execute(run_id, _collaborators(world))

    tool_answers = [
        message.content
        for request in world.client.calls(ROUND_PURPOSE)
        for message in request.messages
        if message.role.value == "tool"
    ]
    assert "IEEE is now active: the report will follow it." in tool_answers
    assert _index(world).asked == ["mitosis"]
    report = world.client.calls(SYNTHESIS_PURPOSE)[0]
    assert skill_library.get("ieee").body in report.messages[-1].content
    assert deep_research.skills_of(await _run(world, run_id)) == ("ieee",)


async def test_neither_the_plan_nor_a_load_displaces_the_students_own_skill(world: World) -> None:
    """One active skill per category, whatever proposes the second (§15.6): the student chose
    Harvard, so the plan's pick and a mid-run load of another style are both refused."""
    world.client.say("plan", Say(json.dumps({"angles": ["mitosis"], "skills": ["apa"]})))
    world.client.say(ROUND_PURPOSE, Load("ieee"), Call(("mitosis",)), Say("note one"))
    world.client.say(SYNTHESIS_PURPOSE, Say("The report."))
    _index(world).table = {"mitosis": [passage("m1")]}
    run_id = await _start(world, skills=("harvard",))

    await deep_research.execute(run_id, _collaborators(world))

    tool_answers = [
        message.content
        for request in world.client.calls(ROUND_PURPOSE)
        for message in request.messages
        if message.role.value == "tool"
    ]
    refused = "Harvard is already active for this category"
    assert any(answer.startswith(refused) for answer in tool_answers)
    report = world.client.calls(SYNTHESIS_PURPOSE)[0].messages[-1].content
    assert skill_library.get("harvard").body in report
    assert skill_library.get("apa").body not in report
    assert skill_library.get("ieee").body not in report
    assert deep_research.skills_of(await _run(world, run_id)) == ("harvard",)


async def test_a_search_ranks_with_its_query_vector_and_the_embedding_is_charged_to_the_run(
    world: World,
) -> None:
    """The audit's finding: a run's searches were lexical-only because nothing handed the
    executor an embedder. Each search now embeds its query, ranks with the vector, and the call
    that made it is a ledger line of the run's own."""
    _script_two_rounds(world)
    embedder = Embedder()
    run_id = await _start(world)

    await deep_research.execute(run_id, _collaborators(world, embedder))

    # The searches embed their own queries; the run also embeds the question and each round's
    # passages, because the stop condition's coverage term is measured from them (§32.47).
    assert [asked for asked in embedder.queries if asked in {"mitosis", "nuclei"}] == [
        "mitosis",
        "nuclei",
    ]
    billed_count = len(embedder.queries)
    first = await Embedder()("mitosis")
    second = await Embedder()("nuclei")
    assert first.vectors is not None and second.vectors is not None
    assert _index(world).vectors == [tuple(first.vectors[0]), tuple(second.vectors[0])]
    run = await _run(world, run_id)
    lines = await _lines(world, run)
    embeddings = [line for line in lines if line.purpose == ComputePurpose.EMBEDDING.value]
    assert len(embeddings) == billed_count
    assert all(line.attribution is Attribution.STUDENT and line.credits > 0 for line in embeddings)
    entry = await _entry(world, run)
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits == _student_credits(lines)
    assert entry.charged_credits <= entry.held_credits


async def test_a_search_whose_query_cannot_be_embedded_ranks_lexically_and_costs_nothing_more(
    world: World,
) -> None:
    """§11.6's degradation: no vector is not a failed search."""
    _script_two_rounds(world)
    embedder = Embedder(fails=True)
    run_id = await _start(world)

    outcome = await deep_research.execute(run_id, _collaborators(world, embedder))

    assert outcome.status == "completed"
    assert _index(world).vectors == [None, None]
    lines = await _lines(world, await _run(world, run_id))
    assert [line for line in lines if line.purpose == ComputePurpose.EMBEDDING.value] == []


async def test_a_run_computes_no_vector_while_the_account_that_bills_them_is_closed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One provider's daily ceiling does not end a run: its searches go by the words alone."""
    closed = world.credits.model_account(EMBEDDING_MODEL)

    async def is_closed(account: str, at: datetime) -> bool:
        return account == closed

    monkeypatch.setattr(world.credits.fuse, "closed", is_closed)
    _script_two_rounds(world)
    embedder = Embedder()
    run_id = await _start(world)

    outcome = await deep_research.execute(run_id, _collaborators(world, embedder))

    assert outcome.status == "completed"
    assert embedder.queries == []
    assert _index(world).vectors == [None, None]


async def test_a_deployment_with_no_embedder_searches_lexically_as_before(world: World) -> None:
    _script_two_rounds(world)
    run_id = await _start(world)

    await deep_research.execute(run_id, _collaborators(world))

    assert _index(world).vectors == [None, None]


async def test_the_embeddings_of_a_round_are_on_the_ledger_before_its_checkpoint_is_written(
    world: World,
) -> None:
    """A query is embedded between two provider calls, so nothing else would write it until the
    next one finished: a run interrupted after its first round must already have that round's
    embedding on the ledger."""
    world.client.say("plan", Say(PLAN))
    world.client.say(ROUND_PURPOSE, Call(("mitosis",)), Say("note one"), Fail())
    _index(world).table = {"mitosis": [passage("m1")]}
    run_id = await _start(world)

    with pytest.raises(ProviderError):
        await deep_research.execute(run_id, _collaborators(world, Embedder()), final_attempt=False)

    run = await _run(world, run_id)
    assert run.batches_completed == 1
    lines = await _lines(world, run)
    assert len([line for line in lines if line.purpose == ComputePurpose.EMBEDDING.value]) == 3


async def test_stopping_vectors_are_reused_after_a_worker_failure(world: World) -> None:
    world.client.say("plan", Say(PLAN))
    world.client.say(
        ROUND_PURPOSE,
        Call(("mitosis",)),
        Say("note one"),
        Fail(),
        Call(("nuclei",)),
        Say("note two"),
        Say("note three"),
    )
    world.client.say(SYNTHESIS_PURPOSE, Say("The report."))
    first = passage("m1")
    _index(world).table = {"mitosis": [first], "nuclei": [passage("n1")]}
    embedder = Embedder()
    run_id = await _start(world)
    collaborators = _collaborators(world, embedder)
    with pytest.raises(ProviderError):
        await deep_research.execute(run_id, collaborators, final_attempt=False)
    interrupted = RunCheckpoint.from_json((await _run(world, run_id)).checkpoint)
    assert len(interrupted.stop_embeddings) == 2

    assert (await deep_research.execute(run_id, collaborators)).status == "completed"

    assert embedder.queries.count(QUERY) == 1
    assert len(embedder.queries) == len(
        [
            line
            for line in await _lines(world, await _run(world, run_id))
            if line.purpose == ComputePurpose.EMBEDDING.value
        ]
    )


async def test_cancel_during_a_stopping_embedding_bills_it_and_prevents_search(
    world: World,
) -> None:
    world.client.say("plan", Say(PLAN))
    run_id = await _start(world)
    underlying = Embedder()

    async def cancel_embedding(text: str) -> Embedded:
        answered = await underlying(text)
        await _cancel(world, run_id)
        return answered

    collaborators = _collaborators(world)
    collaborators.embed = cancel_embedding
    assert (await deep_research.execute(run_id, collaborators)).status == "cancelled"
    assert underlying.queries == [QUERY]
    assert _index(world).asked == []
    lines = await _lines(world, await _run(world, run_id))
    assert len([line for line in lines if line.purpose == ComputePurpose.EMBEDDING.value]) == 1


async def test_a_billed_embedding_without_vectors_is_still_settled(world: World) -> None:
    _script_two_rounds(world)
    world.client.script[ROUND_PURPOSE].append(Say("note three"))
    underlying = Embedder()

    async def billed_failure(text: str) -> Embedded:
        answered = await underlying(text)
        return Embedded(vectors=None, calls=answered.calls)

    run_id = await _start(world)
    collaborators = _collaborators(world)
    collaborators.embed = billed_failure
    assert (await deep_research.execute(run_id, collaborators)).status == "completed"
    run = await _run(world, run_id)
    assert run.stop_reason is DeepResearchStopReason.BATCH_CEILING
    lines = await _lines(world, run)
    assert len([line for line in lines if line.purpose == ComputePurpose.EMBEDDING.value]) == len(
        underlying.queries
    )
    assert (await _entry(world, run)).charged_credits == _student_credits(lines)


async def test_a_run_whose_checkpoint_this_worker_cannot_read_is_failed_and_its_hold_returned(
    world: World,
) -> None:
    """A checkpoint from a version of the code this one is not cannot be resumed from, and
    retrying meets it again: the run ends, the hold goes back, and nothing is left to be
    dispatched and to fail for as long as the hold lasts."""
    run_id = await _start(world)
    before = world.buckets.credits_of(world.user.id)
    held = (await _entry(world, await _run(world, run_id))).held_credits
    async with world.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        assert run is not None
        run.checkpoint = {"version": 999, "planned": True}

    outcome = await deep_research.execute(run_id, _collaborators(world))

    assert outcome.status == "failed"
    run = await _run(world, run_id)
    assert run.status is DeepResearchStatus.FAILED and run.lease_token is None
    assert (await _entry(world, run)).status is LedgerStatus.RELEASED
    assert world.buckets.credits_of(world.user.id) == before + held
    assert world.client.requests == []


# -------------------------------------------------------------------- the hold ---


async def test_a_resumed_run_sizes_its_steps_against_what_it_has_already_spent(
    world: World,
) -> None:
    """Spend before a restart counts: the resumed executor reads it back from the ledger, so a
    run cannot spend its hold twice by being restarted."""
    world.client.say("plan", Say(PLAN))
    world.client.say(ROUND_PURPOSE, Call(("mitosis",)), Say("note one"), Fail())
    _index(world).table = {"mitosis": [passage("m1")]}
    run_id = await _start(world)
    collaborators = _collaborators(world)
    first = await deep_research._claim(run_id, collaborators)
    assert not isinstance(first, runs.Outcome)
    assert first.carried == 0
    with pytest.raises(ProviderError):
        async with world.database.session() as session:
            run = await session.get(DeepResearchRun, run_id)
            assert run is not None
            runs.surrender(run)
        await deep_research.execute(run_id, collaborators, final_attempt=False)
    spent = _student_credits(await _lines(world, await _run(world, run_id)))
    assert spent > 0

    resumed = await deep_research._claim(run_id, collaborators)

    assert not isinstance(resumed, runs.Outcome)
    assert resumed.carried == spent


async def test_a_run_that_cannot_be_stored_gives_its_hold_back(world: World) -> None:
    """The hold is committed on its own, before the run that would name it."""
    before = world.buckets.credits_of(world.user.id)
    world.thread_id = uuid.uuid4()  # its thread is gone by the time the run is written

    with pytest.raises(IntegrityError):
        await _start(world)

    async with world.database.session() as session:
        [entry] = (
            await session.scalars(
                select(CreditLedgerEntry).where(CreditLedgerEntry.user_id == world.user.id)
            )
        ).all()
        assert entry.status is LedgerStatus.RELEASED
    assert world.buckets.credits_of(world.user.id) == before


async def test_a_blank_key_is_no_key(world: World) -> None:
    assert await _start(world, key="") != await _start(world, key="")


# --------------------------------------------------------------- the 31-day ceiling ---


def _report_bound(world: World) -> Decimal:
    """What the report may cost at most, where an answer may run as long as production lets it."""
    world.client.longest_answer = 64_000
    return deep_research.report_bound(
        world.credits,
        world.client,  # type: ignore[arg-type]
        world.client.levels.resolve(world.user.reasoning_default),
        datetime.now(UTC),
    )


async def _left_with(world: World, room: Decimal) -> uuid.UUID:
    """A run whose student spends all but `room` elsewhere while its first round is working."""
    async with world.database.session() as session:
        session.add(world.subscription())  # the executor reads the plan from its row
    world.client.say("plan", Say(PLAN))
    world.client.say(
        ROUND_PURPOSE,
        Call(("mitosis",)),
        Say("note one", before=lambda: leave_room(world, room)),
        Say("note two"),
    )
    world.client.say(SYNTHESIS_PURPOSE, Say("The report."))
    _index(world).table = {"mitosis": [passage("m1")]}
    return await _start(world)


async def test_a_run_that_could_not_write_its_report_is_refused_before_it_spends(
    world: World,
) -> None:
    """Room for what it holds, or for its report alone, is not room for one piece of research
    and its report: admitted on that, it would spend and have nothing to give."""
    await leave_room(world, _report_bound(world))

    with pytest.raises(ApiError) as refused:
        await _start(world)

    assert refused.value.code is ErrorCode.COST_CEILING_REACHED
    assert world.client.requests == []


async def test_a_run_stops_researching_while_its_report_still_fits(world: World) -> None:
    run_id = await _left_with(world, _report_bound(world) + 50)

    assert (await deep_research.execute(run_id, _collaborators(world))).status == "completed"

    run = await _run(world, run_id)
    assert run.stop_reason is DeepResearchStopReason.CREDIT_CEILING
    assert run.batches_completed == 1
    assert [message.content for message in await _messages(world)] == ["The report."]


async def test_a_run_whose_report_no_longer_fits_fails_at_once_and_is_refunded(
    world: World,
) -> None:
    """The ceiling lifts over days, so an attempt made again would only be refused again."""
    run_id = await _left_with(world, Decimal(0))

    outcome = await deep_research.execute(run_id, _collaborators(world), final_attempt=False)

    assert outcome.status == "failed"
    assert world.client.calls(SYNTHESIS_PURPOSE) == []
    run = await _run(world, run_id)
    assert run.status is DeepResearchStatus.FAILED
    assert (await _entry(world, run)).status is LedgerStatus.RELEASED


# --------------------------------------------- a stopping measurement that cannot be used ---


class _Measured:
    """`Embedder`, with what it answers for the question and for the evidence chosen apart."""

    def __init__(self, question: str, evidence: Any) -> None:
        self.inner = Embedder()
        self.question = question
        self.evidence = evidence

    async def __call__(self, text: str) -> Embedded:
        answered = await self.inner(text)
        if text == self.question:
            return answered
        return cast(Embedded, self.evidence(answered))


def _raising(_answered: Embedded) -> Embedded:
    raise ProviderError("the embedding route is unavailable")


def _zero(answered: Embedded) -> Embedded:
    return Embedded(vectors=([0.0] * 64,), calls=answered.calls)


def _narrower(answered: Embedded) -> Embedded:
    assert answered.vectors is not None
    return Embedded(vectors=(answered.vectors[0][:32],), calls=answered.calls)


def _unanswered(answered: Embedded) -> Embedded:
    return Embedded(vectors=None, calls=answered.calls)


@pytest.mark.parametrize(
    "evidence",
    [_raising, _zero, _narrower, _unanswered],
    ids=["unavailable", "zero-vector", "changed-dimension", "no-vector"],
)
async def test_evidence_that_cannot_be_measured_never_ends_a_saturating_run_saturated(
    database: Database,
    database_settings: AppSettings,
    monkeypatch: pytest.MonkeyPatch,
    evidence: Any,
) -> None:
    """The question is measured; its evidence is not, in each way a provider can fail. The
    semantic term goes off for the rest of the run rather than keeping its last number, so the
    evidence that saturates a measured run reads to the ceiling here."""
    built, run_id = await _saturating_run(database, database_settings, monkeypatch, EN)

    collaborators = _collaborators(built)
    collaborators.embed = _Measured(EN.query, evidence)

    await deep_research.execute(run_id, collaborators)

    run = await _run(built, run_id)
    assert run.status is DeepResearchStatus.COMPLETED
    assert run.stop_reason is not DeepResearchStopReason.SATURATED
    assert run.batches_completed == 6
    checkpoint = RunCheckpoint.from_json(run.checkpoint)
    assert [record.coverage for record in checkpoint.rounds] == [None] * 6


async def test_a_source_whose_passages_cancel_out_cannot_be_measured(world: World) -> None:
    """Two passages of one source are pooled into one vector; when they point in opposite
    directions there is no direction left to compare, and the round has no coverage."""
    world.client.say("plan", Say(PLAN))
    world.client.say(ROUND_PURPOSE, Call(("mitosis",)), Say("note one"))
    world.client.say(SYNTHESIS_PURPOSE, Say("The report."))
    document = uuid.uuid4()
    first, second = passage("m1", document=document), passage("m2", document=document)
    # Coverage compares the best `min_sources` sources, so enough of them are read.
    others = [
        passage(f"o{index}") for index in range(world.settings.deep_research_stop_min_sources)
    ]
    _index(world).table = {"mitosis": [first, second, *others]}
    inner = Embedder()

    async def opposed(text: str) -> Embedded:
        answered = await inner(text)
        if text.startswith(f"{second.document_title}\n{second.text}"):
            twin = await inner(f"{first.document_title}\n{first.text}")
            assert twin.vectors is not None
            return Embedded(vectors=([-value for value in twin.vectors[0]],), calls=answered.calls)
        return answered

    run_id = await _start(world)
    collaborators = _collaborators(world)
    collaborators.embed = opposed

    assert (await deep_research.execute(run_id, collaborators)).status == "completed"

    run = await _run(world, run_id)
    assert run.stop_reason is DeepResearchStopReason.BATCH_CEILING
    assert RunCheckpoint.from_json(run.checkpoint).rounds[0].coverage is None


def _tamper_none(vectors: dict[str, list[float]], question: str) -> None:
    vectors.clear()


def _tamper_zero(vectors: dict[str, list[float]], question: str) -> None:
    for key in vectors:
        vectors[key] = [0.0] * len(vectors[key])


def _tamper_width(vectors: dict[str, list[float]], question: str) -> None:
    for key, value in list(vectors.items()):
        if key != question:
            vectors[key] = value[:32]


@pytest.mark.parametrize(
    "tamper",
    [_tamper_none, _tamper_zero, _tamper_width],
    ids=["missing", "zero", "changed-width"],
)
async def test_a_resumed_run_whose_stored_vectors_cannot_be_replayed_measures_nothing_new(
    world: World, tamper: Any
) -> None:
    """Finished rounds are replayed from stored vectors without provider calls. A store that
    no longer replays cleanly turns the semantic term off instead of mixing a stale number
    with a fresh one."""
    import hashlib

    world.client.say("plan", Say(PLAN))
    world.client.say(
        ROUND_PURPOSE, Call(("mitosis",)), Say("note one"), Fail(), Call(("nuclei",)), Say("two")
    )
    world.client.say(SYNTHESIS_PURPOSE, Say("The report."))
    _index(world).table = {"mitosis": [passage("m1")], "nuclei": [passage("n1")]}
    run_id = await _start(world)
    collaborators = _collaborators(world, Embedder())
    with pytest.raises(ProviderError):
        await deep_research.execute(run_id, collaborators, final_attempt=False)
    question = hashlib.sha256(f"{world.settings.embedding_model}\0{QUERY}".encode()).hexdigest()
    async with world.database.session() as session:
        stored = await session.get(DeepResearchRun, run_id)
        assert stored is not None
        checkpoint: dict[str, Any] = dict(stored.checkpoint or {})
        assert checkpoint["rounds"][0]["coverage"] is not None
        vectors = dict(checkpoint["stop_embeddings"])
        tamper(vectors, question)
        checkpoint["stop_embeddings"] = vectors
        stored.checkpoint = checkpoint

    assert (await deep_research.execute(run_id, collaborators)).status == "completed"

    rounds = RunCheckpoint.from_json((await _run(world, run_id)).checkpoint).rounds
    assert len(rounds) >= 2
    assert all(record.coverage is None for record in rounds[1:])


# ------------------------------------------------------------- the hold runs out ---


async def _exhausted(*_: object) -> None:
    raise HoldExhaustedError("the hold cannot cover another call")


async def test_a_hold_that_cannot_pay_for_the_first_measurement_ends_the_research(
    world: World,
) -> None:
    world.client.say("plan", Say(PLAN))
    world.client.say(SYNTHESIS_PURPOSE, Say("The report."))
    run_id = await _start(world)

    async def unaffordable(text: str) -> Embedded:
        raise HoldExhaustedError("the hold cannot cover the measurement")

    collaborators = _collaborators(world)
    collaborators.embed = unaffordable

    assert (await deep_research.execute(run_id, collaborators)).status == "completed"

    run = await _run(world, run_id)
    assert run.stop_reason is DeepResearchStopReason.CREDIT_CEILING
    assert run.batches_completed == 0
    assert world.client.calls(ROUND_PURPOSE) == []  # no round began
    assert len(await _messages(world)) == 1


async def test_a_hold_that_cannot_pay_for_a_rounds_measurement_ends_after_that_round(
    world: World,
) -> None:
    _script_two_rounds(world)
    run_id = await _start(world)
    inner = Embedder()

    async def evidence_unaffordable(text: str) -> Embedded:
        # A stopping measurement of what the round read starts with its title; the
        # question and the search queries are affordable.
        if text.startswith("Title "):
            raise HoldExhaustedError("the hold cannot cover the measurement")
        return await inner(text)

    collaborators = _collaborators(world)
    collaborators.embed = evidence_unaffordable

    assert (await deep_research.execute(run_id, collaborators)).status == "completed"

    run = await _run(world, run_id)
    assert run.stop_reason is DeepResearchStopReason.CREDIT_CEILING
    assert run.batches_completed == 1
    assert _index(world).asked == ["mitosis"]


async def test_a_hold_that_cannot_pay_for_the_next_round_writes_the_report_from_what_was_found(
    world: World,
) -> None:
    world.client.say("plan", Say(PLAN))
    world.client.say(
        ROUND_PURPOSE, Call(("mitosis",)), Say("note one"), Call(("nuclei",), before=_exhausted)
    )
    world.client.say(SYNTHESIS_PURPOSE, Say("The report."))
    _index(world).table = {"mitosis": [passage("m1")], "nuclei": [passage("n1")]}
    run_id = await _start(world)

    assert (await deep_research.execute(run_id, _collaborators(world))).status == "completed"

    run = await _run(world, run_id)
    assert run.stop_reason is DeepResearchStopReason.CREDIT_CEILING
    assert run.batches_completed == 1
    assert [message.content for message in await _messages(world)] == ["The report."]


async def test_a_hold_that_cannot_pay_for_a_searchs_query_vector_ends_the_research(
    world: World,
) -> None:
    _script_two_rounds(world)
    run_id = await _start(world)
    inner = Embedder()

    async def second_search_unaffordable(text: str) -> Embedded:
        if text == "nuclei":
            raise HoldExhaustedError("the hold cannot cover the search")
        return await inner(text)

    collaborators = _collaborators(world)
    collaborators.embed = second_search_unaffordable

    assert (await deep_research.execute(run_id, collaborators)).status == "completed"

    run = await _run(world, run_id)
    assert run.stop_reason is DeepResearchStopReason.CREDIT_CEILING
    assert run.batches_completed == 1
    assert _index(world).asked == ["mitosis"]


async def test_a_run_that_outlives_its_hold_is_failed_and_its_hold_returned(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No action may outlive its hold: one still working when the hold's lifetime ends is a
    failure, with the hold given back, rather than work done after its credits were returned."""

    async def slow() -> None:
        await asyncio.sleep(5)

    world.client.say("plan", Say(PLAN, before=slow))
    run_id = await _start(world)
    before = world.buckets.credits_of(world.user.id)
    held = (await _entry(world, await _run(world, run_id))).held_credits
    monkeypatch.setattr(world.credits, "seconds_left", lambda reservation, at: 0.2)

    assert (await deep_research.execute(run_id, _collaborators(world))).status == "failed"

    run = await _run(world, run_id)
    assert run.status is DeepResearchStatus.FAILED
    assert (await _entry(world, run)).status is LedgerStatus.RELEASED
    assert world.buckets.credits_of(world.user.id) == before + held
    assert await _messages(world) == []


# ---------------------------------------------------------- the report and its ending ---


async def test_a_correction_the_provider_cannot_make_delivers_the_report_without_citations(
    world: World,
) -> None:
    world.client.say("plan", Say(PLAN))
    world.client.say(ROUND_PURPOSE, Call(("mitosis",)), Say("note one"))
    world.client.say(SYNTHESIS_PURPOSE, Say('Mitosis "has a further stage" [9].'), Fail())
    _index(world).table = {"mitosis": [passage("m1")]}
    run_id = await _start(world)

    assert (await deep_research.execute(run_id, _collaborators(world))).status == "completed"

    [report] = await _messages(world)
    assert report.content == 'Mitosis "has a further stage".'
    assert len(world.client.calls(SYNTHESIS_PURPOSE)) == 2  # the draft and its correction


async def test_a_run_resumed_under_a_lower_ceiling_reports_at_that_ceiling(world: World) -> None:
    """A deployment that lowered the ceiling while a run was between rounds: the run has already
    read that many, so it writes its report rather than reading further."""
    world.client.say("plan", Say(PLAN))
    world.client.say(ROUND_PURPOSE, Call(("mitosis",)), Say("note one"), Fail())
    world.client.say(SYNTHESIS_PURPOSE, Say("The report."))
    _index(world).table = {"mitosis": [passage("m1")]}
    run_id = await _start(world)
    collaborators = _collaborators(world)
    with pytest.raises(ProviderError):
        await deep_research.execute(run_id, collaborators, final_attempt=False)
    collaborators.settings = world.settings.model_copy(update={"deep_research_batch_ceiling": 1})

    assert (await deep_research.execute(run_id, collaborators)).status == "completed"

    run = await _run(world, run_id)
    assert run.stop_reason is DeepResearchStopReason.BATCH_CEILING
    assert run.batches_completed == 1


async def test_a_plan_with_no_angles_researches_the_question_itself(world: World) -> None:
    world.client.say("plan", Say('{"angles": []}'))
    world.client.say(ROUND_PURPOSE, Call(("mitosis",)), Say("note one"))
    world.client.say(SYNTHESIS_PURPOSE, Say("The report."))
    _index(world).table = {"mitosis": [passage("m1")]}
    run_id = await _start(world)

    assert (await deep_research.execute(run_id, _collaborators(world))).status == "completed"

    assert (await _run(world, run_id)).plan == {"angles": [QUERY]}


async def test_a_plan_with_too_many_angles_keeps_the_first(world: World) -> None:
    angles = [f"part {number}" for number in range(MAX_ANGLES + 2)]
    world.client.say("plan", Say(json.dumps({"angles": angles})))
    world.client.say(ROUND_PURPOSE, Call(("mitosis",)), Say("note one"))
    world.client.say(SYNTHESIS_PURPOSE, Say("The report."))
    _index(world).table = {"mitosis": [passage("m1")]}
    run_id = await _start(world)

    assert (await deep_research.execute(run_id, _collaborators(world))).status == "completed"

    assert (await _run(world, run_id)).plan == {"angles": angles[:MAX_ANGLES]}


async def _share(world: World) -> None:
    """The student shares the run's thread with a group of theirs."""
    async with world.database.session() as session:
        user = await session.get(User, world.user.id)
        thread = await session.get(Thread, world.thread_id)
        assert user is not None and thread is not None
        group = await study_groups.create_group(
            session, owner=user, subscription=world.subscription(), name="Biology", max_owned=1
        )
        await study_groups.share_thread(session, group, thread, user_id=user.id)


async def test_a_report_kept_from_a_thread_shared_since_ends_the_run_in_both_threads(
    world: World,
) -> None:
    """It searched while the thread was private, so the group is not shown what it found
    (§16.5.1): only the copy that holds the report is told which message it is."""
    _script_two_rounds(world)
    world.client.script[SYNTHESIS_PURPOSE] = [Say("The report.", before=lambda: _share(world))]
    run_id = await _start(world)

    assert (await deep_research.execute(run_id, _collaborators(world))).status == "completed"

    assert await _messages(world) == []
    message_id = (await _run(world, run_id)).message_id
    async with world.database.session() as session:
        report = await session.get(Message, message_id)
        assert report is not None
        copy = await session.get(Thread, report.thread_id)
        assert copy is not None
        assert copy.snapshot_of_thread_id == world.thread_id
        assert copy.user_id == world.user.id and copy.shared_thread_id is None
    ending = {
        key: event.data.get("message_id")
        for key, event in world.activity.published
        if event.data["status"] == "completed"
    }
    assert ending == {str(copy.id): str(message_id), str(world.thread_id): None}


async def test_a_thread_shared_during_the_delivery_waits_for_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether the report may be shown there is decided under the lock a share takes too, so the
    thread is still private when it lands."""
    _script_two_rounds(world)
    run_id = await _start(world)
    real_deliver = chat_service.deliver
    sharing: list[asyncio.Task[None]] = []

    async def deliver_while_a_share_waits(*args: Any, **kwargs: Any) -> Any:
        sharing.append(asyncio.create_task(_share(world)))
        await until_waiting_on_a_lock(world.database)
        return await real_deliver(*args, **kwargs)

    monkeypatch.setattr(chat_service, "deliver", deliver_while_a_share_waits)

    assert (await deep_research.execute(run_id, _collaborators(world))).status == "completed"

    await sharing[0]
    assert [message.content for message in await _messages(world)] == ["The report."]


async def test_a_run_requested_before_its_dial_was_recorded_takes_the_students_own(
    world: World,
) -> None:
    _script_two_rounds(world)
    world.client.script[ROUND_PURPOSE].append(Say("note three"))
    run_id = await _start(world)
    async with world.database.session() as session:
        stored = await session.get(DeepResearchRun, run_id)
        assert stored is not None
        stored.checkpoint = {**(stored.checkpoint or {}), "dial": None, "language": None}
        user = await session.get(User, world.user.id)
        assert user is not None
        dial, language = LEVELS.resolve(user.reasoning_default), user.preferred_language.value

    assert (await deep_research.execute(run_id, _collaborators(world))).status == "completed"

    checkpoint = RunCheckpoint.from_json((await _run(world, run_id)).checkpoint)
    assert (checkpoint.dial, checkpoint.language) == (dial, language)


class _Unreachable(RecordingStream):
    async def publish(self, key: str, event: Any) -> Any:
        raise ConnectionError("the stream is unreachable")


async def test_a_run_whose_streams_are_unreachable_still_completes_and_delivers(
    world: World,
) -> None:
    """Progress and the ending are courtesies on top of rows that already say the same thing."""
    _script_two_rounds(world)
    world.client.script[ROUND_PURPOSE].append(Say("note three"))
    run_id = await _start(world)
    collaborators = _collaborators(world)
    collaborators.stream = _Unreachable()  # type: ignore[assignment]
    collaborators.activity = _Unreachable()  # type: ignore[assignment]

    assert (await deep_research.execute(run_id, collaborators)).status == "completed"

    assert (await _run(world, run_id)).status is DeepResearchStatus.COMPLETED
    assert [message.content for message in await _messages(world)] == ["The report."]


async def test_a_second_cancel_keeps_the_first_requests_moment(world: World) -> None:
    moments: list[datetime | None] = []

    async def cancel_twice() -> None:
        for _ in range(2):
            assert await _cancel(world, run_id) is False  # a live executor will close it
            moments.append((await _run(world, run_id)).cancel_requested_at)

    world.client.say("plan", Say(PLAN))
    world.client.say(ROUND_PURPOSE, Call(("mitosis",), before=cancel_twice))
    _index(world).table = {"mitosis": [passage("m1")]}
    run_id = await _start(world)

    assert (await deep_research.execute(run_id, _collaborators(world))).status == "cancelled"

    assert moments[0] is not None and moments[0] == moments[1]


class _Undeliverable(RecordingNotifier):
    async def deliver(self, row: Notification, *, at: datetime) -> None:
        raise ConnectionError("push is unreachable")


async def test_a_task_launched_run_whose_hold_was_closed_reports_its_failure_durably(
    world: World,
) -> None:
    """The occurrence that launched it is gone and its push channel is down; the student's
    notification row says what happened all the same."""
    run_id = await _start(
        world,
        origin={
            "task_id": str(uuid.uuid4()),
            "task_run_id": str(uuid.uuid4()),
            "label": "Motivation",
        },
    )
    run = await _run(world, run_id)
    async with world.database.session() as session:
        entry = (
            await session.execute(
                select(CreditLedgerEntry).where(
                    CreditLedgerEntry.reservation_id == run.reservation_id
                )
            )
        ).scalar_one()
        entry.status = LedgerStatus.RELEASED
    collaborators = _collaborators(world)
    collaborators.notifier = _Undeliverable()  # type: ignore[assignment]

    assert (await deep_research.execute(run_id, collaborators)).status == "failed"

    async with world.database.session() as session:
        found = await session.execute(
            select(Notification).where(Notification.user_id == world.user.id)
        )
        [notice] = found.scalars().all()
    assert notice.payload["degraded"] is True
    assert notice.payload["task"] == "Motivation"
    assert world.client.requests == []


async def test_an_unreadable_run_whose_hold_was_already_closed_is_failed_without_a_release(
    world: World,
) -> None:
    run_id = await _start(world)
    run = await _run(world, run_id)
    async with world.database.session() as session:
        entry = (
            await session.execute(
                select(CreditLedgerEntry).where(
                    CreditLedgerEntry.reservation_id == run.reservation_id
                )
            )
        ).scalar_one()
        entry.status = LedgerStatus.RELEASED
        stored = await session.get(DeepResearchRun, run_id)
        assert stored is not None
        stored.checkpoint = {"version": 999}
    before = world.buckets.credits_of(world.user.id)

    assert (await deep_research.execute(run_id, _collaborators(world))).status == "failed"

    assert (await _run(world, run_id)).status is DeepResearchStatus.FAILED
    assert world.buckets.credits_of(world.user.id) == before


async def test_chinese_the_report_was_not_given_is_written_again_before_it_is_delivered(
    world: World,
) -> None:
    """§32.154: a word the model slipped into the report does not reach the thread. The call
    that writes it again is the run's own, under the report's purpose, and the student's cost."""
    _script_two_rounds(world)
    world.client.script[ROUND_PURPOSE].extend([Say("note three")])
    world.client.script[SYNTHESIS_PURPOSE] = [
        Say("The report 所以 holds. It ends here."),
        Say("therefore holds."),
    ]
    run_id = await _start(world)

    outcome = await deep_research.execute(run_id, _collaborators(world))

    assert outcome.status == "completed"
    [message] = await _messages(world)
    assert message.content == "The report therefore holds. It ends here."
    _, again = world.client.calls(SYNTHESIS_PURPOSE)
    assert again.messages[0].content == script_guard.REWRITE_INSTRUCTION
    assert QUERY in again.messages[1].content
    assert "[[PASSAGE]]\n所以 holds.\n[[END PASSAGE]]" in again.messages[1].content
    lines = await _lines(world, await _run(world, run_id))
    written = [line for line in lines if line.purpose == SYNTHESIS_PURPOSE]
    assert [line.attribution for line in written] == [Attribution.STUDENT] * 2
