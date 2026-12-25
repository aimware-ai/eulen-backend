"""The academic catalogue: universities, the majors each offers, and every programme's courses.

**Supplied, never typed.** The founders hand over the catalogue; this module validates it and
writes it, and a student only ever picks from what it holds — in onboarding, in Settings and on
the Courses page. Nothing here guesses: a file with one incomplete or contradictory row is refused
whole, with every problem listed, and nothing is written.

**A name is never translated.** A university, a major or a course may be named in one language
only, because that is how its university publishes it; the other name stays empty and a reader is
shown the one there is (`models.Course.name`, `reference.english_name`).

**One catalogue per import, and the universities it names are replaced by it.** A university in the
file ends with exactly the programmes and courses the file gives it: a programme it no longer
lists is removed, and a course it no longer lists is marked withdrawn rather than deleted, because
a student's files, card sets and conversations may name it (`models.Course`). A university the
file does not name is left as it is, so one university's corrections can be imported alone.

**Curating moves students onto the curated row** (`reference.fold`), in the same transaction:
someone who typed "JUST" before the catalogue existed is, once it is imported, on the curated
Jordan University of Science and Technology, with the facts their memory tied to it and the books
scanned for it.

**The catalogue ships with the backend** (`assets/catalogue/<country>/`, one file per university,
built by `tools/jordan_catalogue.py`). Each release runs `python -m eulen.accounts.catalogue sync`
after its migrations: it loads what the release carries, once, and does nothing when the database
already holds it (`sync`). `import <path>` loads a file or a folder by hand, and `--check`
validates it and reports what it would change while writing nothing (`OPERATIONS.md` §8a).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import re
import sys
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Final, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)
from sqlalchemy import delete, func, insert, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import get_settings
from eulen.accounts import errors
from eulen.accounts.handbook import Handbook
from eulen.accounts.models import (
    CatalogueImport,
    Course,
    Major,
    Programme,
    ProgrammeCourse,
    Role,
    University,
    User,
)
from eulen.accounts.reference import (
    MAX_NAME_LENGTH,
    Entity,
    display_name,
    fold,
    names_in,
    normalise,
)
from eulen.data.engine import Database
from eulen.observability import configure_observability

logger = logging.getLogger(__name__)

Name = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_NAME_LENGTH)
]
Code = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]

MAX_SEARCH_RESULTS: Final = 50
"""The most courses one search returns. A search narrows as the student types; past this many a
list is not something anyone reads to the end."""


Line = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]

BUNDLED: Final = Path(__file__).parent / "assets" / "catalogue"
"""The catalogue this release carries: one folder per country, one file per university."""


class Assessed(BaseModel):
    """One part of a course's mark, as its syllabus names it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: Name
    percent: Decimal = Field(gt=0, le=100)


class Outline(BaseModel):
    """What a university publishes about one course. Each part is present only where it does."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    description_en: Annotated[str, StringConstraints(max_length=2_000)] | None = None
    description_ar: Annotated[str, StringConstraints(max_length=2_000)] | None = None
    topics: tuple[Line, ...] = Field(default=(), max_length=30)
    outcomes: tuple[Line, ...] = Field(default=(), max_length=20)
    textbooks: tuple[Line, ...] = Field(default=(), max_length=6)
    assessment: tuple[Assessed, ...] = Field(default=(), max_length=12)
    source_url: str | None = Field(default=None, max_length=2_000)


class Grading(BaseModel):
    """How one university marks a course, from its own regulations."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scale: Literal["percentage", "points"]
    out_of: Decimal
    """What a mark, or a cumulative average, is out of: 100, 4 or 4.2."""

    pass_mark: Decimal | None = None
    """The lowest mark that passes a course, where the university states one."""

    minimum_average: Decimal | None = None
    """The cumulative average a student must hold."""

    points: Line | None = None
    """What each letter is worth, as published."""

    source_url: str | None = Field(default=None, max_length=2_000)


