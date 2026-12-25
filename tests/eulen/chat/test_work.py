"""A conversation's work record (§8.6.1, §32.123): what the evaluator may change, and what it
may not.

The record is what keeps a student's objective and requirements authoritative across sessions,
so the rules that keep it honest are enforced in code (`work.apply`) rather than asked of the
model: the objective and the requirements come from the student's own words, a requirement is
met only on the words of an answer that delivered it, and nothing the evaluator proposes can
delete or reword one. Every test here holds one of those rules against a proposal that breaks
it, and none needs a database or a model.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import cast

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import Language
from eulen.accounts.pricing import holds
from eulen.chat import work
from eulen.chat.models import Message as MessageRow
from eulen.chat.models import MessageRole
from eulen.chat.work import (
    CriterionStatus,
    MilestoneStatus,
    Origin,
    ProposedCriterion,
    ProposedNote,
    ProposedObjective,
    Record,
    StatusChange,
    WorkUpdate,
)
from eulen.inference.context import Profile, Turn, assemble
from eulen.inference.tokens import count_text
from eulen.inference.wire import Message

THREAD = uuid.uuid4()

GOAL = "I need to write a 3,000 word essay on the causes of the 1929 crash"
LENGTH = "it has to be 3,000 words and use Chicago footnotes"
DELIVERED = "Here is the complete draft, 3,012 words, with Chicago footnotes throughout."
PLAN = "I will write the draft next, keeping to Chicago footnotes."


def _row(role: MessageRole, content: str, sequence: int) -> MessageRow:
    return MessageRow(
        id=uuid.uuid4(),
        thread_id=THREAD,
        parent_message_id=None,
        role=role,
        content=content,
        branch_root_id=uuid.uuid4(),
        sequence=sequence,
    )


def _conversation(*contents: str) -> list[work.Shown]:
    """Alternating student messages and answers, numbered as the evaluator sees them."""
    rows = [
        _row(MessageRole.USER if index % 2 == 0 else MessageRole.ASSISTANT, content, index)
        for index, content in enumerate(contents)
    ]
    return work.numbered(rows)


def _with_goal() -> tuple[Record, list[work.Shown]]:
    """A record whose objective and one student requirement were set from message 1."""
    shown = _conversation(f"{GOAL}, and {LENGTH}.", PLAN, "ok, go ahead", DELIVERED)
    applied = work.apply(
        Record(),
        WorkUpdate(
            objective=ProposedObjective(
                text="A 3,000-word essay on the 1929 crash", message=1, quote=GOAL
            ),
            add_criteria=[
                ProposedCriterion(
                    text="3,000 words with Chicago footnotes",
                    origin=Origin.STUDENT,
                    message=1,
                    quote=LENGTH,
                ),
            ],
        ),
        shown,
    )
    assert applied.refused == 0
    return applied.record, shown


# ------------------------------------------------------------ the objective ---


def test_the_objective_is_set_from_the_students_own_words() -> None:
    record, _ = _with_goal()

    assert record.objective is not None
    assert record.objective.text == "A 3,000-word essay on the 1929 crash"
    assert record.objective.quote == GOAL


@pytest.mark.parametrize(
    ("message", "quote"),
    [
        (2, PLAN),  # an answer is Eulen's words, never the student's goal
        (1, "I want to write a thesis on monetary policy"),  # not in the message cited
        (9, GOAL),  # no such message in the window
        (1, "essay"),  # too short to prove anything
        (1, None),
    ],
    ids=["from-an-answer", "invented-quote", "missing-message", "too-short", "no-quote"],
)
def test_an_objective_the_messages_do_not_prove_is_refused(message: int, quote: str | None) -> None:
    shown = _conversation(f"{GOAL}.", PLAN)
    applied = work.apply(
        Record(),
        WorkUpdate(
            objective=ProposedObjective(text="Something", message=message, quote=quote or "")
        ),
        shown,
    )

    assert applied.record.objective is None
    assert applied.refused == 1


def test_a_quotation_is_found_whatever_its_case_spacing_and_quotation_marks() -> None:
    shown = _conversation(f"{GOAL}.", PLAN)
    quote = "“  i NEED to write a 3,000 word   essay ”"
    applied = work.apply(
        Record(),
        WorkUpdate(objective=ProposedObjective(text="An essay", message=1, quote=quote)),
        shown,
    )

    assert applied.record.objective is not None


def test_the_objective_is_replaced_only_by_a_later_student_message() -> None:
    record, shown = _with_goal()
    earlier = work.apply(
        record,
        WorkUpdate(
            objective=ProposedObjective(text="Reworded by the evaluator", message=1, quote=GOAL)
        ),
        shown,
    )
    assert earlier.refused == 1
    assert earlier.record.objective == record.objective

    changed = _conversation(
        f"{GOAL}, and {LENGTH}.",
        PLAN,
        "ok, go ahead",
        DELIVERED,
        "Actually I now need a 1,500 word report on the crash instead",
    )
    later = work.apply(
        record,
        WorkUpdate(
            objective=ProposedObjective(
                text="A 1,500-word report on the crash",
                message=5,
                quote="I now need a 1,500 word report",
            )
        ),
        changed,
    )
    assert later.refused == 0
    assert later.record.objective is not None
    assert later.record.objective.text == "A 1,500-word report on the crash"


def test_an_objective_set_behind_the_window_is_replaced_by_any_student_message_in_it() -> None:
    """On every refresh after the first, the message that set the objective is no longer shown;
    a student message in the window is later than it by construction."""
    record, _ = _with_goal()
    newer = _conversation("Now I want a podcast script on the crash instead", "Sure.")
    applied = work.apply(
        record,
        WorkUpdate(
            objective=ProposedObjective(
                text="A podcast script on the crash", message=1, quote="I want a podcast script"
            )
        ),
        newer,
    )

    assert applied.record.objective is not None
    assert applied.record.objective.text == "A podcast script on the crash"


# ------------------------------------------------------------ the requirements ---


def test_a_student_requirement_needs_the_students_words_and_a_derived_one_does_not() -> None:
    record, shown = _with_goal()
    applied = work.apply(
        record,
        WorkUpdate(
            add_criteria=[
                ProposedCriterion(
                    text="Due Friday", origin=Origin.STUDENT, message=1, quote="it is due on Friday"
                ),
                ProposedCriterion(text="Cover at least three causes", origin=Origin.EULEN),
            ]
        ),
        shown,
    )

    assert applied.refused == 1
    assert [c.text for c in applied.record.criteria] == [
        "3,000 words with Chicago footnotes",
        "Cover at least three causes",
    ]
    assert applied.record.criteria[1].origin is Origin.EULEN
    assert applied.record.criteria[1].message_id is None


def test_a_requirement_already_recorded_is_not_added_twice() -> None:
    record, shown = _with_goal()
    applied = work.apply(
        record,
        WorkUpdate(
            add_criteria=[
                ProposedCriterion(text="3,000 WORDS with  Chicago footnotes", origin=Origin.EULEN)
            ]
        ),
        shown,
    )

    assert applied.refused == 1
    assert len(applied.record.criteria) == 1


def test_the_requirements_stop_at_their_bound() -> None:
    record, shown = _with_goal()
    proposals = [
        ProposedCriterion(text=f"Requirement number {index}", origin=Origin.EULEN)
        for index in range(work.MAX_CRITERIA)
    ]
    applied = work.apply(record, WorkUpdate(add_criteria=proposals), shown)

    assert len(applied.record.criteria) == work.MAX_CRITERIA
    assert applied.refused == 1


def test_nothing_the_evaluator_answers_can_delete_or_reword_a_requirement() -> None:
    """Structural: the evaluator's answer has no field through which either could be said."""
    assert set(WorkUpdate.model_fields) == {
        "objective",
        "add_criteria",
        "criteria_status",
        "add_milestones",
        "milestone_status",
        "decisions",
        "set_aside",
        "open_questions",
        "next_step",
    }
    record, shown = _with_goal()
    before = [(c.key, c.text) for c in record.criteria]
    applied = work.apply(
        record,
        WorkUpdate(criteria_status=[StatusChange(key=1, status="deleted")]),
        shown,
    )
    assert [(c.key, c.text) for c in applied.record.criteria] == before
    assert applied.refused == 1


