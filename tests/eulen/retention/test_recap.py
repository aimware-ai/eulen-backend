"""§17.3's weekly recap: silence is the default, and everything in it actually happened.

The two properties that make this surface honest, and that would each fail quietly:

1. **A week with nothing worth reporting produces no recap and fires no notification.**
   §17.3: "the generator returns `None` and no notification fires — there is no hollow
   'quiet week!' path in the code." There is no way to construct an empty recap here, and
   that is the mechanism rather than a convention.
2. **The phrasing may introduce no fact the measurement does not contain.** Both halves
   are stored side by side precisely so that is checkable after the fact — the numbers a
   student is shown can be compared against the rows they came from without re-running the
   generator.

Plus the one §24.3 requires of every job: a retried sweep produces neither a second recap
nor a second notification for the same seven days.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from config import Environment, load_settings
from eulen.accounts import catalogue
from eulen.accounts.models import Course, Language, University, User
from eulen.accounts.reasoning import reasoning_levels
from eulen.accounts.reference import normalise
from eulen.agent.models import (
    ScheduledTask,
    ScheduleKind,
    TaskKind,
    TaskRun,
    TaskRunStatus,
    TaskStatus,
)
from eulen.chat.models import Message, MessageRole, Thread
from eulen.retention import recap as recaps
from eulen.services.labels import MAX_LABEL_CHARACTERS
from eulen.services.models import DailyActivity

WEEK_START = date(2026, 8, 31)
WEEK_END = date(2026, 9, 6)
"""One complete Monday-to-Sunday window, which is what §17.3 summarises."""


async def account(session: AsyncSession) -> User:
    user = User(email="student@example.edu.jo", email_verified_at=datetime.now(UTC))
    session.add(user)
    await session.flush()
    return user


async def account_named(session: AsyncSession, email: str) -> User:
    user = User(email=email, email_verified_at=datetime.now(UTC))
    session.add(user)
    await session.flush()
    return user


async def studied(session: AsyncSession, user: User, *, days: int, turns: int = 3) -> None:
    for offset in range(days):
        session.add(
            DailyActivity(
                user_id=user.id, local_day=WEEK_START + timedelta(days=offset), turns=turns
            )
        )
    await session.flush()


async def titled_thread(session: AsyncSession, user: User, title: str, *, at: datetime) -> None:
    thread = Thread(user_id=user.id, title=title, title_generated=True)
    session.add(thread)
    await session.flush()
    session.add(
        Message(
            thread_id=thread.id,
            role=MessageRole.USER,
            content="A question",
            branch_root_id=uuid.uuid4(),
            sequence=1,
            created_at=at,
        )
    )
    await session.flush()


# ------------------------------------------------------------- silence by default ---


async def test_a_week_with_nothing_in_it_produces_no_recap(session: AsyncSession) -> None:
    """§17.3: "if a week had nothing genuinely worth reporting, no recap generates for it".

    `None` before any model call is made, so a quiet week costs nothing at all — the
    generator does not discover it has nothing to say after paying to find out.
    """
    user = await account(session)

    facts = await recaps.collect(
        session,
        user.id,
        week_start=WEEK_START,
        week_end=WEEK_END,
        include_tasks=False,
        language=Language.EN,
    )

    assert facts is None


async def test_a_week_with_one_studied_day_is_worth_reporting(session: AsyncSession) -> None:
    """The threshold is one qualifying day: a student who studied at all has a week worth
    describing, and one who did not has nothing that could be said without inventing it."""
    user = await account(session)
    await studied(session, user, days=1, turns=2)

    facts = await recaps.collect(
        session,
        user.id,
        week_start=WEEK_START,
        week_end=WEEK_END,
        include_tasks=False,
        language=Language.EN,
    )

    assert facts is not None
    assert facts.days_studied == 1
    assert facts.turns == 2


async def test_an_unusable_phrasing_produces_no_recap_rather_than_an_empty_one(
    session: AsyncSession,
) -> None:
    """A blank summary would be the hollow "quiet week" §17.3 forbids, arriving through a
    provider hiccup instead of through a design decision."""
    assert recaps.clean("   \n  ") is None
    assert recaps.clean("Your week.") == "Your week."


def test_the_summary_is_bounded_by_a_slice_rather_than_by_an_instruction() -> None:
    """An instruction is a request; a slice is a guarantee."""
    phrased = recaps.clean("word " * 5_000)

    assert phrased is not None
    assert len(phrased) == recaps.MAX_SUMMARY_CHARACTERS


# ---------------------------------------------------------- everything happened ---


async def test_the_topics_are_threads_real_activity_touched(session: AsyncSession) -> None:
    """§17.3 asks for "which courses/topics real thread activity touched", and a thread's
    generated title is exactly that signal already computed (§18.3)."""
    user = await account(session)
    await studied(session, user, days=2)
    await titled_thread(
        session, user, "Thermodynamics week 3", at=datetime(2026, 9, 1, 10, tzinfo=UTC)
    )
    await titled_thread(
        session, user, "Outside the window", at=datetime(2026, 9, 20, 10, tzinfo=UTC)
    )

    facts = await recaps.collect(
        session,
        user.id,
        week_start=WEEK_START,
        week_end=WEEK_END,
        include_tasks=False,
        language=Language.EN,
    )

    assert facts is not None
    assert facts.topics == ("Thermodynamics week 3",)


async def course(session: AsyncSession, name_en: str | None, name_ar: str | None) -> Course:
    """One course of a made-up curated university, as `tests.conftest.catalogue_course` makes
    one, over this module's bare session."""
    university = University(
        match_key=f"northfield {uuid.uuid4().hex}",
        canonical_name_en="Northfield University",
        canonical_name_ar="جامعة نورثفيلد",
        curated=True,
    )
    session.add(university)
    await session.flush()
    made = Course(
        university_id=university.id,
        name_en=name_en,
        name_ar=name_ar,
        match_key=normalise(name_en or name_ar or ""),
        search_key=catalogue.search_key(name_en, name_ar, None),
    )
    session.add(made)
    await session.flush()
    return made