class CatalogueCourse(BaseModel):
    """One course a university teaches."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: Code | None = None
    name_en: Name | None = None
    name_ar: Name | None = None
    other_codes: tuple[Code, ...] = ()
    """Codes its university also lists the course under, which a search finds it by."""

    credit_hours: Decimal | None = Field(default=None, ge=0, le=99)
    prerequisites: tuple[Code, ...] = ()
    outline: Outline | None = None

    @model_validator(mode="after")
    def _named(self) -> CatalogueCourse:
        if self.name_en is None and self.name_ar is None:
            raise ValueError("a course needs a name in English or in Arabic")
        return self

    @property
    def key(self) -> str:
        """What a study plan names the course by: its code, or its name where it has none."""
        return course_code(self.code) or normalise(self.name_en or self.name_ar or "")


class PlanEntry(BaseModel):
    """One course of a programme's study plan, and where the plan puts it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    course: Name
    """A course of the same university: its code, or its name where it has no code."""

    year: int | None = Field(default=None, ge=1, le=7)
    semester: int | None = Field(default=None, ge=1, le=3)
    elective: bool | None = None


class CatalogueProgramme(BaseModel):
    """One major as one university offers it, with its study plan. A plan its university has not
    published is empty: the major can still be picked."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    major_en: Name | None = None
    major_ar: Name | None = None
    major_aliases: tuple[Name, ...] = ()
    faculty_en: Name | None = None
    faculty_ar: Name | None = None
    plan: tuple[PlanEntry, ...] = ()

    @model_validator(mode="after")
    def _named(self) -> CatalogueProgramme:
        if self.major_en is None and self.major_ar is None:
            raise ValueError("a major needs a name in English or in Arabic")
        return self

    @property
    def key(self) -> str:
        return normalise(self.major_en or self.major_ar or "")


class CatalogueUniversity(BaseModel):
    """One university: its names, how it marks, what it publishes about being there, its courses and
    its programmes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name_en: Name
    name_ar: Name
    aliases: tuple[Name, ...] = ()
    """Abbreviations and other names it is known by (`JUST`, `الجامعة الأردنية`)."""

    country: Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")] | None = None
    logo: Annotated[str, StringConstraints(pattern=r"^[a-z0-9-]{1,60}$")] | None = None
    grading: Grading | None = None
    handbook: Handbook | None = None
    courses: tuple[CatalogueCourse, ...] = ()
    programmes: tuple[CatalogueProgramme, ...] = Field(min_length=1)


class Catalogue(BaseModel):
    """A catalogue file: the universities it replaces."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    universities: tuple[CatalogueUniversity, ...] = Field(min_length=1)


class CatalogueError(ValueError):
    """The catalogue was refused; `problems` says every reason, one per line."""

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = tuple(problems)
        super().__init__("The catalogue was refused:\n" + "\n".join(self.problems))


@dataclass(slots=True)
class ImportReport:
    """What an import changed, or would change."""

    universities_created: int = 0
    universities_updated: int = 0
    majors_created: int = 0
    majors_updated: int = 0
    programmes_created: int = 0
    programmes_removed: int = 0
    courses_created: int = 0
    courses_updated: int = 0
    courses_withdrawn: int = 0
    references_moved: int = 0


def course_code(code: str | None) -> str | None:
    """A course code as it is stored and compared: upper case, single-spaced (`cs  101` is
    `CS 101`)."""
    return " ".join(code.split()).upper() if code is not None else None


_ARABIC_DIGITS: Final = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def _folded(text: str) -> str:
    """`reference.normalise`, with Arabic digits folded too: how what a person types is compared
    with a course's names and codes."""
    return normalise(text.translate(_ARABIC_DIGITS))


def search_key(name_en: str | None, name_ar: str | None, *codes: str | None) -> str:
    """What a course search matches (`models.Course.search_key`): both names and every code, once,
    and each code without its spaces too, because `CS 101` is as often typed `cs101`."""
    known_by = [_folded(part) for part in (name_en, name_ar, *codes) if part]
    joined = [_folded(code).replace(" ", "") for code in codes if code]
    return " ".join(dict.fromkeys([*known_by, *joined]))


def _keys(name_en: str | None, name_ar: str | None, aliases: Iterable[str]) -> set[str]:
    return {normalise(name) for name in (name_en, name_ar, *aliases) if name}


