"""§11.7: a fact applies in the academic context it was learned under — the rules, without a
database.

The behaviour that needs rows (a student actually changing university and the panel, the
selection and the judge following) is in `test_memory.py`, `tests/eulen/chat/test_jobs.py`
and `tests/eulen/chat/test_routes.py`. What is here is everything decidable from the values
alone, which is most of the design: which of four anchors depends on which axis, when a
stored fact holds for a given profile, and what the judge is told and may answer.

These are the rules that would fail silently. A fact wrongly held is applied to every answer
until a student notices; a fact wrongly withheld is personalisation the student never learns
they lost. Neither raises, so the whole table is asserted.
"""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from eulen.accounts.models import Role
from eulen.memory import lifecycle, service
from eulen.memory.models import (
    MemoryAnchor,
    MemoryCategory,
    MemoryStatus,
    StudentContext,
    UserMemory,
)

JUST = uuid.uuid4()
YARMOUK = uuid.uuid4()
MECHANICAL = uuid.uuid4()
PHYSICS = uuid.uuid4()


def _fact(
    university: uuid.UUID | None = None, major: uuid.UUID | None = None, text: str = "a fact"
) -> UserMemory:
    return UserMemory(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        content=text,
        category=MemoryCategory.PROFILE_FACT,
        status=MemoryStatus.ACTIVE,
        university_id=university,
        major_id=major,
    )


# ------------------------------------------------------------------------ the anchor ---


@pytest.mark.parametrize(
    ("university", "major", "expected"),
    [
        (None, None, MemoryAnchor.GENERAL),
        (JUST, None, MemoryAnchor.UNIVERSITY),
        (None, MECHANICAL, MemoryAnchor.MAJOR),
        (JUST, MECHANICAL, MemoryAnchor.UNIVERSITY_AND_MAJOR),
    ],
)
def test_the_anchor_is_read_off_the_stored_ids(
    university: uuid.UUID | None, major: uuid.UUID | None, expected: MemoryAnchor
) -> None:
    """The anchor is a vocabulary over the two columns, never a third column that could
    disagree with them."""
    assert MemoryAnchor.of(university, major) is expected


@pytest.mark.parametrize(
    ("anchor", "university", "major"),
    [
        (MemoryAnchor.GENERAL, False, False),
        (MemoryAnchor.UNIVERSITY, True, False),
        (MemoryAnchor.MAJOR, False, True),
        (MemoryAnchor.UNIVERSITY_AND_MAJOR, True, True),
    ],
)
def test_each_anchor_depends_on_exactly_the_axes_it_names(
    anchor: MemoryAnchor, university: bool, major: bool
) -> None:
    assert (anchor.ties_university, anchor.ties_major) == (university, major)


@pytest.mark.parametrize("anchor", list(MemoryAnchor))
def test_tying_a_fact_and_reading_its_anchor_back_round_trips(anchor: MemoryAnchor) -> None:
    """`tie` then `of` returns the anchor asked for, whenever the profile names both axes."""
    tied = service.tie(anchor, StudentContext(university_id=JUST, major_id=MECHANICAL))

    assert MemoryAnchor.of(tied.university_id, tied.major_id) is anchor


def test_tying_takes_only_the_axes_the_anchor_names() -> None:
    context = StudentContext(university_id=JUST, major_id=MECHANICAL)

    assert service.tie(MemoryAnchor.GENERAL, context) == StudentContext()
    assert service.tie(MemoryAnchor.UNIVERSITY, context) == StudentContext(university_id=JUST)
    assert service.tie(MemoryAnchor.MAJOR, context) == StudentContext(major_id=MECHANICAL)


def test_a_fact_cannot_be_tied_to_something_the_profile_does_not_name() -> None:
    """The judge's case: a dependency the profile cannot supply is tied to nothing rather
    than to a guess. (The panel refuses it outright: `unmet`.)"""
    only_a_major = StudentContext(major_id=MECHANICAL)

    assert service.tie(MemoryAnchor.UNIVERSITY_AND_MAJOR, only_a_major) == StudentContext(
        major_id=MECHANICAL
    )
    assert service.tie(MemoryAnchor.UNIVERSITY, only_a_major) == StudentContext()


def test_unmet_names_each_missing_axis() -> None:
    nothing = StudentContext()
    only_a_major = StudentContext(major_id=MECHANICAL)
    both = StudentContext(university_id=JUST, major_id=MECHANICAL)

    assert service.unmet(MemoryAnchor.GENERAL, nothing) == ()
    assert service.unmet(MemoryAnchor.UNIVERSITY, nothing) == ("university",)
    assert service.unmet(MemoryAnchor.UNIVERSITY_AND_MAJOR, nothing) == ("university", "major")
    assert service.unmet(MemoryAnchor.UNIVERSITY_AND_MAJOR, only_a_major) == ("university",)
    assert service.unmet(MemoryAnchor.UNIVERSITY_AND_MAJOR, both) == ()


# --------------------------------------------------------------- when a fact applies ---