async def filed_thread(session: AsyncSession, user: User, filed: Course, *, at: datetime) -> None:
    """A conversation filed under `filed`, with one of the student's messages at `at`."""
    thread = Thread(user_id=user.id, title=f"About {filed.id}", course_id=filed.id)
    session.add(thread)
    await session.flush()
    session.add(
        Message(
            thread_id=thread.id,
            role=MessageRole.USER,
            content="A question",
            branch_root_id=uuid.uuid4(),
            sequence=1,
            created_at=at,
        )
    )
    await session.flush()


async def test_the_courses_are_the_catalogues_names_in_the_recaps_language(
    session: AsyncSession,
) -> None:
    """Item 8: the courses the week's conversations were filed under, by the catalogue's own
    names, in the language the recap is phrased in — a course published in one language named in
    it — and not a course studied outside the week."""
    user = await account(session)
    await studied(session, user, days=2)
    during = datetime(2026, 9, 2, 10, tzinfo=UTC)
    data = await course(session, "Data Structures", "هياكل البيانات")
    arabic_only = await course(session, None, "الفقه المقارن")
    later = await course(session, "Thermodynamics", "الديناميكا الحرارية")
    await filed_thread(session, user, data, at=during)
    await filed_thread(session, user, arabic_only, at=during)
    await filed_thread(session, user, later, at=datetime(2026, 9, 20, 10, tzinfo=UTC))

    english = await recaps.collect(
        session,
        user.id,
        week_start=WEEK_START,
        week_end=WEEK_END,
        include_tasks=False,
        language=Language.EN,
    )
    arabic = await recaps.collect(
        session,
        user.id,
        week_start=WEEK_START,
        week_end=WEEK_END,
        include_tasks=False,
        language=Language.AR,
    )

    assert english is not None and arabic is not None
    assert english.courses == ("Data Structures", "الفقه المقارن")
    assert set(arabic.courses) == {"هياكل البيانات", "الفقه المقارن"}
    assert english.as_json()["courses"] == ["Data Structures", "الفقه المقارن"]