def validate(catalogue: Catalogue) -> list[str]:
    """Every contradiction inside the catalogue, one line each; empty when it is consistent.

    A name two universities (or two majors) answer to, a university, major or course listed
    twice, a major whose Arabic name differs between universities, and a study plan that names a
    course its university does not list, or names one twice.
    """
    problems: list[str] = []
    university_keys: dict[str, str] = {}
    listed: set[str] = set()
    majors: dict[str, CatalogueProgramme] = {}
    major_keys: dict[str, str] = {}
    for university in catalogue.universities:
        own = normalise(university.name_en)
        if own in listed:
            problems.append(f"University {university.name_en!r} is listed more than once.")
            continue
        listed.add(own)
        for key in _keys(university.name_en, university.name_ar, university.aliases):
            holder = university_keys.setdefault(key, own)
            if holder != own:
                problems.append(
                    f"University {university.name_en!r}: the name {key!r} also names {holder!r}."
                )
        courses: set[str] = set()
        for course in university.courses:
            if course.key in courses:
                problems.append(
                    f"{university.name_en!r}: the course {course.key!r} is listed twice."
                )
            courses.add(course.key)

        offered: set[str] = set()
        for programme in university.programmes:
            key = programme.key
            named = programme.major_en or programme.major_ar
            where = f"{university.name_en!r}, major {named!r}"
            if key in offered:
                problems.append(f"{where} is listed twice for the university.")
            offered.add(key)
            known = majors.setdefault(key, programme)
            if normalise(known.major_ar or "") != normalise(programme.major_ar or ""):
                problems.append(
                    f"{where}: its Arabic name {programme.major_ar!r} differs from "
                    f"{known.major_ar!r} at another university."
                )
            for alias in _keys(programme.major_en, programme.major_ar, programme.major_aliases):
                holder = major_keys.setdefault(alias, key)
                if holder != key:
                    problems.append(f"{where}: the name {alias!r} also names the major {holder!r}.")
            planned: set[str] = set()
            for entry in programme.plan:
                course_key = _plan_key(entry, courses)
                if course_key is None:
                    problems.append(
                        f"{where}: its plan names {entry.course!r}, which the university does "
                        "not list."
                    )
                elif course_key in planned:
                    problems.append(f"{where}: the course {entry.course!r} is listed twice.")
                else:
                    planned.add(course_key)
    return list(dict.fromkeys(problems))


def _plan_key(entry: PlanEntry, courses: Iterable[str]) -> str | None:
    """The key of the course a plan entry names, among a university's `courses`."""
    code, name = course_code(entry.course), normalise(entry.course)
    return next((key for key in (code, name) if key is not None and key in courses), None)


async def _curate(
    session: AsyncSession,
    entity: type[Entity],
    *,
    name_en: str | None,
    name_ar: str | None,
    aliases: Iterable[str],
) -> tuple[Entity, bool]:
    """The curated row for one university or major, created or brought up to date; and whether
    it was created.

    Found by any of its names. A curated row keeps its `match_key`; an uncurated one with the same
    key becomes the curated row, which keeps every student who typed that name where they are.
    """
    keys = _keys(name_en, name_ar, aliases)
    # A major its universities name in Arabic only keeps that name in both columns
    # (`reference.english_name`), rather than a translation nobody published.
    shown = name_en or name_ar or ""
    match_key = normalise(shown)
    found = (
        (
            await session.execute(
                select(entity).where(
                    or_(entity.match_key.in_(keys), entity.aliases.overlap(sorted(keys)))
                )
            )
        )
        .scalars()
        .all()
    )
    curated = [row for row in found if row.curated]
    if len({row.id for row in curated}) > 1:
        names = ", ".join(sorted(row.canonical_name_en for row in curated))
        raise CatalogueError([f"{shown!r} answers to more than one curated entry: {names}."])
    target = curated[0] if curated else next((r for r in found if r.match_key == match_key), None)
    created = target is None
    if target is None:
        target = entity(match_key=match_key, canonical_name_en=shown)
        session.add(target)
    target.canonical_name_en = shown
    target.canonical_name_ar = name_ar
    target.aliases = sorted(keys - {target.match_key})
    target.curated = True
    await session.flush()
    return target, created