def test_a_requirement_is_met_only_on_the_words_of_an_answer_that_delivered_it() -> None:
    record, shown = _with_goal()

    from_student = work.apply(
        record,
        WorkUpdate(criteria_status=[StatusChange(key=1, status="met", message=1, quote=LENGTH)]),
        shown,
    )
    invented = work.apply(
        record,
        WorkUpdate(
            criteria_status=[
                StatusChange(
                    key=1, status="met", message=4, quote="the essay is finished and perfect"
                )
            ]
        ),
        shown,
    )
    delivered = work.apply(
        record,
        WorkUpdate(
            criteria_status=[
                StatusChange(
                    key=1, status="met", message=4, quote="the complete draft, 3,012 words"
                )
            ]
        ),
        shown,
    )

    assert from_student.refused == invented.refused == 1
    assert from_student.record.criteria[0].status is CriterionStatus.OPEN
    assert invented.record.criteria[0].status is CriterionStatus.OPEN
    assert delivered.refused == 0
    met = delivered.record.criteria[0]
    assert met.status is CriterionStatus.MET
    assert met.evidence is not None
    assert met.evidence.message_id == shown[3].row.id


def test_dropping_or_reopening_a_requirement_is_the_students_to_say() -> None:
    record, shown = _with_goal()
    by_answer = work.apply(
        record,
        WorkUpdate(
            criteria_status=[
                StatusChange(
                    key=1, status="dropped", message=4, quote="the complete draft, 3,012 words"
                )
            ]
        ),
        shown,
    )
    assert by_answer.record.criteria[0].status is CriterionStatus.OPEN

    said = _conversation(
        f"{GOAL}, and {LENGTH}.",
        PLAN,
        "forget the footnotes, my tutor says they are optional",
    )
    dropped = work.apply(
        record,
        WorkUpdate(
            criteria_status=[
                StatusChange(key=1, status="dropped", message=3, quote="forget the footnotes")
            ]
        ),
        said,
    )
    assert dropped.record.criteria[0].status is CriterionStatus.DROPPED