async def test_a_week_outside_any_course_names_none(session: AsyncSession) -> None:
    user = await account(session)
    await studied(session, user, days=1)
    await titled_thread(session, user, "Unfiled", at=datetime(2026, 9, 1, 10, tzinfo=UTC))

    facts = await recaps.collect(
        session,
        user.id,
        week_start=WEEK_START,
        week_end=WEEK_END,
        include_tasks=False,
        language=Language.EN,
    )

    assert facts is not None
    assert facts.courses == ()
    assert facts.as_json()["courses"] == []


async def test_a_soft_deleted_turn_does_not_put_its_thread_in_the_recap(
    session: AsyncSession,
) -> None:
    """A message a student deleted is one Eulen does not bring back (§4.6).

    A recap naming a thread only through a deleted turn would do exactly that.
    """
    user = await account(session)
    await studied(session, user, days=1)
    thread = Thread(user_id=user.id, title="Deleted conversation", title_generated=True)
    session.add(thread)
    await session.flush()
    session.add(
        Message(
            thread_id=thread.id,
            role=MessageRole.USER,
            content="A question",
            branch_root_id=uuid.uuid4(),
            sequence=1,
            created_at=datetime(2026, 9, 1, 10, tzinfo=UTC),
            deleted_at=datetime(2026, 9, 2, 10, tzinfo=UTC),
        )
    )
    await session.flush()

    facts = await recaps.collect(
        session,
        user.id,
        week_start=WEEK_START,
        week_end=WEEK_END,
        include_tasks=False,
        language=Language.EN,
    )

    assert facts is not None
    assert facts.topics == ()


async def _written(session: AsyncSession, thread: Thread, author: User, *, at: datetime) -> None:
    session.add(
        Message(
            thread_id=thread.id,
            role=MessageRole.USER,
            author_user_id=author.id,
            content="A question",
            branch_root_id=uuid.uuid4(),
            sequence=1,
            created_at=at,
        )
    )
    await session.flush()


async def test_the_topics_are_the_students_own_activity_wherever_it_happened(
    session: AsyncSession,
) -> None:
    """A week spent studying in a group's shared thread is a week of study (§16.5.1), and
    what someone else wrote in a thread of the student's is not the student's activity."""
    user = await account(session)
    classmate = User(email="classmate@example.edu.jo", email_verified_at=datetime.now(UTC))
    session.add(classmate)
    await session.flush()
    await studied(session, user, days=2)
    theirs = Thread(user_id=classmate.id, title="Group revision", title_generated=True)
    mine = Thread(user_id=user.id, title="Only the group wrote here", title_generated=True)
    session.add_all([theirs, mine])
    await session.flush()
    during = datetime(2026, 9, 2, 10, tzinfo=UTC)
    await _written(session, theirs, user, at=during)
    await _written(session, mine, classmate, at=during)

    facts = await recaps.collect(
        session,
        user.id,
        week_start=WEEK_START,
        week_end=WEEK_END,
        include_tasks=False,
        language=Language.EN,
    )

    assert facts is not None
    assert facts.topics == ("Group revision",)


async def test_monitoring_results_are_max_only(session: AsyncSession) -> None:
    """§17.3: Max only, "since Plus and Pro have no agent tasks to report on".

    A "what your tasks found" section for a Plus student would be a heading with nothing
    honest under it.
    """
    user = await account(session)
    await studied(session, user, days=3)

    without = await recaps.collect(
        session,
        user.id,
        week_start=WEEK_START,
        week_end=WEEK_END,
        include_tasks=False,
        language=Language.EN,
    )

    assert without is not None
    assert without.task_results == ()