@pytest.mark.parametrize(
    ("fact_university", "fact_major", "now_university", "now_major", "applies"),
    [
        # Depends on nothing: applies wherever the student is, including nowhere on file.
        (None, None, None, None, True),
        (None, None, JUST, MECHANICAL, True),
        (None, None, YARMOUK, PHYSICS, True),
        # Depends on a university: applies while it is that university, whatever they study.
        (JUST, None, JUST, MECHANICAL, True),
        (JUST, None, JUST, PHYSICS, True),
        (JUST, None, YARMOUK, MECHANICAL, False),
        (JUST, None, None, MECHANICAL, False),
        # Depends on a major: applies while it is that major, wherever they study it.
        (None, MECHANICAL, JUST, MECHANICAL, True),
        (None, MECHANICAL, YARMOUK, MECHANICAL, True),
        (None, MECHANICAL, JUST, PHYSICS, False),
        (None, MECHANICAL, JUST, None, False),
        # Depends on both: applies only while neither has changed.
        (JUST, MECHANICAL, JUST, MECHANICAL, True),
        (JUST, MECHANICAL, YARMOUK, MECHANICAL, False),
        (JUST, MECHANICAL, JUST, PHYSICS, False),
        (JUST, MECHANICAL, YARMOUK, PHYSICS, False),
    ],
)
def test_a_fact_applies_only_in_the_context_it_depends_on(
    fact_university: uuid.UUID | None,
    fact_major: uuid.UUID | None,
    now_university: uuid.UUID | None,
    now_major: uuid.UUID | None,
    applies: bool,
) -> None:
    """The whole truth table, because the two ways to get it wrong are both silent.

    Note the `None` rows: a student with no university on file is not "at" any university, so
    a fact that depends on one waits for them to name it again — it is not treated as
    applying to an unknown.
    """
    context = StudentContext(university_id=now_university, major_id=now_major)

    assert service.holds(_fact(fact_university, fact_major), context) is applies


def test_returning_to_a_context_restores_its_facts_without_any_write() -> None:
    """The reversibility this design exists for: the fact is never touched, so the profile
    going back is all it takes. A student who mistyped a major and corrected it a minute
    later has lost nothing."""
    fact = _fact(JUST, MECHANICAL)

    assert service.holds(fact, StudentContext(JUST, MECHANICAL))
    assert not service.holds(fact, StudentContext(JUST, PHYSICS))
    assert service.holds(fact, StudentContext(JUST, MECHANICAL))


# ----------------------------------------------------------- the extraction judge ---


def test_the_judge_is_told_every_word_it_may_answer_with() -> None:
    """The instruction and the enum are one contract written twice. A value the enum
    accepts and the instruction never mentions is one the judge will not choose; a word the
    instruction uses that the enum lacks is an answer that fails validation."""
    for anchor in MemoryAnchor:
        assert anchor.value in lifecycle.EXTRACTION_INSTRUCTION


def test_the_judge_is_told_the_profile_owns_university_and_major() -> None:
    """Memory must not hold a second copy of what the profile says — the copy is what
    diverges on a change (§11.7)."""
    instruction = lifecycle.EXTRACTION_INSTRUCTION

    assert "profile" in instruction
    assert "superseded" in instruction


def test_the_judge_reads_the_profile_before_the_facts_before_the_instruction() -> None:
    """The instruction says "shown above" and "listed above"; the order makes that true."""
    fact = _fact(JUST, None, text="the library at JUST closes at ten")

    message = lifecycle.instruction_message(
        [fact], role=Role.LECTURER, university="JUST", major=None
    )

    assert (
        message.index("Role: lecturer. University: JUST")
        < message.index("the library at JUST closes at ten")
        < message.index(lifecycle.EXTRACTION_INSTRUCTION)
    )
    assert "Major: not set" in message


def test_the_judge_sees_what_each_fact_depends_on() -> None:
    """So an update can keep or change it deliberately."""
    rendered = lifecycle.render_comparison(
        [
            _fact(None, None, text="prefers worked examples"),
            _fact(JUST, None, text="the library closes at ten"),
            _fact(None, MECHANICAL, text="finds statics hard"),
            _fact(JUST, MECHANICAL, text="takes statics with Dr Ahmad"),
        ]
    )

    assert "[profile_fact; general] prefers worked examples" in rendered
    assert "[profile_fact; university] the library closes at ten" in rendered
    assert "[profile_fact; major] finds statics hard" in rendered
    assert "[profile_fact; university_and_major] takes statics with Dr Ahmad" in rendered


def test_the_profile_states_absence_rather_than_omitting_it() -> None:
    """ "Not set" is information: there is nothing to compare a remembered fact against."""
    assert lifecycle.render_profile(None, None, None) == (
        "Their profile (kept by the person, not by you): Role: not set. University: not set. "
        "Major: not set."
    )


def test_a_judgement_may_name_an_anchor_and_only_a_real_one() -> None:
    parsed = lifecycle.MemoryJudgement.model_validate(
        {"action": "add", "content": "x", "anchor": "university_and_major"}
    )
    assert parsed.anchor is MemoryAnchor.UNIVERSITY_AND_MAJOR
    assert lifecycle.MemoryJudgement.model_validate({"action": "noop"}).anchor is None

    with pytest.raises(ValidationError):
        lifecycle.MemoryJudgement.model_validate(
            {"action": "add", "content": "x", "anchor": "campus"}
        )


