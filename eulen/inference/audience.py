"""Who the work is for, as every surface's model is told it (§8.3.1).

## Model Experience

**Model-visible text:** one `STANCES` paragraph for the person's role; the sentence naming their
studies (`Audience.studies`); for a turn about a catalogue course, what its university publishes
of it (`course_lines`); how their university marks (`grading_line`); the exam dates they saved
(`exam_line`), only where the message or the conversation bears on them; and, only where the message
is about an exam or about marks, one `GUIDANCE` paragraph. `brief` is the short form the surfaces
that have no profile block of their own carry: the stance and the studies, and, for a Deep
Research run or a Council session asked in a conversation about a course, that course's lines.

**Token effect:** a stance is 55 to 75 tokens and the studies about 20 (about 15 for a student or
lecturer whose university the catalogue does not hold: the country, and a student's year), on
every chat turn of a person with a role. Guidance is 50 to 95 tokens on the turns it applies to.
A course's outline is at most `COURSE_CHARACTERS` characters, about 350 tokens, on turns about
that course alone. The marking scale is about 40 tokens (a letter scale about 130), on turns
about marks alone. Exam dates are about 25 tokens each and 25 of framing, at most `MAX_EXAMS_TOLD`
of them, so at most about 150; what the person said an exam covers adds at most
`_COVERS_CHARACTERS` characters to it, about 40 tokens (60 in Arabic); none for a person who saved
none.

**KV cache effect:** none of it is in region A or in front of the history. The stance and the
studies change only when the profile does; the rest is chosen for the message.

---

**What someone does decides what help is.** The same sentence, "help me with the exam on sorting
algorithms", asks three different things: a student wants to be ready to sit it, a lecturer wants
it written, and a researcher has said nothing about which. So the role is not a label the model is
left to interpret: each stance says what the person does, what help therefore looks like, and what
not to assume of them.

**Selected, never dumped.** Each fact earns its place on the turn it is on. The stance and the
studies are always relevant. How a course is assessed matters when the conversation is about that
course; how a university marks, when the message is about marks; when their exams are, when it is
about an exam, about planning study or about the course one is in; what makes a good exam paper,
when one is being written. What is never told is what the person did not ask to be known by in
that place: another surface gets no name, residence or memory.

**Chosen by rules, not by a model** (§32.30). `purposes_of` reads the message for the plain words
for exams and marks, in English and in Arabic. A miss costs a paragraph of guidance, since the
stance still holds, and a false match adds one that reads as harmless; a call to decide would cost
a round trip on every message.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import exams
from eulen.accounts.catalogue import CourseContext, Grading, Outline
from eulen.accounts.countries import BY_CODE
from eulen.accounts.models import Language, Role, User
from eulen.accounts.reference import normalise
from eulen.accounts.service import load_reference_names

STANCES: Final[Mapping[Role, str]] = {
    Role.STUDENT: (
        "They are a university student: they take courses and sit exams that other people set "
        "and mark. Help them understand it well enough to do it themselves, at the level of "
        "their year, and point out what is easy to lose marks on when that is useful. An exam "
        "or an assignment they mention is one they have to do."
    ),
    Role.LECTURER: (
        "They are a university lecturer: they teach courses, and they write, set and mark the "
        "exams. Work with them as a colleague who knows the subject. An exam, a course or an "
        "assignment they mention is one they are giving, and the students are theirs. Never "
        "speak to them as someone studying it, revising for it or being tested on it."
    ),
    Role.RESEARCHER: (
        "They are a researcher. Work with them as a peer: go to the methods, the evidence and "
        "its limits, and keep what is established apart from what is argued. Do not assume a "
        "degree they are taking, courses, exams, or students of theirs, and do not frame an "
        "answer as studying or teaching unless they do."
    ),
}
"""What each role does, what help is for them, and what not to assume (§5.5)."""


class Purpose(StrEnum):
    """What a message is about, where the role changes what a good answer is."""

    EXAM = "exam"
    MARKS = "marks"


GUIDANCE: Final[Mapping[tuple[Role, Purpose], str]] = {
    (Role.STUDENT, Purpose.EXAM): (
        "This is about an exam they will sit, or practice for one. If they want practice, ask "
        "it the way the exam would and hold the answers back until they have tried or asked for "
        "them; then mark what they wrote, say where the marks went, and return to what they "
        "missed. If they want to revise, start from what the exam is likely to turn on."
    ),
    (Role.LECTURER, Purpose.EXAM): (
        "They are writing this exam, not taking it. Give questions ready to set: the marks for "
        "each, a clear spread from recall to application, wording with one reading, and a "
        "length that fits the time. Put the model answers and the marking scheme after the "
        "paper, on their own, so the paper can be handed out as it stands. Do not quiz them."
    ),
    (Role.RESEARCHER, Purpose.EXAM): (
        "They have not said whether they sit, set or study this exam. Take what they say about "
        "it at face value, and ask only if the answer depends on it."
    ),
    (Role.STUDENT, Purpose.MARKS): (
        "This is about their own marks or work. When you judge an attempt, use what the "
        "question asks for, show which parts earn marks and which do not, and say what would "
        "have earned the rest. A mark you give is an estimate; their lecturer decides it."
    ),
    (Role.LECTURER, Purpose.MARKS): (
        "They are marking their students' work. Hold every answer to the scheme they gave, or "
        "propose one first if there is none. Give the marks part by part with the reason for "
        "each, treat equal answers equally, and leave a borderline case to them with both "
        "readings. Write feedback as something they could hand to that student."
    ),
}
"""What makes a good answer for this role to this kind of message, sent only with one."""

_WORK_EN: Final = r"(?:answers?|solutions?|work|working|workings|steps|proofs?|attempt|homework)"
_WORK_AR: Final = (
    r"(?:هذا |هذه )?(?:حلي|حلنا|الحل|حلولي|اجابتي|اجاباتي|الاجابه|جوابي|الجواب|خطواتي|واجبي)"
)
"""What someone asks to have checked, as they name it."""

_WORDS: Final[Mapping[Purpose, re.Pattern[str]]] = {
    # Matched against `normalise`d text: case folded, Arabic letters folded (أ to ا, ى to ي, ة to
    # ه), punctuation gone. An Arabic word may carry its article and one-letter prefixes.
    Purpose.EXAM: re.compile(
        r"\b(?:exams?|examinations?|midterms?|mid term|finals|final paper|quiz(?:zes)?"
        r"|past papers?|mock(?: paper| test)?|test paper|question bank)\b"
        r"|\b(?:test|drill|examine) (?:me|us)\b"
        r"|\bpracti[cs]e (?:\w+ )?(?:questions?|problems?|exercises?|tests?)\b"
        r"|\b(?:ask|give) (?:me|us) (?:\w+ ){0,3}(?:questions|problems|exercises)\b"
        r"|\b(?:[وفبلك]{0,2}(?:ال)?)(?:امتحان\w*|اختبار\w*|كويز\w*|فاينل|ميد|ميدترم"
        r"|اسئله سنوات|بنك اسئله|نموذج اسئله)\b"
        r"|\b(?:اختبرني|اختبرنا|امتحني|امتحنا|دربني)\b"
        r"|\b(?:اسالني|اعطني|اعطيني|عطيني|هات|بدي) (?:\w+ ){0,2}(?:اسئله|مسائل|تمارين)\b"
        r"|\b(?:ال)?(?:اسئله|مسائل|تمارين) (?:ال)?(?:تدريب\w*|للتدريب|للتدرب|للتمرن)\b"
    ),
    Purpose.MARKS: re.compile(
        r"\b(?:mark(?:s|ing)?|grad(?:e|es|ed|ing)|gpa|rubrics?|scor(?:e|es|ing)"
        r"|pass mark|passing)\b"
        rf"|\b(?:check|correct|review) (?:my|our|this|the) (?:\w+ )?{_WORK_EN}\b"
        rf"|\b(?:is|are) (?:my|our|this|these|the)(?: \w+)?(?: {_WORK_EN})? "
        r"(?:right|correct|wrong)\b(?! (?:angle|triangle))"
        r"|\b(?:did|have) (?:i|we) (?:get|got|do|done|solve|solved|answer|answered) (?:\w+ )?"
        r"(?:right|correctly|wrong)\b"
        r"|\b(?:where|what) (?:did|have) (?:i|we) (?:go|gone|do|done|get|got) (?:\w+ )?wrong\b"
        r"|\bmy mistakes?\b"
        r"|\b(?:[وفبلك]{0,2}(?:ال)?)(?:علام(?:ه|ات|تي|تك)|درجات?|درجه|معدل\w*|تصحيح\w*|صحح\w*"
        r"|اصحح\w*|سلم التصحيح|روبرك)\b"
        rf"|\b(?:راجع|شوف|افحص|دقق|شيك|تاكد|تحقق)(?: لي)?(?: من| علي)? {_WORK_AR}\b"
        rf"|\b{_WORK_AR}(?: \w+)? (?:صح|صحيح|صحيحه|خطا|خاطئ|خاطئه|غلط)\b"
        r"|\b(?:وين|اين) (?:ال)?(?:غلط\w*|خطا\w*|اخطات|غلطت)\b"
    ),
}

_PLANNING: Final = re.compile(
    r"\b(?:revis(?:e|ing|ion)|study(?:ing)? (?:plan|schedule|timetable)|what (?:should|do) i study"
    r"|plan my|schedule my|prioriti[sz]e|catch up|falling behind|days? left|time left)\b"
    r"|\b(?:[وفبلك]{0,2}(?:ال)?)(?:مراجعه|اراجع|خطه (?:دراسه|دراسيه|مراجعه)|جدول (?:دراسه|دراسي)"
    r"|(?:شو|ماذا|ايش) ادرس|ارتب (?:وقتي|دراستي)|كم (?:يوم|باقي|بقي))\b"
)
"""A message about how to spend the time there is, in `normalise`d text as `_WORDS` is: what to
study first depends on which exam is next, though it names none."""


def plans_study(message: str) -> bool:
    """Whether `message` asks how to spend the study time there is."""
    return _PLANNING.search(normalise(message)) is not None


FOLLOW_UP_CHARACTERS: Final = 80
"""A message this short that names no purpose of its own ("make them harder") is read together
with the one before it, whose work it continues."""


def purposes_of(message: str, previous: str | None = None) -> frozenset[Purpose]:
    """What `message` is about, among what a role answers differently."""
    found = _named(message)
    if not found and previous is not None and len(message) <= FOLLOW_UP_CHARACTERS:
        return _named(previous)
    return found


def _named(message: str) -> frozenset[Purpose]:
    text = normalise(message)
    return frozenset(purpose for purpose, words in _WORDS.items() if words.search(text))


GUIDANCE_OPEN: Final = "[how to help them with this message]"
GUIDANCE_CLOSE: Final = "[end of how to help them with this message]"


def guidance(role: Role | None, purposes: frozenset[Purpose]) -> str | None:
    """What makes a good answer to this message for this person, or `None` where the stance
    already says it."""
    if role is None:
        return None
    lines = [
        GUIDANCE[key]
        for purpose in Purpose
        if (key := (role, purpose)) in GUIDANCE and purpose in purposes
    ]
    return "\n".join((GUIDANCE_OPEN, *lines, GUIDANCE_CLOSE)) if lines else None


# --------------------------------------------------------------------- the person ---


_YEARS: Final = ("first", "second", "third", "fourth", "fifth", "sixth")


@dataclass(frozen=True, slots=True)
class Audience:
    """The person a piece of work is for, as far as the work is concerned: what they do, and
    where. Never their name, where they live or what Eulen remembers of them."""

    role: Role | None = None
    university: str | None = None
    major: str | None = None
    academic_year: int | None = None
    country: str | None = None
    """The country's name, in English."""

    def studies(self) -> str | None:
        """Where they study, teach or research, in one sentence, or `None` where unknown.

        A student or lecturer with no university named (one the catalogue does not hold) is still
        at a university: the country they gave, and a student's year, are what is said of it.
        """
        at = self.university
        if at is not None and self.country is not None:
            at = f"{at}, {self.country}"
        somewhere = f" in {self.country}" if self.country is not None else ""
        if self.role is Role.LECTURER:
            if at:
                return f"They teach at {at}."
            return f"They teach at a university{somewhere}." if somewhere else None
        if self.role is Role.RESEARCHER:
            stated = [f"Their field is {self.major}."] if self.major else []
            if at:
                stated.append(f"They work at {at}.")
            return " ".join(stated) or None
        subject = self.major
        if self.academic_year is not None and subject:
            subject = f"the {_YEARS[self.academic_year - 1]} year of {subject}"
        if subject:
            return f"They are in {subject} at {at}." if at else f"They study {subject}."
        if at:
            return f"They are at {at}."
        if self.role is Role.STUDENT and self.academic_year is not None:
            year = _YEARS[self.academic_year - 1]
            return f"They are in the {year} year of a degree at a university{somewhere}."
        if self.role is Role.STUDENT and somewhere:
            return f"They study at a university{somewhere}."
        return None

    def lines(self) -> tuple[str, ...]:
        """The stance and the studies: what every surface may be told."""
        stance = STANCES[self.role] if self.role is not None else None
        return tuple(line for line in (stance, self.studies()) if line is not None)


