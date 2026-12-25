"""The academic catalogue's importer and reads (`eulen/accounts/catalogue.py`).

The importer's promise is that it never guesses: a file that contradicts itself or what is
already curated is refused whole, with every reason, and a file it accepts leaves each university
it names with exactly what the file says — nothing removed that a student's work names, and the
students who typed a name before the catalogue existed moved onto the curated row.

The fixtures are made-up institutions, never the real catalogue: the founders supply that, and a
test is no place to restate it.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import catalogue
from eulen.accounts.catalogue import Catalogue, CatalogueError
from eulen.accounts.countries import BY_CODE
from eulen.accounts.errors import ApiError
from eulen.accounts.models import (
    Course,
    Major,
    Programme,
    ProgrammeCourse,
    Role,
    University,
    User,
)
from eulen.accounts.reference import normalise

NOW = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)


def _course(
    code: str | None, name_en: str | None, name_ar: str | None, **published: Any
) -> dict[str, Any]:
    return {"code": code, "name_en": name_en, "name_ar": name_ar, **published}


def _file(**overrides: Any) -> dict[str, Any]:
    """A two-university catalogue: Northfield teaches Physics and Law, Southvale Physics."""
    document: dict[str, Any] = {
        "universities": [
            {
                "name_en": "Northfield University",
                "name_ar": "جامعة نورثفيلد",
                "aliases": ["NFU"],
                "country": "JO",
                "logo": "northfield",
                "grading": {"scale": "percentage", "out_of": 100, "pass_mark": 50},
                "courses": [
                    _course(
                        "PHY 101",
                        "General Physics I",
                        "فيزياء عامة 1",
                        other_codes=["PH1"],
                        credit_hours=3,
                        prerequisites=["MTH 101", "SCI 099"],
                        outline={
                            "topics": ["Motion", "Energy"],
                            "assessment": [{"name": "Final exam", "percent": 50}],
                        },
                    ),
                    _course("MTH 101", "Calculus I", "تفاضل وتكامل 1"),
                    _course(None, "Field Training", "تدريب ميداني"),
                    _course("LAW 101", "Introduction to Law", "المدخل إلى القانون"),
                ],
                "programmes": [
                    {
                        "major_en": "Physics",
                        "major_ar": "الفيزياء",
                        "faculty_en": "Faculty of Science",
                        "faculty_ar": "كلية العلوم",
                        "plan": [
                            {"course": "PHY 101", "year": 1, "semester": 1},
                            {"course": "MTH 101", "year": 1, "semester": 1},
                            {"course": "Field Training", "year": 4, "elective": True},
                        ],
                    },
                    {
                        "major_en": "Law",
                        "major_ar": "القانون",
                        "plan": [
                            {"course": "LAW 101", "year": 1, "semester": 1},
                            {"course": "MTH 101"},
                        ],
                    },
                ],
            },
            {
                "name_en": "Southvale University",
                "name_ar": "جامعة ساوثفيل",
                "courses": [_course("P101", "Physics One", "فيزياء 1")],
                "programmes": [
                    {
                        "major_en": "Physics",
                        "major_ar": "الفيزياء",
                        "plan": [{"course": "P101"}],
                    }
                ],
            },
        ]
    }
    document.update(overrides)
    return document


def _parsed(document: dict[str, Any]) -> Catalogue:
    return Catalogue.model_validate(document)


# ------------------------------------------------------------- validation, no database ---


def test_a_consistent_catalogue_has_no_problems() -> None:
    assert catalogue.validate(_parsed(_file())) == []


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (
            lambda d: d["universities"][1].update(aliases=["NFU"]),
            "the name 'nfu' also names 'northfield university'",
        ),
        (
            lambda d: d["universities"].append(dict(d["universities"][0])),
            "listed more than once",
        ),
        (
            lambda d: d["universities"][1]["programmes"][0].update(major_ar="علم الفيزياء"),
            "differs from",
        ),
        (
            lambda d: d["universities"][0]["programmes"][1]["plan"].append({"course": "LAW 999"}),
            "which the university does not list",
        ),
        (
            lambda d: d["universities"][0]["courses"].append(
                _course("phy  101", "General Physics I", "فيزياء عامة 1")
            ),
            "is listed twice",
        ),
        (
            lambda d: d["universities"][0]["programmes"][0]["plan"].append({"course": "phy 101"}),
            "the course 'phy 101' is listed twice",
        ),
        (
            lambda d: d["universities"][0]["programmes"].append(
                dict(d["universities"][0]["programmes"][0])
            ),
            "listed twice for the university",
        ),
    ],
)
def test_a_contradiction_inside_the_file_is_named(change: Any, expected: str) -> None:
    document = _file()
    change(document)

    problems = catalogue.validate(_parsed(document))

    assert any(expected in problem for problem in problems), problems


@pytest.mark.parametrize(
    "document",
    [
        {"universities": []},
        _file(universities=[{"name_en": "Only English", "programmes": []}]),
        _file(
            universities=[
                {
                    "name_en": "A",
                    "name_ar": "ا",
                    "programmes": [{"faculty_en": "Nothing else"}],
                }
            ]
        ),
        _file(
            universities=[
                {
                    "name_en": "A",
                    "name_ar": "ا",
                    "courses": [_course("C1", "Course", "مساق")],
                    "programmes": [{"major_en": "M", "plan": [{"course": "C1", "year": 9}]}],
                }
            ]
        ),
        _file(extra="field"),
    ],
)
def test_an_incomplete_file_is_refused_with_every_reason(
    tmp_path: Path, document: dict[str, Any]
) -> None:
    """A university with no Arabic name or no programme, a major with no name, a year outside any
    plan and an unknown field: nothing is filled in or ignored."""
    path = tmp_path / "catalogue.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(CatalogueError) as refused:
        catalogue.load(path)

    assert refused.value.problems


def test_a_refusal_names_what_is_wrong_not_an_empty_list_that_is_not_empty(
    tmp_path: Path,
) -> None:
    """Every entry refused is the reason; the file's list is not also called empty. A list that
    really is empty is still named."""
    path = tmp_path / "catalogue.json"
    path.write_text(
        json.dumps({"universities": [{"name_en": "Northfield University", "programmes": []}]}),
        encoding="utf-8",
    )

    with pytest.raises(CatalogueError) as refused:
        catalogue.load(path)

    assert [problem.split(":")[0] for problem in refused.value.problems] == [
        "universities.0.name_ar",
        "universities.0.programmes",
    ]
    path.write_text(json.dumps({"universities": []}), encoding="utf-8")
    with pytest.raises(CatalogueError) as empty:
        catalogue.load(path)
    assert [problem.split(":")[0] for problem in empty.value.problems] == ["universities"]


def test_course_codes_and_search_keys_are_normalised() -> None:
    """A code is also found without its space, and a number typed on either keyboard."""
    assert catalogue.course_code("  cs   101 ") == "CS 101"
    assert catalogue.search_key("General Physics", "فيزياء عامّة ١", "PHY 101", "0301") == " ".join(
        ["general physics", normalise("فيزياء عامة 1"), "phy 101", "0301", "phy101"]
    )


# ------------------------------------------------------------------ import, database ---


async def _count(session: AsyncSession, entity: Any) -> int:
    return int(await session.scalar(select(func.count()).select_from(entity)) or 0)


async def test_an_import_writes_the_catalogue_and_a_second_changes_nothing(
    session: AsyncSession,
) -> None:
    first = await catalogue.apply(session, _parsed(_file()), now=NOW)

    # Physics is one major, offered by both universities: two majors, three programmes.
    assert (first.universities_created, first.majors_created) == (2, 2)
    assert first.programmes_created == 3
    # Calculus I is one course of Northfield's, though two of its programmes list it.
    assert first.courses_created == 5
    assert await _count(session, ProgrammeCourse) == 6

    second = await catalogue.apply(session, _parsed(_file()), now=NOW)

    assert (second.universities_created, second.courses_created, second.courses_updated) == (
        0,
        0,
        0,
    )
    assert (second.programmes_created, second.programmes_removed, second.courses_withdrawn) == (
        0,
        0,
        0,
    )
    assert await _count(session, Course) == 5


async def test_what_a_later_import_drops_is_withdrawn_or_removed_never_deleted(
    session: AsyncSession,
) -> None:
    await catalogue.apply(session, _parsed(_file()), now=NOW)
    document = _file()
    northfield = document["universities"][0]
    northfield["programmes"] = northfield["programmes"][:1]
    northfield["courses"] = northfield["courses"][:1]
    northfield["programmes"][0]["plan"] = northfield["programmes"][0]["plan"][:1]

    report = await catalogue.apply(session, _parsed(document), now=NOW)

    assert report.programmes_removed == 1
    # Calculus I, Field Training and Introduction to Law.
    assert report.courses_withdrawn == 3
    withdrawn = await session.scalar(select(Course).where(Course.code == "LAW 101"))
    assert withdrawn is not None and withdrawn.withdrawn_at == NOW
    found = await catalogue.search(session, "law", university_id=None)
    assert withdrawn.id not in {course.id for course in found}


async def test_a_course_given_a_code_later_is_the_same_course(session: AsyncSession) -> None:
    """What a student filed under it before its university published the code stays there."""
    await catalogue.apply(session, _parsed(_file()), now=NOW)
    training = await session.scalar(select(Course).where(Course.name_en == "Field Training"))
    assert training is not None
    document = _file()
    document["universities"][0]["courses"][2]["code"] = "FT 400"
    document["universities"][0]["programmes"][0]["plan"][2]["course"] = "FT 400"

    report = await catalogue.apply(session, _parsed(document), now=NOW)

    assert (report.courses_created, report.courses_withdrawn) == (0, 0)
    assert training.code == "FT 400"


@pytest.mark.parametrize("position", [0, 4])
async def test_two_courses_of_one_name_are_two_however_the_file_orders_them(
    session: AsyncSession, position: int
) -> None:
    """One has a code and the other does not: the one without keeps its row, and what is filed
    under it."""
    await catalogue.apply(session, _parsed(_file()), now=NOW)
    training = await session.scalar(select(Course).where(Course.name_en == "Field Training"))
    assert training is not None
    document = _file()
    document["universities"][0]["courses"].insert(
        position, _course("FT 400", "Field Training", "تدريب ميداني")
    )

    report = await catalogue.apply(session, _parsed(document), now=NOW)

    assert (report.courses_created, report.courses_withdrawn) == (1, 0)
    assert training.code is None
    assert await session.scalar(select(func.count()).where(Course.code == "FT 400")) == 1


async def test_students_who_typed_a_name_are_moved_onto_the_curated_row(
    session: AsyncSession,
) -> None:
    typed = University(match_key=normalise("nfu"), canonical_name_en="NFU")
    session.add(typed)
    await session.flush()
    student = User(email="student@example.edu", university_id=typed.id)
    session.add(student)
    await session.flush()

    report = await catalogue.apply(session, _parsed(_file()), now=NOW)

    await session.refresh(student)
    curated = await session.scalar(
        select(University).where(University.match_key == normalise("Northfield University"))
    )
    assert curated is not None and student.university_id == curated.id
    assert report.references_moved == 1


async def test_a_typed_name_that_is_the_catalogues_own_becomes_the_curated_row(
    session: AsyncSession,
) -> None:
    """The row a student typed "Physics" into is the one the catalogue curates: same id, so no
    reference has to move."""
    typed = Major(match_key=normalise("Physics"), canonical_name_en="physics")
    session.add(typed)
    await session.flush()

    await catalogue.apply(session, _parsed(_file()), now=NOW)

    await session.refresh(typed)
    assert typed.curated and typed.canonical_name_ar == "الفيزياء"


async def test_a_file_that_contradicts_what_is_curated_is_refused(session: AsyncSession) -> None:
    await catalogue.apply(session, _parsed(_file()), now=NOW)
    document = _file()
    document["universities"][1]["aliases"] = ["جامعة نورثفيلد"]

    with pytest.raises(CatalogueError):
        await catalogue.apply(session, _parsed(document), now=NOW)


async def test_the_reads_offer_only_the_catalogue(session: AsyncSession) -> None:
    session.add(University(match_key="typed college", canonical_name_en="Typed College"))
    await catalogue.apply(session, _parsed(_file()), now=NOW)

    universities = await catalogue.universities(session)
    assert [u.canonical_name_en for u in universities] == [
        "Northfield University",
        "Southvale University",
    ]
    northfield = universities[0]
    majors = [
        major.canonical_name_en
        for _, major in await catalogue.programmes_of(session, northfield.id)
    ]
    assert majors == ["Law", "Physics"]
    physics = (await catalogue.programmes_of(session, northfield.id))[1][1]
    planned = await catalogue.courses_of_programme(session, northfield.id, physics.id)
    assert [(entry.course.name_en, entry.year, entry.semester) for entry in planned] == [
        ("Calculus I", 1, 1),
        ("General Physics I", 1, 1),
        ("Field Training", 4, None),
    ]
    assert await catalogue.offers(session, northfield.id, physics.id)
    programme = await session.scalar(select(Programme).where(Programme.major_id == physics.id))
    assert programme is not None


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("calculus", ["Calculus I"]),
        ("تفاضل", ["Calculus I"]),
        ("فيزياء عامه", ["General Physics I"]),
        # The exact code first, then what holds both words: Southvale's P101 Physics One.
        ("PHY 101", ["General Physics I", "Physics One"]),
        ("PHY ١٠١", ["General Physics I", "Physics One"]),
        ("phy101", ["General Physics I"]),
        ("فيزياء عامة ١", ["General Physics I"]),
        ("physics", ["General Physics I", "Physics One"]),
        # Neither a letter nor a digit: no course is named, rather than every course.
        ("؟", []),
    ],
)
async def test_a_search_matches_either_name_in_either_spelling_or_the_code(
    session: AsyncSession, query: str, expected: list[str]
) -> None:
    await catalogue.apply(session, _parsed(_file()), now=NOW)

    found = await catalogue.search(session, query, university_id=None)

    assert [course.name_en for course in found] == expected


async def test_a_course_keeps_what_its_university_publishes(session: AsyncSession) -> None:
    """Its credit hours, its outline and what it builds on, in the plan's order: the course the
    catalogue holds, and the bare code of one it does not."""
    await catalogue.apply(session, _parsed(_file()), now=NOW)
    course = await session.scalar(select(Course).where(Course.code == "PHY 101"))
    assert course is not None

    assert course.credit_hours == 3
    needed = await catalogue.prerequisites_of(session, course)
    assert [each.code if isinstance(each, Course) else each for each in needed] == [
        "MTH 101",
        "SCI 099",
    ]
    context = await catalogue.context_of(session, course.id, arabic=False)
    assert context is not None and context.outline is not None
    assert context.label == "General Physics I (PHY 101), Northfield University"
    assert context.outline.topics == ("Motion", "Energy")
    assert context.prerequisites == ("Calculus I", "SCI 099")
    grading = await catalogue.grading_of(session, course.university_id)
    assert grading is not None and grading.pass_mark == 50


async def test_a_course_named_in_one_language_is_kept_and_found(session: AsyncSession) -> None:
    """A plan its university published only in Arabic is still that university's plan."""
    document = _file()
    document["universities"][1]["courses"].append(_course("P102", None, "فيزياء حديثة"))

    await catalogue.apply(session, _parsed(document), now=NOW)

    found = await catalogue.search(session, "حديثة", university_id=None)
    assert [(course.name(arabic=False), course.name(arabic=True)) for course in found] == [
        ("فيزياء حديثة", "فيزياء حديثة")
    ]


