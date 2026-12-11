"""A Deep Research run as an investigation (§12.3): planned into bounded tasks, run at once,
re-planned from what they established, and reported with its gaps — against real Postgres and
the doubles in `harness`.

`test_run_lifecycle` pins that a run is durable, cancellable and settled once. This pins what it
does in between, and that the same guarantees hold when several tasks are in flight together.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest

from config.base import AppSettings
from eulen.accounts.ledger import ComputePurpose
from eulen.accounts.metering import LedgerStatus
from eulen.agent import deep_research, findings
from eulen.agent.checkpoint import RunCheckpoint
from eulen.agent.models import DeepResearchRun, DeepResearchStatus, DeepResearchStopReason
from eulen.agent.research_tools import SCHOLARLY_SOURCES
from eulen.agent.stopcondition import RunTermStatistics
from eulen.data.engine import Database
from eulen.inference.client import InferenceRequest, ProviderError
from eulen.inference.metered import HoldExhaustedError
from eulen.knowledge import retrieval
from eulen.knowledge.passages import Passage
from tests.eulen.agent.harness import (
    Call,
    Embedder,
    Fail,
    Interrupt,
    Retrieval,
    Say,
    World,
    build_world,
)
from tests.eulen.agent.test_run_lifecycle import (
    PLAN_PURPOSE,
    ROUND_PURPOSE,
    SYNTHESIS_PURPOSE,
    _cancel,
    _collaborators,
    _entry,
    _index,
    _lines,
    _messages,
    _run,
    _start,
    _student_credits,
)

ANGLES = ["How chromosomes separate", "How nuclei form", "What goes wrong"]
SEPARATE, NUCLEI, ERRORS = "What pulls chromatids apart?", "What rebuilds the envelope?", "Errors?"


def task(angle: int, question: str, **fields: Any) -> dict[str, Any]:
    return {"angle": angle, "question": question, **fields}


def plan(*tasks: dict[str, Any], angles: list[str] | None = None) -> Say:
    return Say(json.dumps({"angles": ANGLES if angles is None else angles, "tasks": list(tasks)}))


def next_tasks(*tasks: dict[str, Any], angles: list[str] | None = None) -> Say:
    return Say(json.dumps({"angles": angles or [], "tasks": list(tasks)}))


def source(text: str) -> Passage:
    """A source of its own saying exactly `text`."""
    return Passage(
        chunk_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_title=f"On: {text[:20]}",
        text=text,
        disclosure="peer-reviewed or preprint literature",
        score=1.0,
    )


SPINDLE = source("The spindle pulls sister chromatids apart at anaphase.")
COHESIN = source("Separase cleaves cohesin before the chromatids can move.")
ENVELOPE = source("The envelope reassembles around each chromosome set in telophase.")
LAMINS = source("Dephosphorylated lamins rebuild the nuclear lamina.")


@pytest.fixture
async def world(
    database: Database, database_settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> World:
    built = await build_world(
        database,
        database_settings,
        deep_research_query_budget=24,
        deep_research_search_result_budget=60,
    )
    index = Retrieval()
    index.table = {
        "spindle": [SPINDLE],
        "cohesin": [COHESIN],
        "envelope": [ENVELOPE],
        "lamins": [LAMINS],
        "aneuploidy": [],
    }
    built.retrieval = index
    monkeypatch.setattr(retrieval, "descend", index.descend)
    built.client.say(SYNTHESIS_PURPOSE, Say("The report."))
    return built


def _note(claim: str, found: Passage, missing: str = "nothing") -> Say:
    return Say(f'- {claim}: "{found.text}"\nMissing: {missing}')


def _text(request: InferenceRequest) -> str:
    return "\n".join(message.content for message in request.messages)


async def _checkpoint(world: World, run_id: uuid.UUID) -> RunCheckpoint:
    return RunCheckpoint.from_json((await _run(world, run_id)).checkpoint)


async def _settled_exactly(world: World, run_id: uuid.UUID) -> DeepResearchRun:
    """The run, having checked that what it charged is what its calls cost."""
    run = await _run(world, run_id)
    entry = await _entry(world, run)
    lines = await _lines(world, run)
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits == _student_credits(lines)
    assert entry.charged_credits <= entry.held_credits
    assert len({line.step_key for line in lines}) == len(lines)
    return run


# ----------------------------------------------------------------- the whole shape ---


async def test_a_run_investigates_in_parallel_replans_from_findings_and_reports_the_gaps(
    world: World,
) -> None:
    client = world.client
    client.say(
        "plan",
        plan(
            task(1, SEPARATE, look_for="spindle", boundary="the envelope", deliverable="a cause"),
            task(2, NUCLEI, look_for="envelope", scholarly_only=True),
        ),
        next_tasks(task(3, ERRORS), task(1, "Is cohesin cut first?")),
        next_tasks(task(2, "Do lamins matter?")),
    )
    client.research(SEPARATE, Call(("spindle",)), _note("The spindle pulls", SPINDLE))
    client.research(NUCLEI, Call(("envelope",)), _note("It reassembles", ENVELOPE))
    client.research(ERRORS, Call(("aneuploidy",)), Say("Missing: any source on errors"))
    client.research("Is cohesin cut first?", Call(("cohesin",)), _note("It is", COHESIN))
    client.research(
        "Do lamins matter?",
        Call(("lamins",)),
        Say(f'- They do: "{LAMINS.text}"\n- They glow: "lamins glow in the dark"'),
    )
    run_id = await _start(world)

    outcome = await deep_research.execute(run_id, _collaborators(world, Embedder()))

    assert outcome.status == "completed"
    run = await _settled_exactly(world, run_id)
    assert run.batches_completed == 3
    assert run.plan == {"angles": ANGLES}

    # Each task was told its own question, sources and boundary, and only that.
    first = client.asked_to_find(SEPARATE)[0]
    brief = first.messages[-1].content
    assert "Look for: spindle" in brief and "Leave to the others: the envelope" in brief
    assert "Bring back: a cause" in brief
    assert all(NUCLEI not in _text(request) for request in client.asked_to_find(SEPARATE))
    assert _index(world).eligible == {
        "spindle": None,
        "envelope": SCHOLARLY_SOURCES,
        "aneuploidy": None,
        "cohesin": None,
        "lamins": None,
    }

    # The second plan was made from the first round's findings, and the third saw the dead end.
    _, second, third = client.calls(PLAN_PURPOSE)
    assert second.messages[-1].content == deep_research.REPLANNING_INSTRUCTION
    assert "1. How chromosomes separate — supported by 1 source" in _text(second)
    assert "3. What goes wrong — not looked into yet" in _text(second)
    assert "aneuploidy (found nothing)" in _text(third)
    assert "Still missing: any source on errors" in _text(third)

    # The report has every passage, each checked finding cited to it, and the gap by name.
    written = client.calls(SYNTHESIS_PURPOSE)[0].messages[-1].content
    for found in (SPINDLE, COHESIN, ENVELOPE, LAMINS):
        assert found.text in written
    assert f'"{SPINDLE.text}" [1]' in written
    assert "1. How chromosomes separate — supported by 2 sources" in written
    assert "3. What goes wrong — looked into, no quoted finding" in written
    # What no source says was not passed on.
    assert "glow" not in written


async def test_the_tasks_of_a_round_are_in_flight_together(world: World) -> None:
    """Staged rather than timed: no task's first call answers until all three have been made, so
    a run that investigated one at a time would never finish the round."""
    arrived = 0
    everyone = asyncio.Event()

    async def wait_for_the_others() -> None:
        nonlocal arrived
        arrived += 1
        if arrived == 3:
            everyone.set()
        await asyncio.wait_for(everyone.wait(), timeout=20)

    world.client.say(
        "plan", plan(task(1, SEPARATE), task(2, NUCLEI), task(3, ERRORS)), next_tasks()
    )
    for question, query in ((SEPARATE, "spindle"), (NUCLEI, "envelope"), (ERRORS, "cohesin")):
        world.client.research(question, Call((query,), before=wait_for_the_others), Say("Done."))
    run_id = await _start(world)

    assert (
        await deep_research.execute(run_id, _collaborators(world, Embedder()))
    ).status == "completed"

    assert arrived == 3
    # Every call made side by side is held for and charged exactly once.
    run = await _settled_exactly(world, run_id)
    lines = await _lines(world, run)
    assert len([line for line in lines if line.purpose == ROUND_PURPOSE]) == len(
        world.client.calls(ROUND_PURPOSE)
    )
    searched = [line for line in lines if line.purpose == ComputePurpose.EMBEDDING.value]
    assert len(searched) >= 3


async def test_a_later_task_reads_the_record_and_not_another_tasks_conversation(
    world: World,
) -> None:
    world.client.say(
        "plan", plan(task(1, SEPARATE)), next_tasks(task(1, "And then?")), next_tasks()
    )
    world.client.research(SEPARATE, Call(("spindle",)), _note("The spindle pulls", SPINDLE))
    world.client.research("And then?", Say("Missing: nothing"))
    run_id = await _start(world)

    await deep_research.execute(run_id, _collaborators(world))

    opening = world.client.asked_to_find("And then?")[0]
    assert f'The spindle pulls: "{SPINDLE.text}"' in _text(opening)
    assert all(message.role.value in ("system", "user") for message in opening.messages)
    # Calls of the run share everything up to the question, so it is read from cache.
    planned = world.client.calls(PLAN_PURPOSE)[0]
    assert opening.messages[: len(planned.messages) - 1] == planned.messages[:-1]


# ------------------------------------------------------------------- deciding where ---


async def test_a_plan_for_the_next_round_that_sets_nothing_does_not_end_the_research(
    world: World,
) -> None:
    """No model decides that a run has read enough (§12.3): a plan with no tasks leaves the open
    sub-questions as the next ones."""
    world.client.say("plan", plan(task(1, SEPARATE)), next_tasks())
    world.client.research(SEPARATE, Call(("spindle",)), _note("The spindle pulls", SPINDLE))
    world.client.say(ROUND_PURPOSE, Say("Missing: everything"))
    run_id = await _start(world)

    await deep_research.execute(run_id, _collaborators(world))

    run = await _run(world, run_id)
    assert run.batches_completed == 3
    assert run.stop_reason is DeepResearchStopReason.BATCH_CEILING
    second = [
        done.task.angle for done in (await _checkpoint(world, run_id)).tasks if done.round == 2
    ]
    assert second == [2, 3, 1]  # never looked into first, then the one with one source


async def test_a_next_plan_the_provider_could_not_make_leaves_the_gaps_as_the_plan(
    world: World,
) -> None:
    world.client.say("plan", plan(task(1, SEPARATE)), Fail())
    world.client.research(SEPARATE, Call(("spindle",)), _note("The spindle pulls", SPINDLE))
    world.client.say(ROUND_PURPOSE, Say("Missing: everything"))
    run_id = await _start(world)

    assert (await deep_research.execute(run_id, _collaborators(world))).status == "completed"

    assert (await _run(world, run_id)).batches_completed == 3


async def test_a_sub_question_the_evidence_raises_joins_the_plan(world: World) -> None:
    raised = "Is cohesin cut first?"
    world.client.say(
        "plan",
        plan(task(1, SEPARATE), angles=ANGLES[:1]),
        next_tasks(task(2, "When is cohesin cut?"), angles=[raised]),
        next_tasks(),
    )
    world.client.research(SEPARATE, Call(("spindle",)), _note("The spindle pulls", SPINDLE))
    world.client.research("When is cohesin cut?", Call(("cohesin",)), _note("Early", COHESIN))
    world.client.say(ROUND_PURPOSE, Say("Missing: nothing"))
    run_id = await _start(world)

    await deep_research.execute(run_id, _collaborators(world))

    assert (await _run(world, run_id)).plan == {"angles": [ANGLES[0], raised]}
    written = world.client.calls(SYNTHESIS_PURPOSE)[0].messages[-1].content
    assert f"2. {raised} — supported by 1 source" in written


async def test_evidence_that_repeats_itself_does_not_end_a_run_with_a_question_unopened(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The statistic says the evidence is saturated from the start; the run still looks into
    every sub-question before it believes it."""
    monkeypatch.setattr(RunTermStatistics, "satisfied", lambda self, weights: True)
    world.client.say(
        "plan",
        plan(task(1, SEPARATE), angles=ANGLES[:2]),
        next_tasks(task(2, NUCLEI), task(1, "Is cohesin cut first?")),
    )
    world.client.research(SEPARATE, Call(("spindle",)), _note("The spindle pulls", SPINDLE))
    world.client.research("Is cohesin cut first?", Call(("cohesin",)), _note("It is", COHESIN))
    world.client.research(
        NUCLEI,
        Call(("envelope", "lamins")),
        Say(f'- One: "{ENVELOPE.text}"\n- Two: "{LAMINS.text}"'),
    )
    run_id = await _start(world)

    await deep_research.execute(run_id, _collaborators(world))

    run = await _run(world, run_id)
    assert run.stop_reason is DeepResearchStopReason.SATURATED
    assert run.batches_completed == 2


