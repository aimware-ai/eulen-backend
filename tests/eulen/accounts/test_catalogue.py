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
from eulen.accounts.models import Course, Major, Programme, ProgrammeCourse, University, User
from eulen.accounts.reference import normalise

NOW = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)


def _course(code: str | None, name_en: str, name_ar: str, **plan: int) -> dict[str, Any]:
    return {"code": code, "name_en": name_en, "name_ar": name_ar, **plan}


def _file(**overrides: Any) -> dict[str, Any]:
    """A two-university catalogue: Northfield teaches Physics and Law, Southvale Physics."""
    physics = {
        "major_en": "Physics",
        "major_ar": "الفيزياء",
        "faculty_en": "Faculty of Science",
        "faculty_ar": "كلية العلوم",
        "courses": [
            _course("PHY 101", "General Physics I", "فيزياء عامة 1", year=1, semester=1),
            _course("MTH 101", "Calculus I", "تفاضل وتكامل 1", year=1, semester=1),
            _course(None, "Field Training", "تدريب ميداني", year=4),
        ],
    }
    law = {
        "major_en": "Law",
        "major_ar": "القانون",
        "courses": [
            _course("LAW 101", "Introduction to Law", "المدخل إلى القانون", year=1, semester=1),
            _course("MTH 101", "Calculus I", "تفاضل وتكامل 1"),
        ],
    }
    document: dict[str, Any] = {
        "universities": [
            {
                "name_en": "Northfield University",
                "name_ar": "جامعة نورثفيلد",
                "aliases": ["NFU"],
                "country": "JO",
                "programmes": [physics, law],
            },
            {
                "name_en": "Southvale University",
                "name_ar": "جامعة ساوثفيل",
                "programmes": [
                    {
                        "major_en": "Physics",
                        "major_ar": "الفيزياء",
                        "courses": [_course("P101", "Physics One", "فيزياء 1")],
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
            lambda d: d["universities"][0]["programmes"][1]["courses"][1].update(
                name_en="Calculus One"
            ),
            "has two different names",
        ),
        (
            lambda d: d["universities"][0]["programmes"][0]["courses"].append(
                _course("phy  101", "General Physics I", "فيزياء عامة 1")
            ),
            "is listed twice",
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
                    "programmes": [{"major_en": "M", "major_ar": "م", "courses": []}],
                }
            ]
        ),
        _file(
            universities=[
                {
                    "name_en": "A",
                    "name_ar": "ا",
                    "programmes": [
                        {
                            "major_en": "M",
                            "major_ar": "م",
                            "courses": [_course("C1", "Course", "مساق", year=9)],
                        }
                    ],
                }
            ]
        ),
        _file(extra="field"),
    ],
)
def test_an_incomplete_file_is_refused_with_every_reason(
    tmp_path: Path, document: dict[str, Any]
) -> None:
    """A missing Arabic name, a programme or university with nothing in it, a year outside any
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
    assert catalogue.course_code("  cs   101 ") == "CS 101"
    assert catalogue.search_key("General Physics", "فيزياء عامّة", "PHY 101") == " ".join(
        [normalise("General Physics"), normalise("فيزياء عامّة"), normalise("PHY 101")]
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
    northfield["programmes"][0]["courses"] = northfield["programmes"][0]["courses"][:1]

    report = await catalogue.apply(session, _parsed(document), now=NOW)

    assert report.programmes_removed == 1
    # Calculus I, Field Training and Introduction to Law.
    assert report.courses_withdrawn == 3
    withdrawn = await session.scalar(select(Course).where(Course.code == "LAW 101"))
    assert withdrawn is not None and withdrawn.withdrawn_at == NOW
    found = await catalogue.search(session, "law", university_id=None)
    assert withdrawn.id not in {course.id for course in found}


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
        ("physics", ["General Physics I", "Physics One"]),
    ],
)
async def test_a_search_matches_either_name_in_either_spelling_or_the_code(
    session: AsyncSession, query: str, expected: list[str]
) -> None:
    await catalogue.apply(session, _parsed(_file()), now=NOW)

    found = await catalogue.search(session, query, university_id=None)

    assert [course.name_en for course in found] == expected