async def _overlapping_names(
    session: AsyncSession, entity: type[University] | type[Major]
) -> list[str]:
    """Names two curated rows both answer to — a catalogue that contradicts an earlier one."""
    found = await session.execute(
        select(entity.canonical_name_en, entity.match_key, entity.aliases).where(entity.curated)
    )
    holders: dict[str, str] = {}
    problems: list[str] = []
    for name, match_key, aliases in found.tuples():
        for key in sorted({match_key, *aliases}):
            holder = holders.setdefault(key, name)
            if holder != name:
                problems.append(
                    f"{entity.__tablename__}: {key!r} names both {holder!r} and {name!r}."
                )
    return problems


async def apply(session: AsyncSession, catalogue: Catalogue, *, now: datetime) -> ImportReport:
    """Write `catalogue` in the caller's transaction, and say what changed.

    Raises `CatalogueError` — and the caller rolls back — when the file contradicts itself or
    what is already curated.
    """
    problems = validate(catalogue)
    if problems:
        raise CatalogueError(problems)
    report = ImportReport()
    majors: dict[str, Major] = {}
    for entry in catalogue.universities:
        university, created = await _curate(
            session,
            University,
            name_en=entry.name_en,
            name_ar=entry.name_ar,
            aliases=entry.aliases,
        )
        university.country = entry.country
        university.logo = entry.logo
        university.grading = _stored(entry.grading)
        university.handbook = _stored(entry.handbook)
        if created:
            report.universities_created += 1
        else:
            report.universities_updated += 1
        await _apply_university(session, university, entry, majors, now=now, report=report)

    problems = [
        *await _overlapping_names(session, University),
        *await _overlapping_names(session, Major),
    ]
    if problems:
        raise CatalogueError(problems)
    report.references_moved = await fold(session)
    return report


def _stored(part: BaseModel | None) -> dict[str, Any] | None:
    """A published part of the catalogue as its JSON column holds it: what it says, no blanks."""
    return part.model_dump(mode="json", exclude_defaults=True) if part is not None else None


async def _apply_university(
    session: AsyncSession,
    university: University,
    entry: CatalogueUniversity,
    majors: dict[str, Major],
    *,
    now: datetime,
    report: ImportReport,
) -> None:
    """Bring one university's courses and programmes to exactly what `entry` says.

    `majors` holds the majors this import has already curated: one is offered by a dozen
    universities, and is brought up to date once. The study plans are replaced whole and written
    in one statement, because a country's are about a hundred thousand rows.
    """
    existing = (
        (await session.execute(select(Course).where(Course.university_id == university.id)))
        .scalars()
        .all()
    )
    by_code = {course.code: course for course in existing if course.code is not None}
    by_name = {course.match_key: course for course in existing if course.code is None}
    courses = {
        course_entry.key: _course(course_entry, university, by_code, by_name, session, report)
        # Those with no code first: each keeps its own row, and one that has since been given a
        # code finds, by its name, only a row that none of them holds.
        for course_entry in sorted(entry.courses, key=lambda each: each.code is not None)
    }
    await session.flush()
    listed = {course.id for course in courses.values()}
    for course in existing:
        if course.id not in listed and course.withdrawn_at is None:
            course.withdrawn_at = now
            report.courses_withdrawn += 1

    held = {
        programme.major_id: programme
        for programme in (
            await session.execute(select(Programme).where(Programme.university_id == university.id))
        ).scalars()
    }
    if held:
        await session.execute(
            delete(ProgrammeCourse).where(
                ProgrammeCourse.programme_id.in_([programme.id for programme in held.values()])
            )
        )
    kept: set[uuid.UUID] = set()
    plans: list[dict[str, Any]] = []
    for programme_entry in entry.programmes:
        major = majors.get(programme_entry.key)
        if major is None:
            major, created = await _curate(
                session,
                Major,
                name_en=programme_entry.major_en,
                name_ar=programme_entry.major_ar,
                aliases=programme_entry.major_aliases,
            )
            majors[programme_entry.key] = major
            if created:
                report.majors_created += 1
            else:
                report.majors_updated += 1
        programme = held.get(major.id)
        if programme is None:
            programme = Programme(id=uuid.uuid4(), university_id=university.id, major_id=major.id)
            session.add(programme)
            report.programmes_created += 1
        programme.faculty_en = programme_entry.faculty_en
        programme.faculty_ar = programme_entry.faculty_ar
        kept.add(programme.id)
        for planned in programme_entry.plan:
            key = _plan_key(planned, courses)
            assert key is not None  # `validate` refused a plan naming an unlisted course
            plans.append(
                {
                    "programme_id": programme.id,
                    "course_id": courses[key].id,
                    "year": planned.year,
                    "semester": planned.semester,
                    "elective": planned.elective,
                }
            )
    for programme in held.values():
        if programme.id not in kept:
            await session.delete(programme)
            report.programmes_removed += 1
    await session.flush()
    if plans:
        await session.execute(insert(ProgrammeCourse), plans)