# ------------------------------------------------------------ when part of it fails ---


async def test_one_tasks_failure_costs_that_task_and_not_its_round(world: World) -> None:
    world.client.say(
        "plan", plan(task(1, SEPARATE), task(2, NUCLEI)), next_tasks(task(2, NUCLEI)), next_tasks()
    )
    world.client.research(SEPARATE, Call(("spindle",)), _note("The spindle pulls", SPINDLE))
    world.client.research(NUCLEI, Fail(), Call(("envelope",)), _note("It reassembles", ENVELOPE))
    world.client.say(ROUND_PURPOSE, Say("Missing: nothing"))
    run_id = await _start(world)

    outcome = await deep_research.execute(run_id, _collaborators(world), final_attempt=False)

    assert outcome.status == "completed"
    records = (await _checkpoint(world, run_id)).tasks
    assert [(done.round, done.task.question, done.finished) for done in records[:3]] == [
        (1, SEPARATE, True),
        (1, NUCLEI, False),
        (2, NUCLEI, True),  # the same question may be asked again: nothing answered it
    ]
    assert _index(world).asked.count("spindle") == 1
    await _settled_exactly(world, run_id)


async def test_a_round_in_which_every_task_failed_is_retried_without_planning_again(
    world: World,
) -> None:
    world.client.say("plan", plan(task(1, SEPARATE), task(2, NUCLEI)), next_tasks())
    world.client.research(SEPARATE, Fail(), Call(("spindle",)), _note("It pulls", SPINDLE))
    world.client.research(NUCLEI, Fail(), Call(("envelope",)), _note("It forms", ENVELOPE))
    world.client.say(ROUND_PURPOSE, Say("Missing: nothing"))
    run_id = await _start(world)
    collaborators = _collaborators(world)

    with pytest.raises(ProviderError):
        await deep_research.execute(run_id, collaborators, final_attempt=False)

    waiting = await _checkpoint(world, run_id)
    assert (waiting.rounds_done, waiting.tasks) == (0, [])
    assert [pending.question for pending in waiting.pending] == [SEPARATE, NUCLEI]

    assert (await deep_research.execute(run_id, collaborators)).status == "completed"

    plans = world.client.calls(PLAN_PURPOSE)
    assert sum(deep_research.PLANNING_INSTRUCTION in _text(request) for request in plans) == 1
    assert sorted(_index(world).asked[:2]) == ["envelope", "spindle"]
    await _settled_exactly(world, run_id)


