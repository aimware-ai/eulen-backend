"""A Deep Research run's activity trail (`eulen/agent/trail.py`), against real Postgres and the
doubles in `harness`.

What is pinned, each as the student would notice it broken:

- **The steps, in order, in the student's terms.** A plan, then per sub-question its searches,
  the sources it read and a note; the moment writing starts; then the delivered report as
  `delta`s ahead of `done`. Positions rise by one per step, and the stream and the stored trail
  say the same thing.
- **Nothing internal.** Every step carries exactly its kind's fields: no prompt, reasoning, model,
  tool, budget, score or identifier beyond the step's own.
- **Grouped, bounded, named once.** Every step of a task carries its sub-question; a document is
  named once however many passages of it, and however many tasks, read it.
- **A resumed run shows its work once.** Steps of the unfinished round it redoes are dropped from
  the store and, by a reset, from a live client — and a client that read a snapshot at any point
  and follows the stream from the start, ignoring what the snapshot accounts for, ends with
  exactly the stored trail.
- **A Cancel ends the trail where the run stopped**, and the ledger is settled as before.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from itertools import pairwise
from typing import Any

import pytest
from sqlalchemy import select

from config.base import AppSettings
from eulen.accounts.metering import CreditLedgerEntry, LedgerStatus
from eulen.accounts.models import User
from eulen.agent import deep_research, trail
from eulen.agent.checkpoint import RunCheckpoint
from eulen.agent.models import DeepResearchRun, DeepResearchStatus, DeepResearchTrailItem
from eulen.chat.models import Message
from eulen.chat.streaming import Event, EventKind
from eulen.data.engine import Database
from eulen.knowledge import retrieval
from eulen.services import skills as skill_library
from tests.conftest import CATALOGUED_CHAT_MODEL
from tests.eulen.agent.harness import (
    Call,
    Interrupt,
    Retrieval,
    Say,
    World,
    build_world,
    passage,
)

SEPARATES = "What does mitosis separate?"
FORMS = "How do the nuclei form?"
PLAN = json.dumps(
    {
        "angles": ["what mitosis separates", "how the nuclei form"],
        "tasks": [{"angle": 1, "question": SEPARATES}, {"angle": 2, "question": FORMS}],
    }
)
ONE_TASK_PLAN = json.dumps(
    {"angles": ["what mitosis separates"], "tasks": [{"angle": 1, "question": SEPARATES}]}
)
QUERY = "How does mitosis separate chromosomes?"
SUMMARY = "Mitosis separates the chromosomes of one nucleus into two."
FOUND_NOTE = (
    '- Mitosis divides a nucleus: "mitosis separates chromosomes into nuclei"\n'
    f"Missing: nothing\nSummary: {SUMMARY}"
)
UNSUPPORTED_NOTE = (
    "Nothing here quotes a source.\nMissing: how the nuclei form\n"
    "Summary: The nuclei form from the spindle, as every source agrees."
)
REPORT = "Mitosis separates chromosomes into two nuclei. " * 30
BOOK = uuid.uuid4()

FIELDS = {
    "plan": {"id", "seq", "round", "kind", "sub_question_id", "sub_questions"},
    "searching": {"id", "seq", "round", "kind", "sub_question_id", "query"},
    "source": {"id", "seq", "round", "kind", "sub_question_id", "title"},
    "note": {"id", "seq", "round", "kind", "sub_question_id", "text", "state"},
    "writing": {"id", "seq", "round", "kind", "sub_question_id"},
}


@pytest.fixture
async def world(
    database: Database, database_settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> World:
    built = await build_world(database, database_settings, deep_research_batch_ceiling=1)
    index = Retrieval()
    built.retrieval = index
    monkeypatch.setattr(retrieval, "descend", index.descend)
    return built


def _index(world: World) -> Retrieval:
    assert isinstance(world.retrieval, Retrieval)
    return world.retrieval


def _collaborators(world: World) -> deep_research.RunCollaborators:
    return deep_research.RunCollaborators(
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


async def _start(world: World) -> uuid.UUID:
    async with world.database.session() as session:
        user = await session.get(User, world.user.id)
        assert user is not None
        run = await deep_research.start(
            session,
            user=user,
            subscription=world.subscription(),
            thread_id=world.thread_id,
            query=QUERY,
            confirmed=True,
            credit_service=world.credits,
            client=world.client,  # type: ignore[arg-type]
            settings=world.settings,
            skills=skill_library.checked(()),
        )
        return run.id


async def _snapshot(world: World, run_id: uuid.UUID) -> trail.DeepResearchTrailResponse:
    async with world.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        assert run is not None
        return await trail.snapshot(session, run)


def _items(snapshot: trail.DeepResearchTrailResponse) -> list[dict[str, Any]]:
    return [item.model_dump(mode="json") for item in snapshot.items]


def _stream(world: World, run_id: uuid.UUID) -> list[Event]:
    return [event for key, event in world.stream.published if key == str(run_id)]


def _trail_events(events: list[Event]) -> list[Event]:
    return [
        event
        for event in events
        if event.kind in (EventKind.RESEARCH_TRAIL, EventKind.RESEARCH_TRAIL_RESET)
    ]


def _follow(held: list[dict[str, Any]], events: list[Event], *, after: int) -> list[dict[str, Any]]:
    """What a client holds after applying `events` past position `after` to `held`, as the
    contract says: an item is appended, a reset drops what it names."""
    steps = list(held)
    for event in _trail_events(events):
        if int(event.data["seq"]) <= after:
            continue
        if event.kind is EventKind.RESEARCH_TRAIL_RESET:
            steps = [step for step in steps if step["seq"] <= event.data["after_seq"]]
        else:
            steps.append(dict(event.data))
    return steps


def _script_two_tasks(world: World) -> None:
    world.client.say("plan", Say(PLAN))
    world.client.research(SEPARATES, Call(("mitosis",)), Say(FOUND_NOTE))
    world.client.research(FORMS, Call(("nuclei",)), Say(UNSUPPORTED_NOTE))
    world.client.say("deep_research_synthesis", Say(REPORT))
    book = passage("m1", document=BOOK)
    _index(world).table = {
        "mitosis": [book, replace(passage("m2", document=BOOK), document_title="Title m1")],
        "nuclei": [replace(passage("n1", document=BOOK), document_title="Title m1"), passage("n2")],
    }


# -------------------------------------------------------------------- the whole trail ---


async def test_a_run_shows_its_plan_searches_sources_notes_and_writing_in_order(
    world: World,
) -> None:
    _script_two_tasks(world)
    run_id = await _start(world)

    outcome = await deep_research.execute(run_id, _collaborators(world))

    assert outcome.status == "completed"
    stored = _items(await _snapshot(world, run_id))
    published = [dict(event.data) for event in _trail_events(_stream(world, run_id))]
    # What the stream said is what is kept, step for step.
    assert published == stored
    assert [step["seq"] for step in stored] == list(range(1, len(stored) + 1))
    assert len({step["id"] for step in stored}) == len(stored)

    plan, *work, writing = stored
    assert plan["kind"] == "plan" and plan["round"] == 1 and plan["sub_question_id"] is None
    assert plan["sub_questions"] == [
        {"id": "1", "text": "what mitosis separates"},
        {"id": "2", "text": "how the nuclei form"},
    ]
    assert writing == {**writing, "kind": "writing", "round": 1, "sub_question_id": None}

    # Each sub-question's steps, in its own order: searches, then sources, then its note.
    by_question: dict[str, list[dict[str, Any]]] = {}
    for step in work:
        assert step["round"] == 1
        by_question.setdefault(step["sub_question_id"], []).append(step)
    assert set(by_question) == {"1", "2"}
    for steps in by_question.values():
        kinds = [step["kind"] for step in steps]
        assert kinds[0] == "searching" and kinds[-1] == "note"
        assert set(kinds[1:-1]) <= {"source"}
    assert [s["query"] for s in by_question["1"] if s["kind"] == "searching"] == ["mitosis"]
    assert [s["query"] for s in by_question["2"] if s["kind"] == "searching"] == ["nuclei"]

    # A document is named once, however many passages and tasks read it.
    titles = sorted(step["title"] for step in work if step["kind"] == "source")
    assert titles == ["Title m1", "Title n2"]
    assert [s["title"] for s in by_question["2"] if s["kind"] == "source"][-1] == "Title n2"

    # The note's sentence is shown only over a finding a source supports.
    [supported] = [s for s in by_question["1"] if s["kind"] == "note"]
    [unsupported] = [s for s in by_question["2"] if s["kind"] == "note"]
    assert (supported["text"], supported["state"]) == (SUMMARY, "supported")
    assert (unsupported["text"], unsupported["state"]) == (None, "open")


async def test_no_step_carries_anything_internal(world: World) -> None:
    _script_two_tasks(world)
    run_id = await _start(world)

    await deep_research.execute(run_id, _collaborators(world))

    stored = _items(await _snapshot(world, run_id))
    for step in stored:
        assert set(step) == FIELDS[step["kind"]], step
    shown = json.dumps(stored, ensure_ascii=False)
    for internal in (
        CATALOGUED_CHAT_MODEL,
        "deep_research",
        "load_skill",
        "Find out:",
        "Missing:",
        "Summary:",
        "Course material",
        str(BOOK),
        deep_research.NOTE_INSTRUCTION[:40],
        "mitosis separates chromosomes into nuclei",  # a quotation is the report's, not a note's
    ):
        assert internal not in shown, internal
    # The document a source names is kept to name it once, and never sent.
    async with world.database.session() as session:
        documents = (
            await session.execute(
                select(DeepResearchTrailItem.document_id).where(
                    DeepResearchTrailItem.kind == "source"
                )
            )
        ).scalars()
        assert BOOK in set(documents)


async def test_the_report_streams_after_its_delivery_and_before_done(world: World) -> None:
    _script_two_tasks(world)
    run_id = await _start(world)

    await deep_research.execute(run_id, _collaborators(world))

    events = _stream(world, run_id)
    kinds = [event.kind for event in events]
    deltas = [index for index, kind in enumerate(kinds) if kind is EventKind.DELTA]
    assert len(deltas) > 1
    last_step = max(i for i, kind in enumerate(kinds) if kind is EventKind.RESEARCH_TRAIL)
    assert last_step < deltas[0] and deltas == list(range(deltas[0], deltas[-1] + 1))
    assert kinds[deltas[-1] + 1 :] == [EventKind.RESEARCH_PROGRESS, EventKind.DONE]
    async with world.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        assert run is not None and run.message_id is not None
        message = await session.get(Message, run.message_id)
        assert message is not None
    assert "".join(str(events[i].data["text"]) for i in deltas) == message.content == REPORT
    assert events[-1].data == {"message_id": str(run.message_id)}
    # The thread's activity stream carries progress only, as before.
    assert {event.kind for _, event in world.activity.published} == {EventKind.RESEARCH_PROGRESS}


def test_a_report_is_cut_into_fragments_that_join_back_into_it_whole() -> None:
    for text in ("", "short", REPORT, "يفصل الانقسام المتساوي الكروموسومات " * 40, "x" * 1_000):
        pieces = deep_research.fragments(text)
        assert "".join(pieces) == text
        assert all(pieces)
        for piece, following in pairwise(pieces):
            # No word is split between two fragments.
            assert piece[-1].isspace() or following[0].isspace()


# ------------------------------------------------------------------- resumption ---


async def test_a_resumed_run_shows_the_round_it_redoes_once(world: World) -> None:
    """The worker stops inside round one after its search and source were shown; the next one
    redoes the round. The store keeps one search and one source, the reset drops the first
    attempt's from a live client, and a client that read a snapshot before the stop, or during
    the redone round, follows the stream to exactly the stored trail."""
    snapshots: list[trail.DeepResearchTrailResponse] = []

    async def read_snapshot() -> None:
        snapshots.append(await _snapshot(world, run_id))

    world.client.say("plan", Say(ONE_TASK_PLAN))
    world.client.research(
        SEPARATES,
        Call(("mitosis",)),
        Interrupt(),
        Call(("mitosis",)),
        Say(FOUND_NOTE, before=read_snapshot),
    )
    world.client.say("deep_research_synthesis", Say(REPORT))
    _index(world).table = {"mitosis": [passage("m1", document=BOOK)]}
    run_id = await _start(world)
    collaborators = _collaborators(world)

    with pytest.raises(BaseException) as stopped:
        await deep_research.execute(run_id, collaborators)
    assert type(stopped.value).__name__ == "CancelledError"
    before_restart = await _snapshot(world, run_id)
    assert [step.kind for step in before_restart.items] == ["plan", "searching", "source"]
    async with world.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        assert run is not None
        assert RunCheckpoint.from_json(run.checkpoint).trail_seq == 1  # the plan was saved

    outcome = await deep_research.execute(run_id, collaborators)

    assert outcome.status == "completed"
    final = await _snapshot(world, run_id)
    stored = _items(final)
    assert [step["kind"] for step in stored] == ["plan", "searching", "source", "note", "writing"]
    assert [step["seq"] for step in stored] == [1, 5, 6, 7, 8]
    assert final.last_seq == 8
    events = _stream(world, run_id)
    [reset] = [event for event in events if event.kind is EventKind.RESEARCH_TRAIL_RESET]
    assert reset.data == {"seq": 4, "after_seq": 1}
    # A client following from the start, one that read before the stop, and one that read
    # during the redone round all end with the stored trail: no gap, nothing twice, no phantom.
    assert _follow([], events, after=0) == stored
    for snapshot in (before_restart, *snapshots):
        assert _follow(_items(snapshot), events, after=snapshot.last_seq) == stored


async def test_a_run_resumed_with_nothing_past_its_checkpoint_publishes_no_reset(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ending fails after the report was written and checkpointed: everything the trail
    shows is covered, so the retry drops nothing and resets nothing."""

    async def fail_the_ending(*_: Any, **__: Any) -> Any:
        raise RuntimeError("the connection dropped before the commit")

    _script_two_tasks(world)
    run_id = await _start(world)
    collaborators = _collaborators(world)
    real_settle = world.credits.settle
    monkeypatch.setattr(world.credits, "settle", fail_the_ending)
    with pytest.raises(RuntimeError):
        await deep_research.execute(run_id, collaborators, final_attempt=False)
    monkeypatch.setattr(world.credits, "settle", real_settle)
    before = _items(await _snapshot(world, run_id))

    assert (await deep_research.execute(run_id, collaborators)).status == "completed"

    assert _items(await _snapshot(world, run_id)) == before
    assert EventKind.RESEARCH_TRAIL_RESET not in {e.kind for e in _stream(world, run_id)}


