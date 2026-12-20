"""The academic catalogue: universities, the majors each offers, and every programme's courses.

**Supplied, never typed.** The founders hand over the catalogue; this module validates it and
writes it, and a student only ever picks from what it holds — in onboarding, in Settings and on
the Courses page. Nothing here guesses: a file with one incomplete or contradictory row is refused
whole, with every problem listed, and nothing is written.

**One file per import, and the universities it names are replaced by it.** A university in the
file ends with exactly the programmes and courses the file gives it: a programme it no longer
lists is removed, and a course it no longer lists is marked withdrawn rather than deleted, because
a student's files, card sets and conversations may name it (`models.Course`). A university the
file does not name is left as it is, so one university's corrections can be imported alone.

**Curating moves students onto the curated row** (`reference.fold`), in the same transaction:
someone who typed "JUST" before the catalogue existed is, once it is imported, on the curated
Jordan University of Science and Technology, with the facts their memory tied to it and the books
scanned for it.

Run as `python -m eulen.accounts.catalogue import <file.json>`, or with `--check` to validate it
and report what an import would change while writing nothing (`OPERATIONS.md` §12).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Final

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import get_settings
from eulen.accounts import errors
from eulen.accounts.models import Course, Major, Programme, ProgrammeCourse, University
from eulen.accounts.reference import MAX_NAME_LENGTH, Entity, fold, normalise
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


class CatalogueCourse(BaseModel):
    """One course of a programme's study plan."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: Code | None = None
    name_en: Name
    name_ar: Name
    year: int | None = Field(default=None, ge=1, le=7)
    semester: int | None = Field(default=None, ge=1, le=3)


class CatalogueProgramme(BaseModel):
    """One major as one university offers it, with its courses."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    major_en: Name
    major_ar: Name
    major_aliases: tuple[Name, ...] = ()
    faculty_en: Name | None = None
    faculty_ar: Name | None = None
    courses: tuple[CatalogueCourse, ...] = Field(min_length=1)


class CatalogueUniversity(BaseModel):
    """One university, its other names, and its programmes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name_en: Name
    name_ar: Name
    aliases: tuple[Name, ...] = ()
    """Abbreviations and other names it is known by (`JUST`, `الجامعة الأردنية`)."""

    country: Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")] | None = None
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


def search_key(name_en: str, name_ar: str, code: str | None) -> str:
    """What a course search matches (`models.Course.search_key`)."""
    return " ".join(normalise(part) for part in (name_en, name_ar, code or "") if part)


def _keys(name_en: str, name_ar: str, aliases: Iterable[str]) -> set[str]:
    return {normalise(name_en), normalise(name_ar), *(normalise(alias) for alias in aliases)}


def _course_key(course: CatalogueCourse) -> tuple[str, str]:
    code = course_code(course.code)
    return ("code", code) if code is not None else ("name", normalise(course.name_en))


def validate(catalogue: Catalogue) -> list[str]:
    """Every contradiction inside the file, one line each; empty when it is consistent.

    A name two universities (or two majors) answer to, a university or major listed twice, a
    major whose Arabic name differs between universities, a course code or a code-less course
    name given twice with different names, and a course listed twice in one programme.
    """
    problems: list[str] = []
    university_keys: dict[str, str] = {}
    listed: set[str] = set()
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

    majors: dict[str, CatalogueProgramme] = {}
    major_keys: dict[str, str] = {}
    for university in catalogue.universities:
        offered: set[str] = set()
        courses: dict[tuple[str, str], CatalogueCourse] = {}
        for programme in university.programmes:
            key = normalise(programme.major_en)
            where = f"{university.name_en!r}, major {programme.major_en!r}"
            if key in offered:
                problems.append(f"{where} is listed twice for the university.")
            offered.add(key)
            known = majors.setdefault(key, programme)
            if normalise(known.major_ar) != normalise(programme.major_ar):
                problems.append(
                    f"{where}: its Arabic name {programme.major_ar!r} differs from "
                    f"{known.major_ar!r} at another university."
                )
            for alias in _keys(programme.major_en, programme.major_ar, programme.major_aliases):
                holder = major_keys.setdefault(alias, key)
                if holder != key:
                    problems.append(f"{where}: the name {alias!r} also names the major {holder!r}.")
            seen: set[tuple[str, str]] = set()
            for course in programme.courses:
                course_key = _course_key(course)
                label = course.code or course.name_en
                if course_key in seen:
                    problems.append(f"{where}: the course {label!r} is listed twice.")
                seen.add(course_key)
                earlier = courses.setdefault(course_key, course)
                if (normalise(earlier.name_en), normalise(earlier.name_ar)) != (
                    normalise(course.name_en),
                    normalise(course.name_ar),
                ):
                    problems.append(
                        f"{university.name_en!r}: the course {label!r} has two different names "
                        f"({earlier.name_en!r}, {course.name_en!r})."
                    )
    return list(dict.fromkeys(problems))