async def test_a_worker_stopped_while_planning_the_next_round_resumes_with_its_findings(
    world: World,
) -> None:
    world.client.say(
        "plan", plan(task(1, SEPARATE)), Interrupt(), next_tasks(task(2, NUCLEI)), next_tasks()
    )
    world.client.research(SEPARATE, Call(("spindle",)), _note("The spindle pulls", SPINDLE))
    world.client.research(NUCLEI, Call(("envelope",)), _note("It reassembles", ENVELOPE))
    world.client.say(ROUND_PURPOSE, Say("Missing: nothing"))
    run_id = await _start(world)
    collaborators = _collaborators(world)

    with pytest.raises(asyncio.CancelledError):
        await deep_research.execute(run_id, collaborators)
    assert (await deep_research.execute(run_id, collaborators)).status == "completed"

    assert len(world.client.asked_to_find(SEPARATE)) == 2  # its search and its note, once
    assert _index(world).asked[:2] == ["spindle", "envelope"]
    opening = world.client.asked_to_find(NUCLEI)[0]
    assert SPINDLE.text in _text(opening)


async def test_a_worker_stopped_mid_round_stops_every_task(world: World) -> None:
    world.client.say("plan", plan(task(1, SEPARATE), task(2, NUCLEI)), next_tasks())
    world.client.research(SEPARATE, Interrupt(), Say("Missing: nothing"))
    world.client.research(NUCLEI, Call(("envelope",)), _note("It reassembles", ENVELOPE))
    world.client.say(ROUND_PURPOSE, Say("Missing: nothing"))
    run_id = await _start(world)
    collaborators = _collaborators(world)

    with pytest.raises(asyncio.CancelledError):
        await deep_research.execute(run_id, collaborators)

    stopped = await _run(world, run_id)
    assert stopped.status is DeepResearchStatus.RUNNING and stopped.lease_token is None
    assert stopped.batches_completed == 0
    assert (await deep_research.execute(run_id, collaborators)).status == "completed"