def test_the_record_is_complete_only_when_every_requirement_is_settled_and_one_was_met() -> None:
    record, shown = _with_goal()
    assert not record.complete()

    met = work.apply(
        record,
        WorkUpdate(
            criteria_status=[
                StatusChange(
                    key=1, status="met", message=4, quote="with Chicago footnotes throughout"
                )
            ]
        ),
        shown,
    ).record
    assert met.complete()

    more = work.apply(
        met,
        WorkUpdate(add_criteria=[ProposedCriterion(text="A bibliography", origin=Origin.EULEN)]),
        shown,
    ).record
    assert not more.complete()

    assert not Record().complete()


# ------------------------------------------------------------ stages and notes ---


def test_a_stage_is_done_only_on_the_words_of_an_answer() -> None:
    record, shown = _with_goal()
    staged = work.apply(record, WorkUpdate(add_milestones=["Outline", "Draft", "Outline"]), shown)
    assert [m.text for m in staged.record.milestones] == ["Outline", "Draft"]
    assert staged.refused == 1
    draft = staged.record.milestones[1].key

    claimed = work.apply(
        staged.record,
        WorkUpdate(
            milestone_status=[
                StatusChange(key=draft, status="done", message=3, quote="ok, go ahead")
            ]
        ),
        shown,
    )
    assert claimed.record.milestones[1].status is MilestoneStatus.PENDING

    done = work.apply(
        staged.record,
        WorkUpdate(
            milestone_status=[
                StatusChange(
                    key=draft, status="done", message=4, quote="Here is the complete draft"
                )
            ]
        ),
        shown,
    )
    assert done.record.milestones[1].status is MilestoneStatus.DONE

    active = work.apply(
        staged.record,
        WorkUpdate(milestone_status=[StatusChange(key=draft, status="active")]),
        shown,
    )
    assert active.record.milestones[1].status is MilestoneStatus.ACTIVE


def test_keys_are_never_reused_across_requirements_and_stages() -> None:
    record, shown = _with_goal()
    applied = work.apply(
        record,
        WorkUpdate(
            add_milestones=["Outline"],
            add_criteria=[ProposedCriterion(text="A bibliography", origin=Origin.EULEN)],
        ),
        shown,
    ).record
    keys = [c.key for c in applied.criteria] + [m.key for m in applied.milestones]

    assert len(keys) == len(set(keys))
    assert applied.next_key == max(keys) + 1


def test_decisions_need_a_message_in_the_window_and_keep_their_newest() -> None:
    record, shown = _with_goal()
    nowhere = work.apply(
        record,
        WorkUpdate(decisions=[ProposedNote(text="Focus on margin buying", message=40)]),
        shown,
    )
    assert nowhere.refused == 1
    assert nowhere.record.decisions == []

    many = [
        ProposedNote(text=f"Decision {index}", reason="because", message=1)
        for index in range(work.MAX_DECISIONS)
    ]
    first = work.apply(record, WorkUpdate(decisions=many), shown).record
    second = work.apply(
        first,
        WorkUpdate(
            set_aside=[ProposedNote(text="A Marxist framing", message=3)],
            decisions=[ProposedNote(text="Newest decision", message=3)],
        ),
        shown,
    ).record

    assert len(second.decisions) == work.MAX_DECISIONS
    assert second.decisions[-1].text == "Newest decision"
    assert second.decisions[0].text == "Decision 1"
    assert [note.text for note in second.set_aside] == ["A Marxist framing"]