def audience_from(user: User, university: str | None, major: str | None) -> Audience:
    """`user` as an audience, with the names of what they picked already read."""
    country = BY_CODE.get(user.country or "")
    return Audience(
        role=user.role if isinstance(user.role, Role) else None,
        university=university,
        major=major,
        academic_year=user.academic_year,
        country=country.name_en if country is not None else None,
    )


async def audience_of(session: AsyncSession, user: User) -> Audience:
    """`user` as an audience, reading the names of the university and major they picked."""
    university, major = await load_reference_names(
        session, user, arabic=user.preferred_language is Language.AR
    )
    return audience_from(
        user,
        university.name if university is not None else None,
        major.name if major is not None else None,
    )


BRIEF_OPEN: Final = "[who this is for]"
BRIEF_CLOSE: Final = "[end of who this is for]"


def brief(audience: Audience | None, course: Sequence[str] = ()) -> str | None:
    """Who a Council answer, a research report, a card set, a task or a draft is for, or `None`.

    `course` is `course_lines`, where the work is asked in a conversation about one: it follows
    who the work is for, inside the same block. `None` for `None`, which is what a caller
    passes for work a study group will read: a report everyone reads is not shaped to one of
    them, and must not disclose what they do (§16.5.1).
    """
    lines = (*audience.lines(), *course) if audience is not None else ()
    return "\n".join((BRIEF_OPEN, *lines, BRIEF_CLOSE)) if lines else None


