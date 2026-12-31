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
from datetime import UTC, datetime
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
from eulen.inference.client import CostCeilingReachedError, InferenceRequest, ProviderError
from eulen.knowledge import retraction, retrieval
from eulen.knowledge.external.credibility import CredibilityStore
from eulen.knowledge.passages import RETRACTED_NOTE, Passage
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
from tests.eulen.knowledge.external.test_materialise import candidate, write_alone
from tests.eulen.knowledge.external.test_retracted_notice import _bookmark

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

    # Every search says which words were the student's, and whose names must stay out of it.
    assert _index(world).typed == {(run.thread_id, run.query)}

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
    # Every call made side by side is charged exactly once.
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


async def test_a_task_the_ceiling_has_no_room_for_ends_the_research_and_keeps_the_others_work(
    world: World,
) -> None:
    async def no_room() -> None:
        raise CostCeilingReachedError("this call does not fit under the 31-day ceiling")

    world.client.say("plan", plan(task(1, SEPARATE), task(2, NUCLEI)))
    world.client.research(SEPARATE, Call(("spindle",)), _note("The spindle pulls", SPINDLE))
    world.client.research(NUCLEI, Call(("envelope",), before=no_room))
    run_id = await _start(world)

    assert (await deep_research.execute(run_id, _collaborators(world))).status == "completed"

    run = await _run(world, run_id)
    assert run.stop_reason is DeepResearchStopReason.CREDIT_CEILING
    assert run.batches_completed == 1
    written = world.client.calls(SYNTHESIS_PURPOSE)[0].messages[-1].content
    assert f'"{SPINDLE.text}" [1]' in written
    assert "2. How nuclei form — not looked into yet" in written


async def test_a_next_plan_the_ceiling_has_no_room_for_writes_the_report(world: World) -> None:
    async def no_room() -> None:
        raise CostCeilingReachedError("this call does not fit under the 31-day ceiling")

    world.client.say("plan", plan(task(1, SEPARATE)), Say("{}", before=no_room))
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


# --------------------------------------------------- a paper retracted while a run goes on ---


@pytest.fixture
async def doubtful(world: World) -> Passage:
    """A stored paper the word "doubtful" finds, not known to be retracted."""
    (found,) = await write_alone(
        world.database,
        candidate("doi:10.1/doubtful", title="Doubtful", text="Chromatids glue themselves back."),
    )
    _index(world).table["doubtful"] = [found]
    return found


async def _retract(world: World) -> None:
    async with world.database.session() as session:
        await CredibilityStore().set_retracted(session, ["10.1/doubtful"], now=datetime.now(UTC))


async def test_what_one_search_learns_is_applied_to_one_beside_it_that_had_answered(
    world: World, doubtful: Passage, monkeypatch: pytest.MonkeyPatch
) -> None:
    descend = _index(world).descend

    async def learning(registry: Any, *, request: Any, **options: Any) -> retrieval.Grounding:
        if request.query == "spindle":
            await _retract(world)
        return await descend(registry, request=request, **options)

    monkeypatch.setattr(retrieval, "descend", learning)
    client = world.client
    client.say("plan", plan(task(1, SEPARATE)))
    client.research(SEPARATE, Call(("doubtful", "spindle")), _note("The spindle pulls", SPINDLE))

    await deep_research.execute(await _start(world), _collaborators(world, Embedder()))

    read = _text(client.asked_to_find(SEPARATE)[-1])
    assert SPINDLE.text in read
    assert doubtful.text not in read