async def test_a_course_is_found_by_another_code_its_university_uses(session: AsyncSession) -> None:
    await catalogue.apply(session, _parsed(_file()), now=NOW)

    found = await catalogue.search(session, "PH1", university_id=None)

    assert [course.code for course in found] == ["PHY 101"]


async def _member(session: AsyncSession, role: Role | None, *, major: str | None = None) -> User:
    """Someone at Northfield, on the imported catalogue."""
    northfield = await session.scalar(
        select(University).where(University.match_key == normalise("Northfield University"))
    )
    picked = await session.scalar(select(Major).where(Major.canonical_name_en == major))
    assert northfield is not None
    user = User(
        email=f"{role}-{major}@example.edu",
        role=role,
        university_id=northfield.id,
        major_id=picked.id if picked is not None else None,
    )
    session.add(user)
    await session.flush()
    return user


@pytest.mark.parametrize(
    ("role", "major", "message", "expected"),
    [
        (Role.STUDENT, "Physics", "I am behind in general physics i", ("General Physics I",)),
        (Role.STUDENT, "Physics", "what do I need for PHY 101?", ("General Physics I",)),
        (Role.STUDENT, "Physics", "what do I need for phy101?", ("General Physics I",)),
        (Role.STUDENT, "Physics", "وين وصلنا في فيزياء عامة ١", ("General Physics I",)),
        (Role.STUDENT, "Physics", "عندي امتحان بفيزياء عامة ١ بكرا", ("General Physics I",)),
        # A course of another programme of the same university is not one of theirs.
        (Role.STUDENT, "Physics", "tell me about LAW 101", ()),
        (Role.STUDENT, "Physics", "what is energy?", ()),
        (Role.LECTURER, None, "write a quiz for law 101", ("Introduction to Law",)),
        (Role.LECTURER, None, "write a quiz for LAW-101", ("Introduction to Law",)),
        (Role.LECTURER, None, "introduction to law", ()),
        (Role.RESEARCHER, "Physics", "PHY 101", ()),
        (None, None, "PHY 101", ()),
    ],
)
async def test_a_message_is_read_for_the_persons_own_courses(
    session: AsyncSession,
    role: Role | None,
    major: str | None,
    message: str,
    expected: tuple[str, ...],
) -> None:
    await catalogue.apply(session, _parsed(_file()), now=NOW)
    user = await _member(session, role, major=major)

    named = await catalogue.mentioned(session, user, message, arabic=False)

    assert tuple(label.rsplit(" (", 1)[0] for label in named) == expected