async def test_the_week_is_measured_as_of_its_last_day_not_as_of_the_sweep(
    session: AsyncSession,
) -> None:
    """The defect this holds: the streak was read when the sweep ran, so studying on the
    Monday the recap was generated lengthened the streak it reported for the week before, and
    could add a milestone the week never reached. What the student did after `WEEK_END` is
    not read at all."""
    user = await account(session)
    await studied(session, user, days=7)
    session.add(DailyActivity(user_id=user.id, local_day=WEEK_END + timedelta(days=1), turns=4))
    await session.flush()

    facts = await recaps.collect(
        session,
        user.id,
        week_start=WEEK_START,
        week_end=WEEK_END,
        include_tasks=False,
        language=Language.EN,
    )

    assert facts is not None
    assert (facts.days_studied, facts.turns, facts.streak_days) == (7, 21, 7)
    assert facts.milestones == (3, 7)


async def test_milestones_are_only_the_rungs_the_week_actually_reached(
    session: AsyncSession,
) -> None:
    """A rung belongs to the week when a day of the week reached it. A long streak reached its
    lower rungs before the week began — reporting them again would be a fabricated
    achievement — and one that broke before the week ended still reached what it reached."""
    user = await account(session)
    for offset in range(1, 28):
        session.add(
            DailyActivity(user_id=user.id, local_day=WEEK_START - timedelta(days=offset), turns=1)
        )
    # Monday to Friday: the run reaches 30 on Wednesday, and the weekend is not studied.
    await studied(session, user, days=5)

    facts = await recaps.collect(
        session,
        user.id,
        week_start=WEEK_START,
        week_end=WEEK_END,
        include_tasks=False,
        language=Language.EN,
    )

    assert facts is not None
    assert facts.milestones == (30,)
    assert facts.streak_days == 0, "a run that ended on Friday is broken by Sunday's end"


async def test_a_run_the_last_day_did_not_extend_is_broken_by_the_weeks_close(
    session: AsyncSession,
) -> None:
    """Sunday is over when the recap is made. A run that ended on Saturday was alive while
    Sunday could still extend it, and broken once it had not — the recap reports what the
    Dashboard says the Monday after, not what it said on Sunday afternoon."""
    user = await account(session)
    await studied(session, user, days=6)
    sunday_studier = await account_named(session, "sunday@example.edu.jo")
    await studied(session, sunday_studier, days=7)

    ended_saturday = await recaps.collect(
        session,
        user.id,
        week_start=WEEK_START,
        week_end=WEEK_END,
        include_tasks=False,
        language=Language.EN,
    )
    ended_sunday = await recaps.collect(
        session,
        sunday_studier.id,
        week_start=WEEK_START,
        week_end=WEEK_END,
        include_tasks=False,
        language=Language.EN,
    )

    assert ended_saturday is not None and ended_sunday is not None
    assert (ended_saturday.streak_days, ended_saturday.milestones) == (0, (3,))
    assert (ended_sunday.streak_days, ended_sunday.milestones) == (7, (3, 7))


# ---------------------------------------------------------- the phrasing request ---


def test_the_request_carries_the_facts_and_the_no_invention_instruction() -> None:
    """ "Use only the facts listed below" is the load-bearing clause, and the facts beside
    it in the row are the durable check on whether it held."""
    facts = recaps.Facts(
        week_start=WEEK_START,
        week_end=WEEK_END,
        days_studied=4,
        turns=17,
        streak_days=9,
        topics=("Thermodynamics week 3",),
        task_results=(),
        milestones=(7,),
    )

    [message] = recaps.request_messages(facts, Language.EN)

    assert message.role == "user"
    assert recaps.INSTRUCTION_EN in message.content
    assert "Days studied: 4 of 7" in message.content
    assert "Thermodynamics week 3" in message.content
    # Nothing about tasks, because there were none — an empty section is a section about
    # nothing, and the model is given the absence rather than a placeholder.
    assert "Task findings" not in message.content
    # Nor about courses: a week spent outside them is phrased exactly as before courses existed.
    assert "Courses:" not in message.content