async def test_a_paper_retracted_after_a_task_read_it_leaves_the_run_with_its_finding(
    world: World, doubtful: Passage
) -> None:
    """The task has read it and quotes it. Neither the record nor the report may."""
    client = world.client
    client.say("plan", plan(task(1, SEPARATE), task(2, NUCLEI)), next_tasks(task(3, ERRORS)))
    written = _note("They glue back", doubtful)
    written.before = lambda: _retract(world)
    client.research(SEPARATE, Call(("doubtful", "spindle")), written)
    client.research(NUCLEI, Call(("envelope",)), _note("It reassembles", ENVELOPE))
    run_id = await _start(world)

    await deep_research.execute(run_id, _collaborators(world, Embedder()))

    replanned = _text(client.calls(PLAN_PURPOSE)[1])
    report = _text(client.calls(SYNTHESIS_PURPOSE)[0])
    for request in (replanned, report):
        assert doubtful.text not in request
        assert "1. How chromosomes separate — looked into, no quoted finding" in request
    assert SPINDLE.text in report and ENVELOPE.text in report
    assert doubtful.chunk_id not in {
        p.chunk_id for p in (await _checkpoint(world, run_id)).passages
    }


async def test_a_paper_retracted_after_the_last_round_is_not_in_the_report(
    world: World, doubtful: Passage, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = world.client
    client.say("plan", plan(task(1, SEPARATE)))
    client.research(SEPARATE, Call(("doubtful", "spindle")), _note("They glue back", doubtful))
    write = deep_research._Execution._report

    async def later(run: Any) -> Any:
        assert doubtful.chunk_id in run.budget.gathered
        await _retract(world)
        return await write(run)

    monkeypatch.setattr(deep_research._Execution, "_report", later)

    await deep_research.execute(await _start(world), _collaborators(world, Embedder()))

    report = _text(client.calls(SYNTHESIS_PURPOSE)[0])
    assert doubtful.text not in report
    assert SPINDLE.text in report


async def test_a_saved_paper_retracted_after_it_was_found_reaches_the_report_saying_so(
    world: World, doubtful: Passage, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = world.client
    client.say("plan", plan(task(1, SEPARATE)))
    client.research(SEPARATE, Call(("doubtful", "spindle")), _note("They glue back", doubtful))
    write = deep_research._Execution._report

    async def later(run: Any) -> Any:
        assert not run.budget.gathered[doubtful.chunk_id].retracted
        await _bookmark(world.database, run.claimed.user_id, doubtful.document_id)
        await _retract(world)
        return await write(run)

    monkeypatch.setattr(deep_research._Execution, "_report", later)
    run_id = await _start(world)

    await deep_research.execute(run_id, _collaborators(world, Embedder()))

    report = _text(client.calls(SYNTHESIS_PURPOSE)[0])
    assert doubtful.text in report
    assert report.count(f", {RETRACTED_NOTE} — ") == 1
    # A run that resumes from here says it too.
    kept = (await _checkpoint(world, run_id)).passages
    assert {p.chunk_id for p in kept if p.retracted} == {doubtful.chunk_id}


@pytest.mark.parametrize("answers", [False, True])
async def test_a_run_that_cannot_check_its_evidence_goes_on(
    world: World, doubtful: Passage, monkeypatch: pytest.MonkeyPatch, answers: bool
) -> None:
    async def broken(*_: object, **__: object) -> set[uuid.UUID]:
        if answers:
            raise ConnectionError("the database is away")
        await asyncio.sleep(3600)
        return set()

    monkeypatch.setattr(deep_research, "CHECK_SECONDS", 0.05)
    monkeypatch.setattr(retraction, "withdrawn", broken)
    client = world.client
    client.say("plan", plan(task(1, SEPARATE)))
    client.research(SEPARATE, Call(("doubtful",)), _note("They glue back", doubtful))

    outcome = await deep_research.execute(await _start(world), _collaborators(world, Embedder()))

    assert outcome.status == "completed"
    assert doubtful.text in _text(client.calls(SYNTHESIS_PURPOSE)[0])


def test_a_round_is_never_wider_than_the_plan_is_told() -> None:
    assert f"at most {findings.TASKS_PER_ROUND}," in deep_research.PLANNING_INSTRUCTION
    assert f"at most {findings.TASKS_PER_ROUND}," in deep_research.REPLANNING_INSTRUCTION