async def _curate(
    session: AsyncSession,
    entity: type[Entity],
    *,
    name_en: str,
    name_ar: str,
    aliases: Iterable[str],
) -> tuple[Entity, bool]:
    """The curated row for one university or major, created or brought up to date; and whether
    it was created.

    Found by any of its names. A curated row keeps its `match_key`; an uncurated one with the same
    key becomes the curated row, which keeps every student who typed that name where they are.
    """
    keys = _keys(name_en, name_ar, aliases)
    match_key = normalise(name_en)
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
        raise CatalogueError([f"{name_en!r} answers to more than one curated entry: {names}."])
    target = curated[0] if curated else next((r for r in found if r.match_key == match_key), None)
    created = target is None
    if target is None:
        target = entity(match_key=match_key, canonical_name_en=name_en)
        session.add(target)
    target.canonical_name_en = name_en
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
    for entry in catalogue.universities:
        university, created = await _curate(
            session,
            University,
            name_en=entry.name_en,
            name_ar=entry.name_ar,
            aliases=entry.aliases,
        )
        university.country = entry.country
        if created:
            report.universities_created += 1
        else:
            report.universities_updated += 1
        await _apply_university(session, university, entry, now=now, report=report)

    problems = [
        *await _overlapping_names(session, University),
        *await _overlapping_names(session, Major),
    ]
    if problems:
        raise CatalogueError(problems)
    report.references_moved = await fold(session)
    return report


async def _apply_university(
    session: AsyncSession,
    university: University,
    entry: CatalogueUniversity,
    *,
    now: datetime,
    report: ImportReport,
) -> None:
    held = {
        programme.major_id: programme
        for programme in (
            await session.execute(select(Programme).where(Programme.university_id == university.id))
        ).scalars()
    }
    existing = (
        (await session.execute(select(Course).where(Course.university_id == university.id)))
        .scalars()
        .all()
    )
    by_code = {course.code: course for course in existing if course.code is not None}
    by_name = {course.match_key: course for course in existing if course.code is None}
    listed: set[uuid.UUID] = set()
    kept: set[uuid.UUID] = set()

    for programme_entry in entry.programmes:
        major, major_created = await _curate(
            session,
            Major,
            name_en=programme_entry.major_en,
            name_ar=programme_entry.major_ar,
            aliases=programme_entry.major_aliases,
        )
        if major_created:
            report.majors_created += 1
        else:
            report.majors_updated += 1
        programme = held.get(major.id)
        if programme is None:
            programme = Programme(university_id=university.id, major_id=major.id)
            session.add(programme)
            report.programmes_created += 1
        programme.faculty_en = programme_entry.faculty_en
        programme.faculty_ar = programme_entry.faculty_ar
        await session.flush()
        kept.add(programme.id)

        await session.execute(
            delete(ProgrammeCourse).where(ProgrammeCourse.programme_id == programme.id)
        )
        for course_entry in programme_entry.courses:
            course = _course(course_entry, university, by_code, by_name, session, report)
            await session.flush()
            listed.add(course.id)
            session.add(
                ProgrammeCourse(
                    programme_id=programme.id,
                    course_id=course.id,
                    year=course_entry.year,
                    semester=course_entry.semester,
                )
            )
        await session.flush()

    for programme in held.values():
        if programme.id not in kept:
            await session.delete(programme)
            report.programmes_removed += 1
    for course in existing:
        if course.id not in listed and course.withdrawn_at is None:
            course.withdrawn_at = now
            report.courses_withdrawn += 1
    await session.flush()