def test_open_questions_and_the_next_step_replace_what_was_recorded() -> None:
    record, shown = _with_goal()
    first = work.apply(
        record, WorkUpdate(open_questions=["Which edition?"], next_step="Write the outline"), shown
    ).record
    kept = work.apply(first, WorkUpdate(), shown).record
    cleared = work.apply(first, WorkUpdate(open_questions=[], next_step="  "), shown).record

    assert kept.open_questions == ["Which edition?"]
    assert kept.next_step == "Write the outline"
    assert cleared.open_questions == []
    assert cleared.next_step == "Write the outline"


def test_an_empty_answer_changes_nothing() -> None:
    record, shown = _with_goal()
    applied = work.apply(record, WorkUpdate(), shown)

    assert applied.record == record
    assert applied.refused == 0


# ------------------------------------------------------------ the block ---


def test_a_record_without_an_objective_renders_nothing() -> None:
    assert work.render(Record(), guidance=work.TURN_GUIDANCE) is None


def test_the_block_carries_the_objective_the_requirements_and_the_next_step() -> None:
    record, shown = _with_goal()
    record = work.apply(
        record,
        WorkUpdate(
            add_criteria=[ProposedCriterion(text="Cover three causes", origin=Origin.EULEN)],
            add_milestones=["Outline"],
            set_aside=[ProposedNote(text="A Marxist framing", reason="out of scope", message=3)],
            next_step="Write the outline",
        ),
        shown,
    ).record
    block = work.render(record, guidance=work.TURN_GUIDANCE)

    assert block is not None
    assert block.startswith(work.RECORD_OPEN)
    assert block.endswith(work.RECORD_CLOSE)
    assert work.TURN_GUIDANCE in block
    assert "Objective: A 3,000-word essay on the 1929 crash" in block
    assert "- [open] 3,000 words with Chicago footnotes" in block
    assert "- [open] Cover three causes (inferred, not stated by the person)" in block
    assert "Next step: Write the outline" in block
    assert "- [pending] Outline" in block
    assert "- A Marxist framing — out of scope" in block
    assert "Every requirement recorded is met." not in block


def _worst_case(character: str) -> Record:
    """A record at every bound, written in a character the tokenizer charges most for."""
    shown = _conversation(character * 400, character * 400)
    quote = character * 20
    # Each entry differs by its first character, so none is refused as a repeat, and is as long
    # as the evaluator's answer may make it (its `max_length`).
    many = [
        ProposedCriterion(
            text=f"{index}" + character * (work.CRITERION_CHARACTERS - 1),
            origin=Origin.STUDENT,
            message=1,
            quote=quote,
        )
        for index in range(work.MAX_CRITERIA)
    ]
    notes = [
        ProposedNote(
            text=f"{index:x}" + character * (work.TEXT_CHARACTERS - 1),
            reason=character * work.TEXT_CHARACTERS,
            message=1,
        )
        for index in range(work.MAX_DECISIONS)
    ]
    return work.apply(
        Record(),
        WorkUpdate(
            objective=ProposedObjective(
                text=character * work.OBJECTIVE_CHARACTERS, message=1, quote=quote
            ),
            add_criteria=many,
            add_milestones=[f"{i}" + character * 300 for i in range(work.MAX_MILESTONES)],
            decisions=notes,
            set_aside=notes[: work.MAX_SET_ASIDE],
            open_questions=[character * 300] * work.MAX_OPEN_QUESTIONS,
            next_step=character * work.NEXT_STEP_CHARACTERS,
        ),
        shown,
    ).record


