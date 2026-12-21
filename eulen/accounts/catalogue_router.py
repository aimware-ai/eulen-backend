"""The academic catalogue, read: what onboarding and Settings let a student pick, and the courses
the Courses page shows and searches (`accounts.catalogue`).

Every name comes in both languages, so a picker searches what the student types in either and the
client shows the one its interface reads. Reads only: the catalogue is written by its importer,
never through the API.

**Courses answer only someone they are for** (`catalogue.open_to`, §5.5). A researcher is not
shown them, and asking for one is a `404`, as for any page Eulen does not have for them.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict

from eulen.accounts import catalogue, errors
from eulen.accounts.catalogue import Outline
from eulen.accounts.countries import COUNTRIES
from eulen.accounts.dependencies import PrincipalDep, runtime_of
from eulen.accounts.models import Course, University, User

router = APIRouter(prefix="/v1", tags=["catalogue"])


class CountryOption(BaseModel):
    """A country Eulen is offered in."""

    model_config = ConfigDict(frozen=True)

    code: str
    """ISO 3166-1 alpha-2, which is also the key of the flag the client ships."""

    name_en: str
    name_ar: str


class UniversityOption(BaseModel):
    """A university a person can pick."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    name_en: str
    name_ar: str
    logo: str | None
    """The key of the logo the client ships, or null where there is none to show."""

    aliases: tuple[str, ...]
    """What else it is known by, such as its abbreviation, for a picker to find it by."""


class MajorOption(BaseModel):
    """A major one university offers, with the faculty that teaches it where the catalogue names
    one."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    name_en: str
    name_ar: str
    faculty_en: str | None
    faculty_ar: str | None


class CourseResponse(BaseModel):
    """One course of the catalogue."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    code: str | None
    name_en: str
    name_ar: str
    credit_hours: float | None
    university: UniversityOption
    withdrawn: bool
    """Whether the catalogue no longer lists it. Only a course the student's own work names is
    ever read in this state; searches and study plans leave it out."""


class PlannedCourseResponse(BaseModel):
    """A course of the student's own programme, where its study plan puts it."""

    model_config = ConfigDict(frozen=True)

    course: CourseResponse
    year: int | None
    semester: int | None
    elective: bool | None
    """Whether the plan lets the student choose it, or null where the plan does not say."""