def _course(
    entry: CatalogueCourse,
    university: University,
    by_code: dict[str, Course],
    by_name: dict[str, Course],
    session: AsyncSession,
    report: ImportReport,
) -> Course:
    """The course row for one catalogue course, created or brought up to date.

    A course first imported without a code and later with one is the same row, found by its name.
    A row is found by name once: two courses of one name are two rows.
    """
    code = course_code(entry.code)
    match_key = normalise(entry.name_en or entry.name_ar or "")
    course = by_code.get(code) if code is not None else None
    if course is None:
        course = by_name.pop(match_key, None)
    values: dict[str, Any] = {
        "code": code,
        "match_key": match_key,
        "name_en": entry.name_en,
        "name_ar": entry.name_ar,
        "search_key": search_key(entry.name_en, entry.name_ar, code, *entry.other_codes),
        "credit_hours": entry.credit_hours,
        "prerequisites": [course_code(each) for each in entry.prerequisites],
        "outline": _stored(entry.outline),
        "withdrawn_at": None,
    }
    if course is None:
        course = Course(id=uuid.uuid4(), university_id=university.id, **values)
        session.add(course)
        report.courses_created += 1
    elif any(getattr(course, column) != value for column, value in values.items()):
        for column, value in values.items():
            setattr(course, column, value)
        report.courses_updated += 1
    return course


# ------------------------------------------------------------------------------ reads ---


class UnknownCourseError(LookupError):
    """A request named a course the catalogue does not hold."""


async def require_course(session: AsyncSession, course_id: uuid.UUID | None) -> Course | None:
    """The course `course_id` names, or `None` for none; raises `UnknownCourseError` when it names
    nothing. Any course the catalogue holds may be named — a student's work is not limited to
    their own programme's — and a withdrawn one too, which their earlier work may already name."""
    if course_id is None:
        return None
    course = await session.get(Course, course_id)
    if course is None:
        raise UnknownCourseError(course_id)
    return course


def open_to(user: User) -> bool:
    """Whether Courses are for this person (§5.5): the courses a student takes and a lecturer
    teaches. A researcher is offered none, and no work of theirs is filed under one."""
    return user.role is not Role.RESEARCHER


@dataclass(frozen=True, slots=True)
class CourseContext:
    """A catalogue course as a turn or a task knows it: what it searches for, and what the model
    may be told (`inference.audience` decides how much of it)."""

    id: uuid.UUID
    university_id: uuid.UUID
    label: str
    """Its name, its code where it has one, and its university, in the person's language."""

    terms: str
    """Both its names and its code, added to a retrieval's lexical hint."""

    credit_hours: Decimal | None = None
    prerequisites: tuple[str, ...] = ()
    """The courses it builds on, by name, or by code where the catalogue has no such course."""

    outline: Outline | None = None


async def context_of(
    session: AsyncSession, course_id: uuid.UUID, *, arabic: bool
) -> CourseContext | None:
    """One course as `CourseContext`, or `None` for an id the catalogue does not hold."""
    course = await session.get(Course, course_id)
    university = await session.get(University, course.university_id) if course else None
    if course is None or university is None:
        return None
    return CourseContext(
        id=course.id,
        university_id=course.university_id,
        label=f"{coded(course, arabic)}, {display_name(university, arabic)}",
        terms=" ".join(part for part in (course.name_en, course.name_ar, course.code) if part),
        credit_hours=course.credit_hours,
        prerequisites=tuple(
            required.name(arabic) if isinstance(required, Course) else required
            for required in await prerequisites_of(session, course)
        ),
        outline=Outline.model_validate(course.outline) if course.outline else None,
    )


def coded(course: Course, arabic: bool) -> str:
    """The course's name, with its code where it has one."""
    named = course.name(arabic)
    return f"{named} ({course.code})" if course.code else named