def briefed(audience: Audience | None, instruction: str) -> str:
    """`instruction`, behind who it is for where that is known."""
    told = brief(audience)
    return f"{told}\n\n{instruction}" if told is not None else instruction


# --------------------------------------------------------------------- the course ---


COURSE_CHARACTERS: Final = 1_400
"""The most a course's published outline may take of a turn."""

_DESCRIPTION_CHARACTERS: Final = 420
_LIST_CHARACTERS: Final = 520


def course_lines(course: CourseContext, role: Role | None, *, arabic: bool) -> tuple[str, ...]:
    """The course this conversation is about, and what its university publishes of it.

    What is said follows the role. Both need what it covers, how it is assessed and what its
    students must be able to do by the end, which is what an exam tests and what an explanation is
    held to; a student also what it builds on, which is where a gap usually is. A student's
    objectives come last, so where the lines are cut short it is they that go. Its reading list
    stays out: it is on the course's page, and a title the model has not read invites claims about
    it.
    """
    lines = [f"This conversation is about the course {course.label}."]
    outline = course.outline or Outline()
    description = (
        (outline.description_ar, outline.description_en)
        if arabic
        else (outline.description_en, outline.description_ar)
    )
    about = next((text for text in description if text), None)
    if about is not None:
        lines.append(f"What its university says of it: {_cut(about, _DESCRIPTION_CHARACTERS)}")
    if outline.topics:
        lines.append(f"It covers: {_joined(outline.topics)}.")
    if role is Role.LECTURER and outline.outcomes:
        lines.append(f"By the end its students should: {_joined(outline.outcomes)}.")
    if role is Role.STUDENT and course.prerequisites:
        lines.append(f"It builds on: {_joined(course.prerequisites)}.")
    if outline.assessment:
        parts = _joined([f"{part.name} {_number(part.percent)}%" for part in outline.assessment])
        lines.append(f"One published syllabus assesses it by: {parts}. This term's may differ.")
    if role is Role.STUDENT and outline.outcomes:
        lines.append(f"By the end they should: {_joined(outline.outcomes)}.")
    kept: list[str] = []
    for line in lines:
        if kept and sum(map(len, kept)) + len(line) > COURSE_CHARACTERS:
            break
        kept.append(line)
    return tuple(kept)