class RequiredCourse(BaseModel):
    """A course another one builds on. `id` and the names are null where the catalogue holds only
    its code."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID | None
    code: str | None
    name_en: str | None
    name_ar: str | None


class CourseDetail(CourseResponse):
    """One course with everything its university publishes about it."""

    prerequisites: tuple[RequiredCourse, ...]
    outline: Outline | None


def for_courses(principal: PrincipalDep) -> User:
    """The caller, where Courses are for them; a `404` where they are not (§5.5)."""
    if not catalogue.open_to(principal.user):
        raise errors.not_found()
    return principal.user


CourseUserDep = Annotated[User, Depends(for_courses)]


def _university(row: University) -> UniversityOption:
    # Every university a picker offers is curated, and the importer writes both names; a row the
    # catalogue never curated is shown as it was typed.
    return UniversityOption(
        id=row.id,
        name_en=row.canonical_name_en,
        name_ar=row.canonical_name_ar or row.canonical_name_en,
        logo=row.logo,
        aliases=tuple(row.aliases),
    )


def course_response(course: Course, university: University) -> CourseResponse:
    """One course as the API returns it. A course published in one language is named in it for
    both readers (`Course.name`), so a client never has a blank to handle."""
    return CourseResponse(
        id=course.id,
        code=course.code,
        name_en=course.name(arabic=False),
        name_ar=course.name(arabic=True),
        credit_hours=float(course.credit_hours) if course.credit_hours is not None else None,
        university=_university(university),
        withdrawn=course.withdrawn_at is not None,
    )


async def _universities_of(request: Request, courses: list[Course]) -> dict[uuid.UUID, University]:
    ids = {course.university_id for course in courses}
    async with runtime_of(request).database.session() as session:
        found = [await session.get(University, university_id) for university_id in ids]
    return {row.id: row for row in found if row is not None}


@router.get("/catalogue/countries", summary="The countries Eulen is offered in")
async def list_countries(principal: PrincipalDep) -> tuple[CountryOption, ...]:
    return tuple(
        CountryOption(code=each.code, name_en=each.name_en, name_ar=each.name_ar)
        for each in COUNTRIES
    )


@router.get("/catalogue/universities", summary="The universities a person can pick")
async def list_universities(
    request: Request,
    principal: PrincipalDep,
    country: Annotated[str | None, Query(pattern=r"^[A-Z]{2}$")] = None,
) -> tuple[UniversityOption, ...]:
    """Every university the catalogue holds, or one country's, by English name. A few dozen at
    most, so one list a picker filters as the person types."""
    async with runtime_of(request).database.session() as session:
        rows = await catalogue.universities(session, country)
    return tuple(_university(row) for row in rows)


@router.get(
    "/catalogue/universities/{university_id}/majors", summary="The majors one university offers"
)
async def list_majors(
    request: Request, principal: PrincipalDep, university_id: uuid.UUID
) -> tuple[MajorOption, ...]:
    async with runtime_of(request).database.session() as session:
        rows = await catalogue.programmes_of(session, university_id)
    return tuple(
        MajorOption(
            id=major.id,
            name_en=major.canonical_name_en,
            name_ar=major.canonical_name_ar or major.canonical_name_en,
            faculty_en=programme.faculty_en,
            faculty_ar=programme.faculty_ar,
        )
        for programme, major in rows
    )


@router.get("/courses", summary="Search the course catalogue")
async def search_courses(
    request: Request,
    user: CourseUserDep,
    q: Annotated[str, Query(min_length=1, max_length=200)],
    university_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=catalogue.MAX_SEARCH_RESULTS)] = (
        catalogue.MAX_SEARCH_RESULTS
    ),
) -> tuple[CourseResponse, ...]:
    """Courses whose names or code contain every word of `q`, in either language, from every
    university or from one. Any course can be found and opened, whatever the student studies."""
    async with runtime_of(request).database.session() as session:
        found = list(await catalogue.search(session, q, university_id=university_id, limit=limit))
    universities = await _universities_of(request, found)
    return tuple(course_response(course, universities[course.university_id]) for course in found)


@router.get("/courses/mine", summary="The courses of the student's own programme")
async def my_courses(request: Request, user: CourseUserDep) -> tuple[PlannedCourseResponse, ...]:
    """The study plan of the university and major on the student's profile, in plan order; empty
    until both are picked."""
    if user.university_id is None or user.major_id is None:
        return ()
    async with runtime_of(request).database.session() as session:
        planned = await catalogue.courses_of_programme(session, user.university_id, user.major_id)
        university = await session.get(University, user.university_id)
    if university is None:  # pragma: no cover — a held id is a real foreign key
        return ()
    return tuple(
        PlannedCourseResponse(
            course=course_response(entry.course, university),
            year=entry.year,
            semester=entry.semester,
            elective=entry.elective,
        )
        for entry in planned
    )


@router.get("/courses/{course_id}", summary="One course")
async def read_course(request: Request, user: CourseUserDep, course_id: uuid.UUID) -> CourseDetail:
    async with runtime_of(request).database.session() as session:
        course = await session.get(Course, course_id)
        university = (
            await session.get(University, course.university_id) if course is not None else None
        )
        if course is None or university is None:
            raise errors.not_found()
        required = await catalogue.prerequisites_of(session, course)
    return CourseDetail(
        **course_response(course, university).model_dump(),
        prerequisites=tuple(
            RequiredCourse(
                id=each.id,
                code=each.code,
                name_en=each.name(arabic=False),
                name_ar=each.name(arabic=True),
            )
            if isinstance(each, Course)
            else RequiredCourse(id=None, code=each, name_en=None, name_ar=None)
            for each in required
        ),
        outline=Outline.model_validate(course.outline) if course.outline else None,
    )


__all__ = ["course_response", "router"]