# ------------------------------------------------------------------- cancellation ---


async def test_a_cancelled_run_ends_its_trail_where_it_stopped(world: World) -> None:
    async def cancel() -> None:
        async with world.database.session() as session:
            run = await session.get(DeepResearchRun, run_id, with_for_update=True)
            assert run is not None
            assert not await deep_research.request_cancel(
                world.credits, session, run, world.subscription()
            )

    world.client.say("plan", Say(ONE_TASK_PLAN))
    world.client.research(SEPARATES, Call(("mitosis",)), Say(FOUND_NOTE, before=cancel))
    _index(world).table = {"mitosis": [passage("m1", document=BOOK)]}
    run_id = await _start(world)

    outcome = await deep_research.execute(run_id, _collaborators(world))

    assert outcome.status == "cancelled"
    stored = _items(await _snapshot(world, run_id))
    assert [step["kind"] for step in stored] == ["plan", "searching", "source", "note"]
    events = _stream(world, run_id)
    assert EventKind.DELTA not in {event.kind for event in events}
    assert events[-1].kind is EventKind.STOPPED
    async with world.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        assert run is not None and run.status is DeepResearchStatus.CANCELLED
        entry = (
            await session.execute(
                select(CreditLedgerEntry).where(
                    CreditLedgerEntry.reservation_id == run.reservation_id
                )
            )
        ).scalar_one()
        assert entry.status is LedgerStatus.SETTLED
        assert entry.charged_credits is not None and entry.charged_credits > 0