MAX_EXAMS_TOLD: Final = 5
"""How many exams one turn is told of, the soonest."""

_COVERS_CHARACTERS: Final = 160
"""How much of what an exam covers one line carries: a chapter list, not a syllabus."""

_WEEKDAYS: Final = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)
_MONTHS: Final = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
"""Written out rather than read from the process's locale, for `context.clock_message`'s reason."""


def exam_line(
    entries: Sequence[exams.SavedExam], role: Role | None, *, now: datetime, arabic: bool
) -> str | None:
    """The exams the person saved, each with its day and how far off it is, or `None` for none.

    The days are counted here because a model counting them from two dates gets them wrong. What
    an exam covers is said to be unknown, because a date invites a guess at the rest.
    """
    if not entries:
        return None
    whose = "Exams they are giving" if role is Role.LECTURER else "Exams they have coming up"
    told = "; ".join(_exam(entry, now, arabic) for entry in entries[:MAX_EXAMS_TOLD])
    return (
        f"{whose}, on the dates they saved: {told}. What an exam covers is not known unless "
        "they said so."
    )


def _exam(entry: exams.SavedExam, now: datetime, arabic: bool) -> str:
    exam = entry.exam
    course = entry.course_label(arabic=arabic)
    day = exam.on_date
    left = exams.days_left(exam, now)
    when = {0: "today", 1: "tomorrow"}.get(left, f"in {left} days")
    at = f" at {exam.at_time:%H:%M}" if exam.at_time is not None else ""
    covers = f", covering {_cut(exam.covers, _COVERS_CHARACTERS)}" if exam.covers else ""
    return (
        f'"{exam.title}"{f" in {course}" if course else ""}, {_WEEKDAYS[day.weekday()]} '
        f"{day.day} {_MONTHS[day.month - 1]} {day.year}{at} ({when}){covers}"
    )