def test_the_judge_is_told_every_field_it_fills_by_name() -> None:
    """B6: an instruction that asked for "its id" and "what it depends on" without naming the
    fields left them empty, and production dropped the answer (`decisions.extraction`)."""
    instruction = lifecycle.EXTRACTION_INSTRUCTION
    for field in (
        *lifecycle.MemoryJudgements.model_fields,
        *lifecycle.MemoryJudgement.model_fields,
    ):
        assert field in instruction, field


@pytest.mark.parametrize(
    "answer",
    [
        {"action": "add"},
        {"action": "update", "target_id": "00000000-0000-0000-0000-000000000001"},
        {"action": "update", "content": "x"},
        {"action": "delete"},
    ],
)
def test_an_answer_production_could_not_carry_out_is_refused(answer: dict[str, str]) -> None:
    """Refused here, it goes back through §9.6's retry instead of being dropped by `apply`."""
    with pytest.raises(ValidationError):
        lifecycle.MemoryJudgement.model_validate(answer)


def test_the_judge_sees_which_facts_apply_to_every_answer() -> None:
    standing = _fact(None, None, text="wants units in every answer")
    standing.standing = True

    rendered = lifecycle.render_comparison([standing, _fact(None, None, text="lives in Irbid")])

    assert "[profile_fact; general; every answer] wants units in every answer" in rendered
    assert "[profile_fact; general] lives in Irbid" in rendered


# ------------------------------------------------- one answer, many facts (D13) ---

_FIRST = "00000000-0000-0000-0000-000000000001"
_SECOND = "00000000-0000-0000-0000-000000000002"


def test_nothing_new_is_an_empty_answer() -> None:
    """The common answer, and the cheapest to write: no operation at all."""
    assert lifecycle.MemoryJudgements.model_validate({"operations": []}).operations == []
    assert lifecycle.MemoryJudgements.model_validate({}).operations == []


def test_one_answer_carries_every_fact_a_message_changes() -> None:
    parsed = lifecycle.MemoryJudgements.model_validate(
        {
            "operations": [
                {"action": "add", "content": "Decided to write the thesis on soil erosion"},
                {"action": "update", "content": "Wants sources in APA", "target_id": _FIRST},
                {"action": "delete", "target_id": _SECOND},
            ]
        }
    )

    assert [entry.action for entry in parsed.operations] == [
        lifecycle.MemoryAction.ADD,
        lifecycle.MemoryAction.UPDATE,
        lifecycle.MemoryAction.DELETE,
    ]


@pytest.mark.parametrize(
    "operations",
    [
        # Two entries naming one fact: the second would act on words the first replaced.
        [
            {"action": "update", "content": "x", "target_id": _FIRST},
            {"action": "delete", "target_id": _FIRST},
        ],
        # The same new fact twice, whitespace and case aside.
        [
            {"action": "add", "content": "Prefers  worked examples"},
            {"action": "add", "content": "prefers worked examples"},
        ],
        # Past the bound.
        [{"action": "add", "content": f"fact {n}"} for n in range(lifecycle.MAX_OPERATIONS + 1)],
        # An entry production could not carry out refuses the whole answer.
        [{"action": "add", "content": "x"}, {"action": "update", "content": "y"}],
    ],
)
def test_an_answer_production_could_not_carry_out_whole_is_refused(
    operations: list[dict[str, str]],
) -> None:
    """Refused, it goes back through §9.6's retry rather than being half-done."""
    with pytest.raises(ValidationError):
        lifecycle.MemoryJudgements.model_validate({"operations": operations})


def test_the_judge_is_told_the_bound_and_the_students_own_work() -> None:
    instruction = lifecycle.EXTRACTION_INSTRUCTION

    assert f"at most {lifecycle.MAX_OPERATIONS}" in instruction
    assert "Leave operations empty when there is nothing new" in instruction
    for kind in ("a decision they have made", "did not work for them", "left unfinished"):
        assert kind in instruction, kind


def test_a_noop_entry_is_accepted_and_does_nothing() -> None:
    """Refusing it would spend the retry on an answer that asked for nothing."""
    parsed = lifecycle.MemoryJudgements.model_validate({"operations": [{"action": "noop"}]})

    assert lifecycle.summary([]) == "noop"
    assert [entry.action for entry in parsed.operations] == [lifecycle.MemoryAction.NOOP]


def test_the_summary_names_each_change_in_order() -> None:
    outcomes = [
        lifecycle.Outcome(action=lifecycle.MemoryAction.ADD),
        lifecycle.Outcome(action=lifecycle.MemoryAction.NOOP),
        lifecycle.Outcome(action=lifecycle.MemoryAction.UPDATE),
    ]

    assert lifecycle.summary(outcomes) == "add+update"
    assert lifecycle.summary([lifecycle.Outcome(action=lifecycle.MemoryAction.DELETE)]) == "delete"