async def prerequisites_of(session: AsyncSession, course: Course) -> list[Course | str]:
    """What `course` builds on, in the order its plan names it: each course of its university the
    catalogue holds, and the bare code of any it does not."""
    if not course.prerequisites:
        return []
    rows = await session.execute(
        select(Course).where(
            Course.university_id == course.university_id, Course.code.in_(course.prerequisites)
        )
    )
    held = {row.code: row for row in rows.scalars()}
    return [held.get(code, code) for code in course.prerequisites]


async def grading_of(session: AsyncSession, university_id: uuid.UUID | None) -> Grading | None:
    """How one university marks its courses, or `None` where the catalogue does not say."""
    if university_id is None:
        return None
    university = await session.get(University, university_id)
    if university is None or not university.grading:
        return None
    return Grading.model_validate(university.grading)


async def handbook_of(session: AsyncSession, university_id: uuid.UUID | None) -> Handbook | None:
    """What one university publishes about being there, or `None` where the catalogue has none.

    Read as a column of its own: it is tens of kilobytes, and only a message about the university
    needs it (`models.University.handbook`)."""
    if university_id is None:
        return None
    held = await session.scalar(select(University.handbook).where(University.id == university_id))
    return Handbook.model_validate(held) if held else None


@dataclass(frozen=True, slots=True)
class KnownUniversity:
    """A catalogue university by everything it is called."""

    id: uuid.UUID
    label: str
    """Its name in the person's language."""

    known_by: tuple[str, ...]


async def universities_known(session: AsyncSession, *, arabic: bool) -> tuple[KnownUniversity, ...]:
    """Every university of the catalogue and the names it goes by, for reading a message."""
    rows = await session.execute(
        select(University).where(University.curated).order_by(University.canonical_name_en)
    )
    return tuple(
        KnownUniversity(
            id=row.id,
            label=display_name(row, arabic),
            known_by=tuple(
                name
                for name in (row.canonical_name_en, row.canonical_name_ar, *row.aliases)
                if name
            ),
        )
        for row in rows.scalars()
    )


MAX_MENTIONED: Final = 2
"""How many courses a message is taken to be about. One that names more is about none of them in
particular, and gets none."""

_CODE_LIKE: Final = re.compile(r"(?:([^\W\d_]{1,8})[ -]?)?(\d{3,12}[A-Z]?)")


def _codes_in(message: str) -> set[str]:
    """Everything in `message` that could be a course code: with the letters before it, however
    they are joined, and without, since "in 3400100" and "CS 101" look alike."""
    codes: set[str] = set()
    for match in _CODE_LIKE.finditer(message.translate(_ARABIC_DIGITS).upper()):
        letters, number = match.group(1) or "", match.group(2)
        codes |= {match.group(0), number, letters + number, f"{letters} {number}"}
    return codes


async def mentioned(
    session: AsyncSession, user: User, message: str, *, arabic: bool
) -> tuple[str, ...]:
    """The person's own courses `message` names, each with its code, or none.

    So "I'm behind in Data Structures" is read as the course they take and not as the topic. A
    student's are the courses of their study plan, found by code or by a name of at least two
    words; a lecturer's any course of their university, by code. Exact words only: a name that
    merely resembles one is not a mention.
    """
    if user.university_id is None or not open_to(user) or user.role is None:
        return ()
    codes = _codes_in(message)
    if user.role is Role.STUDENT and user.major_id is not None:
        planned = await courses_of_programme(session, user.university_id, user.major_id)
        said = names_in(
            _folded(message), [name for entry in planned for name in _spoken(entry.course)]
        )
        found = [
            entry.course
            for entry in planned
            if (entry.course.code is not None and entry.course.code in codes)
            or not said.isdisjoint(_spoken(entry.course))
        ]
    elif user.role is Role.LECTURER and codes:
        rows = await session.execute(
            select(Course).where(
                Course.university_id == user.university_id,
                Course.withdrawn_at.is_(None),
                Course.code.in_(codes),
            )
        )
        found = list(rows.scalars())
    else:
        return ()
    if len(found) > MAX_MENTIONED:
        return ()
    return tuple(coded(course, arabic) for course in found)


def _spoken(course: Course) -> list[str]:
    """The names of a course distinctive enough to be taken for it in a sentence."""
    names = (_folded(name) for name in (course.name_en, course.name_ar) if name)
    return [name for name in names if " " in name]