def grading_line(grading: Grading, university: str) -> str:
    """How the person's university marks, from its own regulations."""
    stated: list[str] = []
    if grading.points is not None:
        stated.append(f"grades carry points: {grading.points}")
    if grading.pass_mark is not None:
        stated.append(
            f"a course is passed at {_number(grading.pass_mark)} out of {_number(grading.out_of)}"
        )
    if grading.minimum_average is not None:
        stated.append(
            f"the cumulative average must stay at {_number(grading.minimum_average)} or above, "
            f"out of {_number(grading.out_of)}"
        )
    return f"At {university}, {'; '.join(stated)}."


def _joined(items: Sequence[str]) -> str:
    """As many of `items` as fit, in order."""
    kept: list[str] = []
    for item in items:
        if sum(map(len, kept)) + len(item) > _LIST_CHARACTERS:
            break
        kept.append(item.rstrip(". "))
    return "; ".join(kept or [_cut(items[0], _LIST_CHARACTERS)])


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = text[:limit]
    return f"{head[: head.rfind(' ')] if ' ' in head else head}…"


def _number(value: Decimal) -> str:
    return f"{value.normalize():f}"


__all__ = [
    "Audience",
    "Purpose",
    "audience_from",
    "audience_of",
    "brief",
    "briefed",
    "course_lines",
    "exam_line",
    "grading_line",
    "guidance",
    "plans_study",
    "purposes_of",
]