async def test_an_unplanned_run_shows_its_work_against_the_question_as_a_whole(
    world: World,
) -> None:
    """A plan that could not be made leaves no plan step, and the run's work serves no single
    sub-question: its steps carry none, and its note no sub-question's state."""
    world.client.say("plan", Say("{}"))
    world.client.say("deep_research_round", Call(("mitosis",)), Say(FOUND_NOTE))
    world.client.say("deep_research_synthesis", Say(REPORT))
    _index(world).table = {"mitosis": [passage("m1", document=BOOK)]}
    run_id = await _start(world)

    await deep_research.execute(run_id, _collaborators(world))

    stored = _items(await _snapshot(world, run_id))
    assert [step["kind"] for step in stored] == ["searching", "source", "note", "writing"]
    assert all(step["sub_question_id"] is None for step in stored)
    assert stored[2]["state"] is None and stored[2]["text"] == SUMMARY


async def test_a_step_that_cannot_be_written_does_not_stop_the_research(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan's step fails to be written: the run goes on, and the trail it keeps has no hole
    in its positions, because the failed write gave none out."""
    _script_two_tasks(world)
    run_id = await _start(world)
    real = trail.describe
    failures = {"left": 1}

    def failing_once(row: DeepResearchTrailItem) -> trail.TrailItem | None:
        if failures["left"]:
            failures["left"] -= 1
            raise ConnectionError("the connection dropped")
        return real(row)

    monkeypatch.setattr(trail, "describe", failing_once)

    outcome = await deep_research.execute(run_id, _collaborators(world))

    assert outcome.status == "completed"
    stored = _items(await _snapshot(world, run_id))
    assert "plan" not in {step["kind"] for step in stored}
    assert [step["seq"] for step in stored] == list(range(1, len(stored) + 1))
    assert stored[-1]["kind"] == "writing"