@pytest.mark.parametrize(
    "character",
    ["a", "ك", "研", "\U0001d518", "\U0001f9ea"],
    ids=["latin", "arabic", "cjk", "mathematical", "emoji"],
)
@pytest.mark.parametrize(
    "guidance", [work.TURN_GUIDANCE, work.AGENT_GUIDANCE], ids=["turn", "agent"]
)
def test_the_block_never_passes_its_bound_whatever_the_script(
    character: str, guidance: str
) -> None:
    """The figure a turn's hold adds is the most the block can cost. The core is never left out,
    so each of its fields is bounded in tokens where it is accepted; the rest is fitted."""
    record = _worst_case(character)
    block = work.render(record, guidance=guidance)

    assert block is not None
    assert len(record.criteria) == work.MAX_CRITERIA
    assert count_text(block) <= work.WORK_RECORD_TOKENS
    assert "Objective:" in block
    assert block.count("\n- [open] ") == work.MAX_CRITERIA
    assert "Next step:" in block


def test_the_hold_adds_exactly_what_the_block_can_cost() -> None:
    assert holds.TURN_WORK_RECORD_TOKENS == work.WORK_RECORD_TOKENS


# ------------------------------------------------------------ the window ---


def test_messages_are_numbered_by_their_place_on_the_lineage() -> None:
    rows = [
        _row(MessageRole.USER, "first", 0),
        _row(MessageRole.ASSISTANT, "", 1),
        _row(MessageRole.SYSTEM_NOTE, "a note", 2),
        _row(MessageRole.ASSISTANT, "second", 3),
    ]
    shown = work.numbered(rows)

    assert [(item.number, item.row.content) for item in shown] == [(1, "first"), (2, "second")]


def test_a_record_is_due_after_enough_messages_and_rarely_where_there_is_no_work() -> None:
    shown = _conversation(*(f"message {index}" for index in range(30)))
    first = shown[: work.FIRST_RECORD_MESSAGES]
    assert not work.due(first[:-1], None)
    assert work.due(first, None)

    with_work, _ = _with_goal()
    through = shown[9].row.id
    stored = work.StoredRecord(record=with_work, through_message_id=through)
    assert not work.due(shown[: 10 + work.REFRESH_MESSAGES - 1], stored)
    assert work.due(shown[: 10 + work.REFRESH_MESSAGES], stored)

    idle = work.StoredRecord(record=Record(), through_message_id=through)
    assert not work.due(shown[: 10 + work.REFRESH_MESSAGES], idle)
    assert work.due(shown[: 10 + work.IDLE_REFRESH_MESSAGES], idle)


def test_the_window_keeps_the_newest_messages_that_fit() -> None:
    long = "word " * 4_000
    shown = _conversation("old question", long, long, long, "newest")
    kept = work.window(shown)

    assert kept[-1].text == "newest"
    assert sum(count_text(item.text) for item in kept) <= work.WINDOW_TOKENS
    assert [item.number for item in kept] == [item.number for item in shown[-len(kept) :]]
    assert len(kept) < len(shown)


def test_a_newest_message_larger_than_the_window_is_shown_as_its_head() -> None:
    enormous = "requirement " * 20_000
    shown = _conversation("hello", enormous)
    kept = work.window(shown)

    assert len(kept) == 1
    assert kept[0].number == 2
    assert count_text(kept[0].text) <= work.WINDOW_TOKENS
    assert enormous.startswith(kept[0].text.removesuffix(work._CUT))


def test_the_evaluator_reads_the_record_the_numbered_messages_and_who_wrote_each() -> None:
    record, shown = _with_goal()
    labels = {shown[0].row.id: "Noor"}
    message = work.maintenance_message(record, shown, label=labels)

    assert message.startswith(work.MAINTENANCE_INSTRUCTION)
    assert "requirement 1 [open, student]: 3,000 words with Chicago footnotes" in message
    assert "Message 1, from Noor:" in message
    assert "Message 3, from the person:" in message
    assert "Message 4, your answer:" in message
    assert "(empty: nothing has been recorded yet)" in work.maintenance_message(Record(), shown)


def test_a_stored_record_this_release_cannot_read_is_treated_as_absent() -> None:
    record, _ = _with_goal()

    assert work.parse(None) is None
    assert work.parse({"objective": "not an object"}) is None
    assert work.parse(record.model_dump(mode="json")) == record


async def test_a_claim_holds_no_record_until_one_is_stored() -> None:
    """A refresh that is still running, or that failed, leaves the last record to be read:
    `latest_on` passes over a version without one. `None` written to a JSON column is the value
    `null`, which is not the same."""
    written: list[postgresql.Insert] = []

    async def execute(statement: postgresql.Insert) -> SimpleNamespace:
        written.append(statement)
        return SimpleNamespace(scalars=lambda: SimpleNamespace(first=uuid.uuid4))

    session = cast(AsyncSession, SimpleNamespace(execute=execute))
    await work.claim(session, thread_id=THREAD, through=_conversation(GOAL, PLAN)[-1].row)

    [claim] = written
    compiled = claim.compile(dialect=postgresql.dialect())  # type: ignore[no-untyped-call]
    assert "record" not in compiled.params