async def known_course(session: AsyncSession, course_id: uuid.UUID | None, user: User) -> None:
    """`require_course` at an API boundary: a `course_id` the catalogue does not hold is a `422`,
    and so is any course for someone Courses are not for (`open_to`). Only a client that did not
    take the id from the catalogue can send one."""
    if course_id is not None and not open_to(user):
        raise errors.invalid_scope("Courses are not part of this account's role.")
    try:
        await require_course(session, course_id)
    except UnknownCourseError as error:
        raise errors.invalid_scope("`course_id` names no course.") from error


async def universities(session: AsyncSession, country: str | None = None) -> Sequence[University]:
    """The universities a person can pick, in one country or in all: curated, offering at least
    one programme."""
    statement = select(University).where(
        University.curated, University.id.in_(select(Programme.university_id))
    )
    if country is not None:
        statement = statement.where(University.country == country)
    return (await session.execute(statement.order_by(University.canonical_name_en))).scalars().all()


async def programmes_of(
    session: AsyncSession, university_id: uuid.UUID
) -> Sequence[tuple[Programme, Major]]:
    """The majors one university offers, each with its programme."""
    rows = await session.execute(
        select(Programme, Major)
        .join(Major, Major.id == Programme.major_id)
        .where(Programme.university_id == university_id)
        .order_by(Major.canonical_name_en)
    )
    return [(programme, major) for programme, major in rows.tuples()]


async def offers(session: AsyncSession, university_id: uuid.UUID, major_id: uuid.UUID) -> bool:
    """Whether the university offers the major."""
    found = await session.scalar(
        select(Programme.id).where(
            Programme.university_id == university_id, Programme.major_id == major_id
        )
    )
    return found is not None


@dataclass(frozen=True, slots=True)
class PlannedCourse:
    """A course of a student's programme, with where its study plan puts it."""

    course: Course
    year: int | None
    semester: int | None
    elective: bool | None


async def courses_of_programme(
    session: AsyncSession, university_id: uuid.UUID, major_id: uuid.UUID
) -> list[PlannedCourse]:
    """Every listed course of one programme, in study-plan order: by year, then semester, then
    name; courses the plan places nowhere come last."""
    rows = await session.execute(
        select(Course, ProgrammeCourse.year, ProgrammeCourse.semester, ProgrammeCourse.elective)
        .join(ProgrammeCourse, ProgrammeCourse.course_id == Course.id)
        .join(Programme, Programme.id == ProgrammeCourse.programme_id)
        .where(
            Programme.university_id == university_id,
            Programme.major_id == major_id,
            Course.withdrawn_at.is_(None),
        )
        .order_by(
            ProgrammeCourse.year.asc().nulls_last(),
            ProgrammeCourse.semester.asc().nulls_last(),
            func.coalesce(Course.name_en, Course.name_ar),
        )
    )
    return [PlannedCourse(*row) for row in rows.tuples()]


async def search(
    session: AsyncSession,
    query: str,
    *,
    university_id: uuid.UUID | None,
    limit: int = MAX_SEARCH_RESULTS,
) -> Sequence[Course]:
    """Listed courses whose names or code contain every word of `query`, in either language and
    either keyboard's spelling; within one university when one is given.

    Codes first where the query is one exactly, then by English name. Not restricted to the
    student's own programme: any course of the catalogue can be opened. A query with no letter or
    digit in it names no course.
    """
    words = _folded(query).split()
    if not words:
        return ()
    statement = select(Course).where(Course.withdrawn_at.is_(None))
    for word in words:
        escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        statement = statement.where(Course.search_key.like(f"%{escaped}%", escape="\\"))
    if university_id is not None:
        statement = statement.where(Course.university_id == university_id)
    exact = "".join(query.translate(_ARABIC_DIGITS).split()).upper()
    statement = statement.order_by(
        (func.replace(func.coalesce(Course.code, ""), " ", "") != exact).asc(),
        func.coalesce(Course.name_en, Course.name_ar),
        Course.id,
    ).limit(limit)
    return (await session.execute(statement)).scalars().all()


# ------------------------------------------------------------------------------- CLI ---