def test_the_request_names_the_weeks_courses_when_there_are_some() -> None:
    facts = recaps.Facts(
        week_start=WEEK_START,
        week_end=WEEK_END,
        days_studied=3,
        turns=9,
        streak_days=3,
        topics=("Heaps and priority queues",),
        task_results=(),
        milestones=(),
        courses=("Data Structures", "Wave Mechanics"),
    )

    [message] = recaps.request_messages(facts, Language.EN)

    assert "Courses: Data Structures; Wave Mechanics" in message.content


def test_a_week_studied_on_cards_alone_says_so_and_mentions_no_messages() -> None:
    """§32.135: a week of card reviews is worth a recap, and "0 messages" is not what it was."""
    facts = recaps.Facts(
        week_start=WEEK_START,
        week_end=WEEK_END,
        days_studied=3,
        turns=0,
        streak_days=3,
        topics=(),
        task_results=(),
        milestones=(3,),
        cards_reviewed=48,
    )

    [message] = recaps.request_messages(facts, Language.EN)

    assert "Study cards reviewed: 48" in message.content
    assert "Messages exchanged" not in message.content
    assert facts.as_json()["cards_reviewed"] == 48


async def test_a_week_studied_by_reading_alone_says_how_many_pages(session: AsyncSession) -> None:
    """§32.142: the week's pages come from the roll and are named to the phrasing call, and a week
    without any says nothing of them."""
    user = await account(session)
    for offset in (1, 4):
        session.add(
            DailyActivity(
                user_id=user.id, local_day=WEEK_START + timedelta(days=offset), pages_read=9
            )
        )
    await session.flush()

    facts = await recaps.collect(
        session,
        user.id,
        week_start=WEEK_START,
        week_end=WEEK_END,
        include_tasks=False,
        language=Language.EN,
    )

    assert facts is not None
    assert (facts.days_studied, facts.pages_read) == (2, 18)
    assert facts.as_json()["pages_read"] == 18
    [message] = recaps.request_messages(facts, Language.EN)
    assert "Pages read: 18" in message.content
    assert "Messages exchanged" not in message.content
    [without] = recaps.request_messages(replace(facts, pages_read=0), Language.EN)
    assert "Pages read" not in without.content


async def test_the_weeks_reviewed_cards_are_the_sum_of_its_days(session: AsyncSession) -> None:
    user = await account(session)
    for offset in (0, 2):
        session.add(
            DailyActivity(
                user_id=user.id, local_day=WEEK_START + timedelta(days=offset), cards_reviewed=10
            )
        )
    await session.flush()

    facts = await recaps.collect(
        session,
        user.id,
        week_start=WEEK_START,
        week_end=WEEK_END,
        include_tasks=False,
        language=Language.EN,
    )

    assert facts is not None
    assert (facts.days_studied, facts.turns, facts.cards_reviewed) == (2, 0, 20)


def test_the_instruction_exists_in_both_languages() -> None:
    """§22.1: there is no way to declare a user-visible string here while writing only one
    language of it."""
    facts = recaps.Facts(
        week_start=WEEK_START,
        week_end=WEEK_END,
        days_studied=1,
        turns=1,
        streak_days=1,
        topics=(),
        task_results=(),
        milestones=(),
    )

    assert recaps.INSTRUCTION_AR in recaps.request_messages(facts, Language.AR)[0].content
    assert recaps.INSTRUCTION_EN in recaps.request_messages(facts, Language.EN)[0].content


def test_the_phrasing_call_has_no_triggering_turn_and_is_therefore_platform_cost() -> None:
    """§18.9 Group A, and §9.4's enum is closed — so the recap shares
    `agent_task` and stays separable on the other axis.

    §17.3 itself says "generation is a scheduled job (§14.2)", which is what `agent_task`
    classifies. A recap call has no student and every real agent task does, so
    `purpose = 'agent_task' AND user_id IS NULL` is the recap and nothing else.
    """
    from eulen.accounts.ledger import Purpose

    facts = recaps.Facts(
        week_start=WEEK_START,
        week_end=WEEK_END,
        days_studied=1,
        turns=1,
        streak_days=1,
        topics=(),
        task_results=(),
        milestones=(),
    )

    levels = reasoning_levels(load_settings(Environment.TEST))
    request = recaps.build_request(facts, Language.EN, levels)

    assert request.purpose is Purpose.AGENT_TASK
    # And at the internal level rather than the student's own: this is Aimware's own cost,
    # so a preference about answer quality does not get to spend it (§9.5, §18.9 Group A).
    assert request.effort == levels.internal == "low"