async def test_a_researcher_files_nothing_under_a_course(session: AsyncSession) -> None:
    """§5.5: Courses are for the people who take and teach them. The refusal is a `422`, as an id
    the catalogue does not hold is."""
    await catalogue.apply(session, _parsed(_file()), now=NOW)
    course = await session.scalar(select(Course.id))

    with pytest.raises(ApiError):
        await catalogue.known_course(session, course, await _member(session, Role.RESEARCHER))
    await catalogue.known_course(session, course, await _member(session, Role.LECTURER))


async def test_a_release_loads_its_catalogue_once(session: AsyncSession, tmp_path: Path) -> None:
    """A second service of the same release finds the work done, and a changed file is loaded."""
    file = tmp_path / "northfield.json"
    file.write_text(json.dumps(_file()), encoding="utf-8")

    first = await catalogue.sync(session, tmp_path, now=NOW)
    second = await catalogue.sync(session, tmp_path, now=NOW)
    document = _file()
    document["universities"][0]["courses"][0]["name_en"] = "Physics for Engineers"
    file.write_text(json.dumps(document), encoding="utf-8")
    third = await catalogue.sync(session, tmp_path, now=NOW)

    assert first is not None and first.universities_created == 2
    assert second is None
    assert third is not None and third.courses_updated == 1


# ---------------------------------------------------------- the catalogue Eulen carries ---


def test_the_catalogue_eulen_carries_is_consistent() -> None:
    """The files a release loads: none contradicts itself or another, every university is in a
    country Eulen is offered in and has a logo."""
    carried = catalogue.load(catalogue.BUNDLED)

    assert catalogue.validate(carried) == []
    assert {each.country for each in carried.universities} <= set(BY_CODE)
    assert all(each.logo for each in carried.universities)
    assert all(each.programmes for each in carried.universities)