def load(path: Path) -> Catalogue:
    """Parse and validate a catalogue file, or every one in a folder as one catalogue, or raise
    `CatalogueError` listing every problem."""
    if path.is_dir():
        files = sorted(path.rglob("*.json"))
        if not files:
            raise CatalogueError([f"{path}: holds no catalogue file."])
        return Catalogue(
            universities=tuple(
                university for file in files for university in _read(file).universities
            )
        )
    return _read(path)


def _read(path: Path) -> Catalogue:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise CatalogueError([f"{path}: {error}"]) from error
    try:
        return Catalogue.model_validate(document)
    except ValidationError as error:
        issues = error.errors()
        # A list whose every entry was refused is also reported as too short, which reads as if
        # the file had no entries there; the entries' own problems are the reason.
        explained = {issue["loc"][:-1] for issue in issues if len(issue["loc"]) > 1} | {
            issue["loc"][:-2] for issue in issues if len(issue["loc"]) > 2
        }
        raise CatalogueError(
            [
                f"{'.'.join(str(part) for part in issue['loc'])}: {issue['msg']}"
                for issue in issues
                if not (issue["type"] == "too_short" and issue["loc"] in explained)
            ]
        ) from error


LOADER_REVISION: Final = 2
"""Part of the bundled catalogue's digest. Raised when `apply` comes to store the same files
differently, so the next release loads them again."""


def digest_of(path: Path) -> str:
    """What the files of a catalogue folder hold, as one digest."""
    digest = hashlib.sha256(str(LOADER_REVISION).encode())
    for file in sorted(path.rglob("*.json")):
        # Line endings aside, so a checkout that rewrites them is the same catalogue.
        digest.update(file.relative_to(path).as_posix().encode())
        digest.update(file.read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()


async def sync(session: AsyncSession, path: Path, *, now: datetime) -> ImportReport | None:
    """Load the catalogue this release carries, or return `None` where it is already loaded.

    Every service of a release runs this as it deploys, so the lock makes the second one wait and
    then find the work done. The digest and the catalogue commit together.
    """
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtext("catalogue_imports"))))
    digest = digest_of(path)
    held = await session.get(CatalogueImport, BUNDLED.name, populate_existing=True)
    if held is not None and held.digest == digest:
        return None
    report = await apply(session, load(path), now=now)
    if held is None:
        session.add(CatalogueImport(source=BUNDLED.name, digest=digest))
    else:
        held.digest = digest
        held.created_at = now
    await session.flush()
    return report


async def run(path: Path, *, check: bool) -> ImportReport:
    """Import `path`, or with `check` report what importing it would change and write nothing."""
    catalogue = load(path)
    database = Database(get_settings())
    try:
        async with database.session() as session:
            report = await apply(session, catalogue, now=datetime.now(UTC))
            if check:
                await session.rollback()
        return report
    finally:
        await database.dispose()


async def run_sync() -> ImportReport | None:
    """`sync` with the catalogue this release carries, in a process of its own."""
    database = Database(get_settings())
    try:
        async with database.session() as session:
            return await sync(session, BUNDLED, now=datetime.now(UTC))
    finally:
        await database.dispose()


def main(argv: Sequence[str] | None = None) -> None:
    # The process's own JSON logging, so what the run reports — every field — is printed.
    configure_observability(get_settings())
    parser = argparse.ArgumentParser(
        prog="python -m eulen.accounts.catalogue", description=__doc__.splitlines()[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    importing = commands.add_parser("import", help="import a catalogue file or folder")
    importing.add_argument("path", type=Path, help="the catalogue, as JSON")
    importing.add_argument(
        "--check", action="store_true", help="validate and report the changes, writing nothing"
    )
    commands.add_parser("sync", help="load the catalogue this release carries, once")
    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "sync":
            loaded = asyncio.run(run_sync())
            if loaded is None:
                logger.info("Catalogue already loaded")
            else:
                logger.info("Catalogue loaded", extra=asdict(loaded))
            return
        report = asyncio.run(run(arguments.path, check=arguments.check))
    except CatalogueError as error:
        logger.error("Catalogue refused", extra={"problems": list(error.problems)})
        sys.exit(1)
    logger.info(
        "Catalogue checked" if arguments.check else "Catalogue imported",
        extra=asdict(report),
    )


if __name__ == "__main__":
    main()