class _Stored:
    """A session whose one answer is the newest record, covering the thread through `through`."""

    def __init__(self, record: Record, through: uuid.UUID) -> None:
        self._row = (record.model_dump(mode="json"), through)

    async def execute(self, _statement: object) -> _Stored:
        return self

    def first(self) -> tuple[object, uuid.UUID]:
        return self._row


async def test_what_a_deleted_message_gave_the_record_is_not_read_back() -> None:
    """§7.4 takes a deleted message out of what the model reads, so what the record had from it
    goes too. What only rested on it, a requirement met or a stage done, is open again."""
    shown = _conversation(
        f"{GOAL}.",
        PLAN,
        f"{LENGTH}.",
        DELIVERED,
        "leave Keynes out and open with margin buying",
        "Done.",
    )
    set_out = WorkUpdate(
        objective=ProposedObjective(text="An essay on the 1929 crash", message=1, quote=GOAL),
        add_criteria=[
            ProposedCriterion(text="3,000 words", origin=Origin.STUDENT, message=3, quote=LENGTH)
        ],
        add_milestones=["Draft"],
        decisions=[ProposedNote(text="Open with margin buying", message=5)],
        set_aside=[ProposedNote(text="A Keynesian reading", message=5)],
        open_questions=["Which edition?"],
        next_step="Add the bibliography",
    )
    drafted = WorkUpdate(
        criteria_status=[StatusChange(key=1, status="met", message=4, quote="the complete draft")],
        milestone_status=[StatusChange(key=2, status="done", message=4, quote="Here is the")],
    )
    written = work.apply(work.apply(Record(), set_out, shown).record, drafted, shown)
    record = written.record
    assert written.refused == 0
    assert record.complete()

    async def without(number: int) -> Record | None:
        latest = await work.latest_on(
            cast(AsyncSession, _Stored(record, shown[-1].row.id)),
            THREAD,
            [item.row.id for item in shown if item.number != number],
        )
        return None if latest is None else latest.record

    assert await without(2) == record
    assert await without(1) is None

    requirement = await without(3)
    assert requirement is not None
    assert requirement.criteria == []
    assert requirement.decisions == record.decisions
    assert (requirement.open_questions, requirement.next_step) == ([], None)

    delivery = await without(4)
    assert delivery is not None
    assert [item.status for item in delivery.criteria] == [CriterionStatus.OPEN]
    assert [item.status for item in delivery.milestones] == [MilestoneStatus.PENDING]

    choice = await without(5)
    assert choice is not None
    assert choice.decisions == choice.set_aside == []
    assert choice.criteria == record.criteria


# ------------------------------------------------------------ the assembled turn ---


def test_the_record_follows_the_history_and_leads_the_blocks_that_change_every_turn() -> None:
    record, _ = _with_goal()
    block = work.render(record, guidance=work.TURN_GUIDANCE)
    assert block is not None
    history = (Message.user("earlier question"), Message.assistant("earlier answer"))
    assembled = assemble(
        language=Language.EN,
        profile=Profile(display_name="Noor"),
        memories=("studies economics",),
        history_messages=history,
        turn=Turn(content="carry on"),
        budget=262_144,
        work=block,
    )
    contents = [message.content for message in assembled.messages]

    position = contents.index(block)
    assert contents[1:3] == ["earlier question", "earlier answer"]
    assert position == 3
    assert contents[-1] == "carry on"


def test_a_record_that_cannot_fit_is_left_out_whole() -> None:
    record, _ = _with_goal()
    block = work.render(record, guidance=work.TURN_GUIDANCE)
    assert block is not None
    plain = assemble(
        language=Language.EN,
        profile=Profile(),
        memories=(),
        history_messages=(),
        turn=Turn(content="carry on"),
        budget=262_144,
    )
    tight = assemble(
        language=Language.EN,
        profile=Profile(),
        memories=(),
        history_messages=(),
        turn=Turn(content="carry on"),
        budget=plain.estimated_tokens + 5,
        work=block,
    )

    assert all(block not in (message.content or "") for message in tight.messages)
    assert tight.messages[-1].content == "carry on"
