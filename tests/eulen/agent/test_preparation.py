"""When a deadline-prep task prepares, and what each of its runs is told (§14.2, §32.132).

Pure: the ladder is arithmetic on instants and the prompt is text, so both are proved without a
database; `test_task_routes.py` and `test_task_jobs.py` prove the routes and the runs that use them.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from eulen.accounts.catalogue import Assessed, CourseContext, Outline
from eulen.accounts.models import Language, Role
from eulen.agent import tasks
from eulen.agent.models import ScheduledTask, ScheduleKind, TaskKind, TaskStatus

NOW = datetime(2027, 5, 1, 9, 0, tzinfo=UTC)
HOUR = 60
DAY = 24 * HOUR


def _first(
    deadline: timedelta,
    lead: int,
    *,
    kind: TaskKind = TaskKind.DEADLINE_PREP,
    started: timedelta | None = None,
    moved: bool = False,
) -> timedelta | None:
    """The next occurrence, as an offset from now."""
    found = tasks._first_preparation(
        kind,
        deadline_at=NOW + deadline,
        prepare_before_minutes=lead,
        moment=NOW,
        started=NOW + started if started is not None else None,
        moved=moved,
    )
    return found - NOW if found is not None else None


@pytest.mark.parametrize(
    ("lead", "before"),
    [
        (7 * DAY, [7 * DAY, 3 * DAY, DAY]),
        (3 * DAY, [3 * DAY, DAY]),
        (DAY, [DAY]),
        (HOUR, [HOUR]),
        (0, [0]),
    ],
)
def test_the_lead_says_when_preparation_starts(lead: int, before: list[int]) -> None:
    deadline = NOW + timedelta(days=20)

    instants = tasks._preparations(
        TaskKind.DEADLINE_PREP, deadline_at=deadline, prepare_before_minutes=lead
    )

    assert instants == tuple(deadline - timedelta(minutes=minutes) for minutes in before)


def test_other_work_runs_once_at_its_lead() -> None:
    deadline = NOW + timedelta(days=20)

    assert tasks._preparations(
        TaskKind.PARALLEL_RESEARCH, deadline_at=deadline, prepare_before_minutes=7 * DAY
    ) == (deadline - timedelta(days=7),)


@pytest.mark.parametrize(
    ("deadline", "lead", "first"),
    [
        # Ahead of its start: the start.
        (timedelta(days=10), 7 * DAY, timedelta(days=3)),
        # The start has passed: now, with the rungs still ahead to follow.
        (timedelta(days=5), 7 * DAY, timedelta(0)),
        (timedelta(days=2), 7 * DAY, timedelta(0)),
        # The next rung is within the half day: that rung, not two runs almost together.
        (timedelta(days=3, hours=5), 7 * DAY, timedelta(hours=5)),
        (timedelta(days=1, hours=12), 3 * DAY, timedelta(hours=12)),
        (timedelta(days=1, hours=13), 3 * DAY, timedelta(0)),
        # Inside the last rung, and inside an hour's lead.
        (timedelta(hours=20), 7 * DAY, timedelta(0)),
        (timedelta(minutes=30), HOUR, timedelta(0)),
        # Passed.
        (timedelta(hours=-1), 7 * DAY, None),
        (timedelta(0), 7 * DAY, None),
    ],
)
def test_a_first_run_is_the_start_or_now(
    deadline: timedelta, lead: int, first: timedelta | None
) -> None:
    assert _first(deadline, lead) == first


def test_only_preparation_starts_late() -> None:
    assert _first(timedelta(hours=2), DAY, kind=TaskKind.PARALLEL_RESEARCH) is None


def test_a_task_that_has_run_goes_on_from_the_next_rung_ahead() -> None:
    """Never now, and never a rung that has begun — even one begun moments before its instant."""
    assert _first(timedelta(days=5), 7 * DAY, started=timedelta(days=-2)) == timedelta(days=2)
    assert _first(timedelta(days=3, seconds=2), 7 * DAY, started=timedelta(seconds=2)) == timedelta(
        days=2, seconds=2
    )
    assert _first(timedelta(hours=20), 7 * DAY, started=timedelta(hours=-4)) is None


def test_a_moved_deadline_with_no_rung_left_is_prepared_for_now() -> None:
    assert _first(
        timedelta(hours=20), 7 * DAY, started=timedelta(days=-1), moved=True
    ) == timedelta(0)
    # Moved with rungs still ahead, it waits for the next of them.
    assert _first(timedelta(days=6), 7 * DAY, started=timedelta(days=-1), moved=True) == timedelta(
        days=3
    )


def _task(**fields: object) -> ScheduledTask:
    values: dict[str, object] = {
        "kind": TaskKind.DEADLINE_PREP,
        "schedule_kind": ScheduleKind.DEADLINE,
        "status": TaskStatus.ACTIVE,
        "rrule": None,
        "timezone": "Asia/Amman",
        "deadline_at": NOW + timedelta(days=10),
        "prepare_before_minutes": 7 * DAY,
        "next_run_at": NOW + timedelta(days=3),
        **fields,
    }
    return ScheduledTask(**values)


def _upcoming(task: ScheduledTask, *, now: datetime = NOW) -> list[timedelta]:
    return [instant - NOW for instant in tasks.upcoming_runs(task, now=now)]


async def test_upcoming_runs_are_what_the_schedule_will_do() -> None:
    task = _task()
    expected = [timedelta(days=3), timedelta(days=7), timedelta(days=9)]

    assert _upcoming(task) == expected

    # Followed one by one, exactly as `_advance` follows them, and then nothing.
    walked = [task.next_run_at]
    while (following := await tasks._next_for(task, after=walked[-1])) is not None:
        walked.append(following)
    assert [instant - NOW for instant in walked] == expected


def test_upcoming_runs_follow_a_late_start_and_end_with_the_task() -> None:
    late = _task(deadline_at=NOW + timedelta(days=5), next_run_at=NOW)
    assert _upcoming(late) == [timedelta(0), timedelta(days=2), timedelta(days=4)]

    assert _upcoming(_task(status=TaskStatus.PAUSED)) == []
    assert _upcoming(_task(status=TaskStatus.COMPLETED)) == []
    recurring = _task(rrule="FREQ=DAILY", next_run_at=NOW + timedelta(days=1))
    assert _upcoming(recurring) == [timedelta(days=1)]


# ------------------------------------------------------------------------ the prompt ---


def _framing(
    *,
    stage: tasks._Stage | None = None,
    course: CourseContext | None = None,
    role: Role | None = Role.STUDENT,
    language: Language = Language.EN,
) -> str:
    return tasks._prep_framing(
        at=NOW,
        deadline_at=NOW + timedelta(days=3),
        timezone_name="Asia/Amman",
        stage=stage,
        course=course,
        role=role,
        language=language,
    )


TOPICS = "Work across the topics it covers, not only the first of them."
WEIGHTS = "Give each part of its assessment the room its share of the mark calls for."
FULL = Outline(
    description_en="Mechanics for engineers.",
    description_ar="الميكانيكا للمهندسين.",
    topics=("Kinematics", "Newton's laws", "Energy"),
    outcomes=("Apply conservation laws",),
    assessment=(
        Assessed(name="Midterm", percent=Decimal(40)),
        Assessed(name="Final exam", percent=Decimal(60)),
    ),
)


def _course(outline: Outline | None) -> CourseContext:
    return CourseContext(
        id=uuid.uuid4(),
        university_id=uuid.uuid4(),
        label="Physics 1 (PHY 101), JUST",
        terms="Physics 1 PHY 101",
        prerequisites=("Calculus 1",),
        outline=outline,
    )


def test_a_course_brings_its_topics_and_how_it_is_assessed() -> None:
    framing = _framing(course=_course(FULL))

    block = framing[framing.index(tasks.COURSE_OPEN) :]
    facts, asks = block.split(tasks.COURSE_CLOSE)
    assert "It covers: Kinematics; Newton's laws; Energy." in facts
    assert "Midterm 40%; Final exam 60%" in facts
    # The name once, and nothing about a conversation: this is not one.
    assert facts.count("Physics 1 (PHY 101), JUST") == 1
    assert "This conversation" not in facts
    # What to do with them is Eulen's instruction, outside the facts it is about.
    assert asks.strip().splitlines() == [TOPICS, WEIGHTS]


def test_what_a_course_does_not_publish_is_neither_stated_nor_asked_for() -> None:
    bare = _framing(course=_course(None))
    assert bare.endswith(
        f"Physics 1 (PHY 101), JUST.\nIt builds on: Calculus 1.\n{tasks.COURSE_CLOSE}"
    )

    topics_only = _framing(course=_course(FULL.model_copy(update={"assessment": ()})))
    assert TOPICS in topics_only and WEIGHTS not in topics_only and "assesses" not in topics_only

    weights_only = _framing(course=_course(FULL.model_copy(update={"topics": ()})))
    assert WEIGHTS in weights_only and TOPICS not in weights_only


def test_the_course_is_described_for_the_role_and_in_the_language() -> None:
    lecturer = _framing(course=_course(FULL), role=Role.LECTURER)
    assert "Apply conservation laws" in lecturer and "Calculus 1" not in lecturer

    arabic = _framing(course=_course(FULL), language=Language.AR)
    assert "الميكانيكا للمهندسين." in arabic and "Mechanics for engineers." not in arabic

    # A thread a group reads names no role, so nothing in it follows one.
    group = _framing(course=_course(FULL), role=None)
    assert "Calculus 1" not in group and "Kinematics" in group


def test_each_run_is_told_which_preparation_it_is() -> None:
    first = _framing(stage=tasks._Stage(number=1, total=3))
    assert "This is preparation 1 of 3 before the deadline: lay the groundwork" in first
    assert tasks.EARLIER_OPEN not in first

    middle = _framing(stage=tasks._Stage(number=2, total=3, earlier=("Q1. Define work.",)))
    assert "preparation 2 of 3 before the deadline: 1 more will follow it." in middle
    assert "do not repeat their questions" in middle
    assert f"{tasks.EARLIER_OPEN}\nQ1. Define work.\n{tasks.EARLIER_CLOSE}" in middle

    last = _framing(stage=tasks._Stage(number=3, total=3, earlier=("Q1.", "Q2.")))
    assert "preparation 3 of 3 before the deadline, and the last" in last
    assert "Q1.\n\nQ2." in last

    assert "preparation" not in _framing()