async def test_a_cancel_during_a_round_ends_every_task_at_its_next_step(world: World) -> None:
    both = asyncio.Event()

    async def cancel_once_both_run() -> None:
        both.set()
        await _cancel(world, run_id)

    async def until_both_run() -> None:
        await asyncio.wait_for(both.wait(), timeout=20)

    world.client.say("plan", plan(task(1, SEPARATE), task(2, NUCLEI)))
    world.client.research(SEPARATE, Call(("spindle",), before=cancel_once_both_run), Say("x"))
    world.client.research(NUCLEI, Call(("envelope",), before=until_both_run), Say("x"))
    run_id = await _start(world)

    assert (await deep_research.execute(run_id, _collaborators(world))).status == "cancelled"

    # The two calls in flight finished and are charged; neither task took another step.
    assert len(world.client.calls(ROUND_PURPOSE)) == 2
    assert await _messages(world) == []
    run = await _settled_exactly(world, run_id)
    lines = await _lines(world, run)
    assert len([line for line in lines if line.purpose == ROUND_PURPOSE]) == 2


async def test_a_task_the_hold_cannot_cover_ends_the_research_and_keeps_the_others_work(
    world: World,
) -> None:
    async def unaffordable() -> None:
        raise HoldExhaustedError("the hold cannot cover another call")

    world.client.say("plan", plan(task(1, SEPARATE), task(2, NUCLEI)))
    world.client.research(SEPARATE, Call(("spindle",)), _note("The spindle pulls", SPINDLE))
    world.client.research(NUCLEI, Call(("envelope",), before=unaffordable))
    run_id = await _start(world)

    assert (await deep_research.execute(run_id, _collaborators(world))).status == "completed"

    run = await _run(world, run_id)
    assert run.stop_reason is DeepResearchStopReason.CREDIT_CEILING
    assert run.batches_completed == 1
    written = world.client.calls(SYNTHESIS_PURPOSE)[0].messages[-1].content
    assert f'"{SPINDLE.text}" [1]' in written
    assert "2. How nuclei form — not looked into yet" in written