def _course(
    entry: CatalogueCourse,
    university: University,
    by_code: dict[str, Course],
    by_name: dict[str, Course],
    session: AsyncSession,
    report: ImportReport,
) -> Course:
    """The course row for one catalogue course, created or brought up to date.

    A course listed under several programmes of one university is one row. A course first
    imported without a code and later with one is the same row, found by its name.
    """
    code = course_code(entry.code)
    match_key = normalise(entry.name_en)
    course = (by_code.get(code) if code is not None else None) or by_name.get(match_key)
    if course is None:
        course = Course(university_id=university.id, code=code, match_key=match_key)
        session.add(course)
        report.courses_created += 1
    elif course.withdrawn_at is not None or (
        course.name_en,
        course.name_ar,
        course.code,
    ) != (entry.name_en, entry.name_ar, code):
        report.courses_updated += 1
    if course.code is None and code is not None:
        by_name.pop(course.match_key, None)
    course.code = code
    course.match_key = match_key
    course.name_en = entry.name_en
    course.name_ar = entry.name_ar
    course.search_key = search_key(entry.name_en, entry.name_ar, code)
    course.withdrawn_at = None
    if code is not None:
        by_code[code] = course
    else:
        by_name[match_key] = course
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


@dataclass(frozen=True, slots=True)
class CourseContext:
    """A catalogue course as a turn or a task is told about it and searches for it."""

    id: uuid.UUID
    university_id: uuid.UUID
    label: str
    """Its name, its code where it has one, and its university, in the student's language —
    the model-visible sentence `inference.context.Profile.course` carries."""

    terms: str
    """Both its names and its code, added to a retrieval's lexical hint."""


async def context_of(
    session: AsyncSession, course_id: uuid.UUID, *, arabic: bool
) -> CourseContext | None:
    """One course as `CourseContext`, or `None` for an id the catalogue does not hold."""
    course = await session.get(Course, course_id)
    university = await session.get(University, course.university_id) if course else None
    if course is None or university is None:
        return None
    named = course.name(arabic)
    coded = f"{named} ({course.code})" if course.code else named
    # A university the catalogue lists courses for is curated, so it has both names.
    at = (university.canonical_name_ar if arabic else None) or university.canonical_name_en
    return CourseContext(
        id=course.id,
        university_id=course.university_id,
        label=f"{coded}, {at}",
        terms=" ".join(part for part in (course.name_en, course.name_ar, course.code) if part),
    )


async def known_course(session: AsyncSession, course_id: uuid.UUID | None) -> None:
    """`require_course` at an API boundary: a `course_id` the catalogue does not hold is a `422`.
    Only a client that did not take the id from the catalogue can send one."""
    try:
        await require_course(session, course_id)
    except UnknownCourseError as error:
        raise errors.invalid_scope("`course_id` names no course.") from error


async def universities(session: AsyncSession) -> Sequence[University]:
    """The universities a student can pick: curated, offering at least one programme."""
    offering = select(Programme.university_id)
    rows = await session.execute(
        select(University)
        .where(University.curated, University.id.in_(offering))
        .order_by(University.canonical_name_en)
    )
    return rows.scalars().all()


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


async def courses_of_programme(
    session: AsyncSession, university_id: uuid.UUID, major_id: uuid.UUID
) -> list[PlannedCourse]:
    """Every listed course of one programme, in study-plan order: by year, then semester, then
    name; courses the plan places nowhere come last."""
    rows = await session.execute(
        select(Course, ProgrammeCourse.year, ProgrammeCourse.semester)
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
            Course.name_en,
        )
    )
    return [PlannedCourse(course, year, semester) for course, year, semester in rows.tuples()]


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
    student's own programme: any course of the catalogue can be opened.
    """
    words = normalise(query).split()
    statement = select(Course).where(Course.withdrawn_at.is_(None))
    for word in words:
        escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        statement = statement.where(Course.search_key.like(f"%{escaped}%", escape="\\"))
    if university_id is not None:
        statement = statement.where(Course.university_id == university_id)
    exact = course_code(query.strip()) if query.strip() else None
    statement = statement.order_by(
        (func.coalesce(Course.code, "") != (exact or "")).asc(), Course.name_en, Course.id
    ).limit(limit)
    return (await session.execute(statement)).scalars().all()


# ------------------------------------------------------------------------------- CLI ---


def load(path: Path) -> Catalogue:
    """Parse and validate a catalogue file, or raise `CatalogueError` listing every problem."""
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


def main(argv: Sequence[str] | None = None) -> None:
    # The process's own JSON logging, so what the run reports — every field — is printed.
    configure_observability(get_settings())
    parser = argparse.ArgumentParser(
        prog="python -m eulen.accounts.catalogue", description=__doc__.splitlines()[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    importing = commands.add_parser("import", help="import a catalogue file")
    importing.add_argument("path", type=Path, help="the catalogue, as JSON")
    importing.add_argument(
        "--check", action="store_true", help="validate and report the changes, writing nothing"
    )
    arguments = parser.parse_args(argv)
    try:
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