# ------------------------------------------------------------------ idempotency ---


async def test_a_second_store_for_the_same_week_is_declined(session: AsyncSession) -> None:
    """§24.3's at-least-once execution: a retried sweep produces neither a second recap nor
    a second notification for the same seven days."""
    user = await account(session)
    facts = recaps.Facts(
        week_start=WEEK_START,
        week_end=WEEK_END,
        days_studied=4,
        turns=17,
        streak_days=9,
        topics=(),
        task_results=(),
        milestones=(),
    )

    first = await recaps.store(
        session, user.id, facts=facts, summary="You studied four days.", language=Language.EN
    )
    second = await recaps.store(
        session, user.id, facts=facts, summary="A second attempt.", language=Language.EN
    )

    assert first is not None
    assert second is None


async def test_the_stored_facts_are_what_the_summary_must_be_checkable_against(
    session: AsyncSession,
) -> None:
    """Both halves in one row, so "everything in it actually happened" is verifiable
    afterwards without re-running the generator."""
    user = await account(session)
    facts = recaps.Facts(
        week_start=WEEK_START,
        week_end=WEEK_END,
        days_studied=4,
        turns=17,
        streak_days=9,
        topics=("Thermodynamics week 3",),
        task_results=(),
        milestones=(7,),
    )

    stored = await recaps.store(
        session, user.id, facts=facts, summary="You studied four days.", language=Language.EN
    )

    assert stored is not None
    assert stored.facts["days_studied"] == 4
    assert stored.facts["topics"] == ["Thermodynamics week 3"]
    assert stored.facts["milestones"] == [7]


async def test_the_full_recap_is_the_students_and_is_never_gated_behind_a_share(
    session: AsyncSession,
) -> None:
    """§17.3: "the full recap is always available to the student first, complete... never a
    teaser requiring a share to unlock".

    The row is the whole recap — the summary and every fact — and nothing on it is held back
    for a share to unlock.
    """
    user = await account(session)
    facts = recaps.Facts(
        week_start=WEEK_START,
        week_end=WEEK_END,
        days_studied=2,
        turns=5,
        streak_days=2,
        topics=(),
        task_results=(),
        milestones=(),
    )
    stored = await recaps.store(
        session, user.id, facts=facts, summary="Two days this week.", language=Language.EN
    )

    assert stored is not None
    assert stored.summary == "Two days this week."
    assert stored.facts["days_studied"] == 2 and stored.facts["turns"] == 5


# ----------------------------------------------------------------- the cadence ---


def test_the_window_is_the_seven_days_prior_to_the_week_the_job_runs_in() -> None:
    """§17.3: "once a week, at the start of the week, summarizing the seven days prior".

    A recap of a week still in progress would be wrong by Wednesday.
    """
    monday = date(2026, 9, 7)

    assert recaps.week_bounds(monday) == (date(2026, 8, 31), date(2026, 9, 6))
    # A run later in the same week reports the same window — the cadence is fixed, not
    # rolling per run.
    assert recaps.week_bounds(date(2026, 9, 10)) == (date(2026, 8, 31), date(2026, 9, 6))


# --------------------------------------------------- §17.3's task clause (Max) ---


async def monitored(
    session: AsyncSession,
    user: User,
    instruction: str,
    *,
    at: datetime,
    status: TaskRunStatus = TaskRunStatus.SUCCEEDED,
    surfaced: bool = True,
) -> None:
    """One monitoring task and one of its runs, at `at`."""
    task = ScheduledTask(
        user_id=user.id,
        kind=TaskKind.RECURRING_MONITORING,
        instruction=instruction,
        schedule_kind=ScheduleKind.RECURRING,
        rrule="FREQ=DAILY",
        timezone="Asia/Amman",
        next_run_at=at + timedelta(days=1),
        status=TaskStatus.ACTIVE,
    )
    session.add(task)
    await session.flush()
    session.add(
        TaskRun(
            task_id=task.id,
            scheduled_instant=at,
            started_at=at,
            finished_at=at,
            status=status,
            surfaced=surfaced,
            result_ref="thread:1",
        )
    )
    await session.flush()