async def test_a_next_plan_the_hold_cannot_cover_writes_the_report(world: World) -> None:
    async def unaffordable() -> None:
        raise HoldExhaustedError("the hold cannot cover another call")

    world.client.say("plan", plan(task(1, SEPARATE)), Say("{}", before=unaffordable))
    world.client.research(SEPARATE, Call(("spindle",)), _note("The spindle pulls", SPINDLE))
    run_id = await _start(world)

    assert (await deep_research.execute(run_id, _collaborators(world))).status == "completed"

    run = await _run(world, run_id)
    assert run.stop_reason is DeepResearchStopReason.CREDIT_CEILING
    assert run.batches_completed == 1
    assert [message.content for message in await _messages(world)] == ["The report."]


# ------------------------------------------------------------------ the allowances ---


async def test_a_round_runs_no_more_tasks_than_it_has_searches_for(
    database: Database, database_settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = await build_world(database, database_settings, deep_research_query_budget=2)
    index = Retrieval()
    index.table = {"spindle": [SPINDLE], "envelope": [ENVELOPE]}
    built.retrieval = index
    monkeypatch.setattr(retrieval, "descend", index.descend)
    built.client.say("plan", plan(task(1, SEPARATE), task(2, NUCLEI)))
    built.client.research(SEPARATE, Call(("spindle",)), _note("The spindle pulls", SPINDLE))
    built.client.research(NUCLEI, Call(("envelope",)), _note("It reassembles", ENVELOPE))
    built.client.say(SYNTHESIS_PURPOSE, Say("The report."))
    run_id = await _start(built)

    await deep_research.execute(run_id, _collaborators(built))

    run = await _run(built, run_id)
    assert run.stop_reason is DeepResearchStopReason.SEARCH_CEILING
    assert [done.round for done in (await _checkpoint(built, run_id)).tasks] == [1, 2]
    assert index.asked == ["spindle", "envelope"]
    # The task left over was run as planned; nothing was paid to plan it again.
    assert len(built.client.calls(PLAN_PURPOSE)) == 1


async def test_a_resumed_runs_steps_are_held_for_again(world: World) -> None:
    """A resumed executor counts its steps from one. Named by that count alone, its holds met
    the ones the attempt before it had landed, and extended nothing."""
    world.client.say("plan", plan(task(1, SEPARATE)), next_tasks())
    world.client.research(
        SEPARATE, Call(("spindle",)), Fail(), Call(("cohesin",)), _note("Cut", COHESIN)
    )
    world.client.say(ROUND_PURPOSE, Say("Missing: nothing"))
    run_id = await _start(world)
    collaborators = _collaborators(world)
    with pytest.raises(ProviderError):
        await deep_research.execute(run_id, collaborators, final_attempt=False)

    assert (await deep_research.execute(run_id, collaborators)).status == "completed"

    await _settled_exactly(world, run_id)


def test_a_round_is_never_wider_than_the_plan_is_told() -> None:
    assert f"at most {findings.TASKS_PER_ROUND}," in deep_research.PLANNING_INSTRUCTION
    assert f"at most {findings.TASKS_PER_ROUND}," in deep_research.REPLANNING_INSTRUCTION
