"""Who a piece of work is for, as every surface's model is told it (`eulen/inference/audience.py`).

What is held here is the difference the role makes, and the discipline around it: each role is told
apart by what the person does, guidance is sent only with the message it is for, nothing private
travels to another surface, and a course's outline never grows past its bound.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time
from decimal import Decimal

import pytest

from eulen.accounts.catalogue import Assessed, CourseContext, Grading, Outline
from eulen.accounts.exams import SavedExam
from eulen.accounts.models import Course, Exam, Role, User
from eulen.agent import tasks
from eulen.chat import follow_ups
from eulen.inference import audience
from eulen.inference.audience import BRIEF_CLOSE, Audience, Purpose, brief
from eulen.inference.tokens import count_text


def test_each_role_is_told_apart_by_what_the_person_does() -> None:
    """The micro-detail the role exists for: a student sits exams, a lecturer writes them, and a
    researcher is assumed to do neither."""
    assert set(audience.STANCES) == set(Role)
    student, lecturer, researcher = (
        audience.STANCES[role] for role in (Role.STUDENT, Role.LECTURER, Role.RESEARCHER)
    )
    assert "sit exams" in student
    assert "write, set and mark the exams" in lecturer
    assert "Never speak to them as someone studying it" in lecturer
    assert "Do not assume a degree they are taking, courses, exams" in researcher
    assert all(count_text(stance) <= 90 for stance in audience.STANCES.values())


@pytest.mark.parametrize(
    ("who", "expected"),
    [
        (
            Audience(Role.STUDENT, "Northfield University", "Physics", 2, "Jordan"),
            "They are in the second year of Physics at Northfield University, Jordan.",
        ),
        (
            Audience(Role.LECTURER, "Northfield University", None, None, "Jordan"),
            "They teach at Northfield University, Jordan.",
        ),
        (
            Audience(Role.RESEARCHER, "Northfield University", "Physics"),
            "Their field is Physics. They work at Northfield University.",
        ),
        (Audience(Role.RESEARCHER, major="Physics"), "Their field is Physics."),
        (Audience(Role.RESEARCHER, country="Jordan"), None),
        (Audience(Role.LECTURER), None),
        # A university the catalogue does not hold: still at one, in the country they gave.
        (
            Audience(Role.STUDENT, academic_year=3, country="Jordan"),
            "They are in the third year of a degree at a university in Jordan.",
        ),
        (Audience(Role.STUDENT, country="Jordan"), "They study at a university in Jordan."),
        (Audience(Role.LECTURER, country="Jordan"), "They teach at a university in Jordan."),
        (Audience(Role.STUDENT), None),
        (Audience(university="Northfield University"), "They are at Northfield University."),
        (Audience(), None),
    ],
)
def test_where_they_study_teach_or_research_is_said_in_their_roles_terms(
    who: Audience, expected: str | None
) -> None:
    assert who.studies() == expected


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Write me an exam on sorting algorithms", {Purpose.EXAM}),
        ("my midterm is on Thursday", {Purpose.EXAM}),
        ("give me past papers for this", {Purpose.EXAM}),
        ("بدي امتحان على خوارزميات الترتيب", {Purpose.EXAM}),
        ("عندي ميدترم بكرا", {Purpose.EXAM}),
        ("وللامتحان شو لازم أعرف؟", {Purpose.EXAM}),
        ("كيف أدرس عالفاينل؟", {Purpose.EXAM}),
        ("اعمل أسئلة سنوات للمادة", {Purpose.EXAM}),
        ("how many marks is this worth on the exam?", {Purpose.EXAM, Purpose.MARKS}),
        ("كيف أحسب معدلي التراكمي", {Purpose.MARKS}),
        ("وللتصحيح شو المعايير؟", {Purpose.MARKS}),
        ("صحّح إجابتي", {Purpose.MARKS}),
        ("what is my GPA", {Purpose.MARKS}),
        ("Is this solution right?", {Purpose.MARKS}),
        ("is my answer correct", {Purpose.MARKS}),
        ("Check my solution step by step", {Purpose.MARKS}),
        ("Did I solve this correctly?", {Purpose.MARKS}),
        ("Where did I go wrong here?", {Purpose.MARKS}),
        ("هل حلي صحيح؟", {Purpose.MARKS}),
        ("هل هذا الحل صح", {Purpose.MARKS}),
        ("راجع حلي", {Purpose.MARKS}),
        ("تأكد من الحل", {Purpose.MARKS}),
        ("وين غلطي؟", {Purpose.MARKS}),
        ("Test me on this chapter", {Purpose.EXAM}),
        ("Give me some practice questions", {Purpose.EXAM}),
        ("ask me five questions on this", {Purpose.EXAM}),
        ("practise problems on integration", {Purpose.EXAM}),
        ("اختبرني", {Purpose.EXAM}),
        ("اسألني أسئلة على الفصل", {Purpose.EXAM}),
        ("بدي تمارين على التكامل", {Purpose.EXAM}),
        ("أسئلة تدريبية على الوحدة", {Purpose.EXAM}),
        ("is this a right triangle?", set()),
        ("check the weather data", set()),
        ("what is the test statistic here", set()),
        ("does this work for negative numbers", set()),
        ("اشرح لي الحل خطوة خطوة", set()),
        ("explain mitosis", set()),
        ("اشرح لي الانقسام المتساوي", set()),
        ("for example, what examines the cell?", set()),
        ("the final chapter of the book", set()),
    ],
)
def test_a_message_is_read_for_exams_and_marks_in_both_languages(
    message: str, expected: set[Purpose]
) -> None:
    assert audience.purposes_of(message) == expected


def test_a_short_follow_up_continues_what_the_last_message_was_about() -> None:
    """ "Make them harder" is about the exam the message before it asked for; a long message that
    names nothing of the kind is about something else."""
    asked = "Write an exam on sorting"

    assert audience.purposes_of("make them harder", asked) == {Purpose.EXAM}
    assert audience.purposes_of("explain how photosynthesis works " * 4, asked) == set()
    assert audience.purposes_of("now the marking scheme", asked) == {Purpose.MARKS}


def test_the_same_request_is_guided_oppositely_for_a_student_and_a_lecturer() -> None:
    exam = frozenset({Purpose.EXAM})
    student = audience.guidance(Role.STUDENT, exam)
    lecturer = audience.guidance(Role.LECTURER, exam)

    assert student is not None and "hold the answers back" in student
    assert lecturer is not None and "They are writing this exam, not taking it" in lecturer
    assert "Do not quiz them" in lecturer
    assert audience.guidance(Role.LECTURER, frozenset()) is None
    assert audience.guidance(None, exam) is None
    assert audience.guidance(Role.RESEARCHER, frozenset({Purpose.MARKS})) is None


def test_another_surface_is_told_the_work_and_nothing_private() -> None:
    """A brief is the stance and the studies. The name, the residence and what is remembered stay
    with the chat, and work a group reads carries no brief at all (§16.5.1)."""
    user = User(
        email="reader@example.edu",
        display_name="Layla",
        residence="Irbid",
        role=Role.LECTURER,
        country="JO",
    )
    told = audience.brief(audience.audience_from(user, "Northfield University", None))

    assert told is not None
    assert "They teach at Northfield University, Jordan." in told
    assert "Layla" not in told and "Irbid" not in told
    assert audience.brief(None) is None
    assert audience.brief(Audience()) is None
    assert audience.briefed(None, "Do it.") == "Do it."
    assert audience.briefed(Audience(Role.STUDENT), "Do it.").endswith("\n\nDo it.")


def _course(**outline: object) -> CourseContext:
    return CourseContext(
        id=uuid.uuid4(),
        university_id=uuid.uuid4(),
        label="Waves (WAV 210), Northfield University",
        terms="Waves WAV 210",
        prerequisites=("Calculus I",),
        outline=Outline.model_validate(outline),
    )


def test_a_course_is_described_by_what_each_role_needs_of_it() -> None:
    course = _course(
        description_en="How waves travel.",
        description_ar="كيف تنتقل الأمواج.",
        topics=["Superposition", "Doppler effect"],
        outcomes=["Solve the wave equation"],
        textbooks=["A Book Of Waves"],
        assessment=[Assessed(name="Final exam", percent=Decimal(50))],
    )
    student = "\n".join(audience.course_lines(course, Role.STUDENT, arabic=False))
    lecturer = "\n".join(audience.course_lines(course, Role.LECTURER, arabic=True))

    assert "It covers: Superposition; Doppler effect." in student
    assert "It builds on: Calculus I." in student
    assert student.endswith("By the end they should: Solve the wave equation.")
    assert "Final exam 50%" in student and "This term's may differ" in student
    assert "By the end its students should: Solve the wave equation." in lecturer
    assert "builds on" not in lecturer
    assert "كيف تنتقل الأمواج." in lecturer
    assert "A Book Of Waves" not in student + lecturer


def test_a_courses_outline_never_grows_past_its_bound() -> None:
    course = _course(
        description_en="word " * 390,
        topics=["topic " * 40] * 30,
        outcomes=["outcome " * 30] * 20,
        assessment=[{"name": "Part " * 30, "percent": 5}] * 12,
    )
    lines = audience.course_lines(course, Role.LECTURER, arabic=False)

    assert sum(map(len, lines)) <= audience.COURSE_CHARACTERS
    assert audience.course_lines(_course(), Role.RESEARCHER, arabic=False) == (
        "This conversation is about the course Waves (WAV 210), Northfield University.",
    )


def test_a_universitys_marking_is_stated_from_what_it_publishes() -> None:
    grading = Grading(
        scale="percentage", out_of=Decimal(100), pass_mark=Decimal(50), minimum_average=Decimal(60)
    )

    assert audience.grading_line(grading, "Northfield University") == (
        "At Northfield University, a course is passed at 50 out of 100; the cumulative average "
        "must stay at 60 or above, out of 100."
    )


def test_a_scheduled_preparation_and_next_questions_follow_the_role() -> None:
    """The same deadline is study material for a student, an exam for the lecturer setting it and
    neither for a researcher; a lecturer is never offered a question that quizzes them."""
    assert set(tasks.DEADLINE_PREP_TEMPLATES) == {None, *Role}
    assert "study material" in tasks.DEADLINE_PREP_TEMPLATES[Role.STUDENT]
    assert "separate marking scheme" in tasks.DEADLINE_PREP_TEMPLATES[Role.LECTURER]
    assert "study" not in tasks.DEADLINE_PREP_TEMPLATES[Role.RESEARCHER]

    assert set(follow_ups.FOR_ROLE) == set(Role)
    shared, _ = follow_ups.request_messages("Q", "A")
    lecturer, _ = follow_ups.request_messages("Q", "A", Role.LECTURER)
    assert shared.content == follow_ups.FOLLOW_UPS_INSTRUCTION
    assert lecturer.content == f"{shared.content}\n\n{follow_ups.FOR_ROLE[Role.LECTURER]}"


def test_work_asked_in_a_course_conversation_is_told_the_course_and_nobody_when_shared() -> None:
    """A report or a Council answer asked there is about the course, as a chat turn there is; one
    a group will read is told neither who asked nor what it is filed under."""
    told = brief(Audience(role=Role.STUDENT), ("This conversation is about Wave Mechanics.",))

    assert told is not None
    assert told.splitlines()[-2:] == ["This conversation is about Wave Mechanics.", BRIEF_CLOSE]
    assert brief(None, ("This conversation is about Wave Mechanics.",)) is None


_ASKED = datetime(2027, 1, 5, 9, tzinfo=UTC)
_WAVES = Course(name_en="Waves", name_ar="الأمواج", code="WAV 210")


def _exam(day: int, *, at: time | None = None, course: Course | None = None) -> SavedExam:
    return SavedExam(
        Exam(title="Midterm", on_date=date(2027, 1, day), at_time=at, timezone="Asia/Amman"),
        course,
    )


def test_an_exam_is_told_with_its_day_and_how_far_off_it_is() -> None:
    entries = (_exam(5), _exam(6), _exam(14, at=time(9), course=_WAVES))

    student = audience.exam_line(entries, Role.STUDENT, now=_ASKED, arabic=False)
    lecturer = audience.exam_line(entries[2:], Role.LECTURER, now=_ASKED, arabic=True)

    assert student == (
        "Exams they have coming up, on the dates they saved: "
        '"Midterm", Tuesday 5 January 2027 (today); '
        '"Midterm", Wednesday 6 January 2027 (tomorrow); '
        '"Midterm" in Waves (WAV 210), Thursday 14 January 2027 at 09:00 (in 9 days). '
        "What an exam covers is not known unless they said so."
    )
    assert lecturer is not None and lecturer.startswith("Exams they are giving")
    assert "الأمواج (WAV 210)" in lecturer


def test_exams_cost_nothing_where_there_are_none_and_stay_bounded_where_there_are_many() -> None:
    assert audience.exam_line((), Role.STUDENT, now=_ASKED, arabic=False) is None
    many = audience.exam_line(
        [_exam(14, at=time(9), course=_WAVES)] * 40, Role.STUDENT, now=_ASKED, arabic=False
    )
    assert many is not None
    assert many.count("Midterm") == audience.MAX_EXAMS_TOLD
    assert count_text(many) <= 200


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Plan my week", True),
        ("what should I study first?", True),
        ("make me a study plan", True),
        ("I'm falling behind, how do I catch up?", True),
        ("help me with revision", True),
        ("شو أدرس اليوم؟", True),
        ("بدي خطة دراسة", True),
        ("ساعدني أرتب وقتي", True),
        ("وللمراجعة من وين أبدأ؟", True),
        ("كم يوم باقي؟", True),
        ("explain mitosis", False),
        ("this study found that sleep helps", False),
        ("the revised edition of the book", False),
        ("اشرح لي الانقسام المتساوي", False),
    ],
)
def test_a_message_is_read_for_planning_study_in_both_languages(
    message: str, expected: bool
) -> None:
    assert audience.plans_study(message) is expected