async def test_max_is_told_only_what_its_monitoring_tasks_actually_surfaced(
    session: AsyncSession,
) -> None:
    """§17.3's task clause is Max-only, and §14.1 makes a finding the exception.

    A run that failed, or that ran and found nothing (`surfaced=False`), is not a result the
    student can act on; a run outside the week belongs to another week's recap. Carrying any
    of them would put a heading over work that did not produce it.
    """
    user = await account(session)
    await studied(session, user, days=2)
    inside = datetime(2026, 9, 1, 9, 0, tzinfo=UTC)

    await monitored(session, user, "Watch the thermodynamics syllabus page", at=inside)
    await monitored(session, user, "A run that failed", at=inside, status=TaskRunStatus.FAILED)
    await monitored(session, user, "A run that found nothing", at=inside, surfaced=False)
    await monitored(session, user, "The week before", at=datetime(2026, 8, 30, 23, 0, tzinfo=UTC))

    facts = await recaps.collect(
        session,
        user.id,
        week_start=WEEK_START,
        week_end=WEEK_END,
        include_tasks=True,
        language=Language.EN,
    )

    assert facts is not None
    assert facts.task_results == ("Watch the thermodynamics syllabus page",)

    # And they reach the phrasing call, which is the only reader of `task_results`.
    prompt = recaps.request_messages(facts, Language.EN)[0]
    assert "Task findings: Watch the thermodynamics syllabus page" in prompt.content
    # A student with no findings is told none: the line is absent, not empty.
    quiet = recaps.Facts(
        week_start=WEEK_START,
        week_end=WEEK_END,
        days_studied=2,
        turns=2,
        streak_days=2,
        topics=(),
        task_results=(),
        milestones=(),
    )
    assert "Task findings:" not in recaps.request_messages(quiet, Language.EN)[0].content


async def test_a_finding_is_named_by_a_bounded_run_of_the_tasks_own_words(
    session: AsyncSession,
) -> None:
    """The instruction is the student's words for what they asked Eulen to watch.

    It is collapsed and bounded, so the model-visible payload stays inside this module's
    `## Model Experience` declaration, and a task does not read one way here and another on
    the Dashboard's cards, which call the same `label`.
    """
    user = await account(session)
    await studied(session, user, days=1)
    at = datetime(2026, 9, 1, 9, 0, tzinfo=UTC)

    await monitored(session, user, "Watch " + "the syllabus page " * 20, at=at)
    await monitored(session, user, "   Watch   the   reading list  ", at=at)

    facts = await recaps.collect(
        session,
        user.id,
        week_start=WEEK_START,
        week_end=WEEK_END,
        include_tasks=True,
        language=Language.EN,
    )

    assert facts is not None
    assert "Watch the reading list" in facts.task_results
    bounded = [label for label in facts.task_results if label.endswith("\u2026")]
    assert len(bounded) == 1
    assert len(bounded[0]) == MAX_LABEL_CHARACTERS


async def test_idle_is_handed_no_task_findings_at_all(session: AsyncSession) -> None:
    """`include_tasks=False` is the Idle answer: nothing is queried and nothing is carried."""
    user = await account(session)
    await studied(session, user, days=1)
    await monitored(session, user, "Watch the syllabus", at=datetime(2026, 9, 1, 9, 0, tzinfo=UTC))

    facts = await recaps.collect(
        session,
        user.id,
        week_start=WEEK_START,
        week_end=WEEK_END,
        include_tasks=False,
        language=Language.EN,
    )

    assert facts is not None
    assert facts.task_results == ()
