"""What the collected datasets are turned into (`tools/jordan_catalogue.py`).

The builder's promise is that it adds nothing: a name appears only in the language it was published
in, text the directory wrote itself never travels, and what the source garbled is left out rather
than guessed at. Held on a made-up university, in the datasets' own shape.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from eulen.accounts import catalogue
from tests.eulen.accounts.test_handbook import _book
from tools import jordan_catalogue

UNIVERSITY = "u-1"


def _listing(code: str | None, name_en: str | None, name_ar: str | None, **plan: Any) -> Any:
    return {
        "code": code,
        "name_en": name_en,
        "name_ar": name_ar,
        "credit_hours": 3,
        "prerequisites": [],
        "academic_year": None,
        "semester": None,
        "category": None,
        **plan,
    }


def _major(name_en: str | None, name_ar: str | None, *courses: Any) -> dict[str, Any]:
    return {
        "name_en": name_en,
        "name_ar": name_ar,
        "faculty_en": "Faculty of Science",
        "faculty_ar": "كلية العلوم",
        "courses": list(courses),
    }


@pytest.fixture
def datasets(tmp_path: Path) -> Path:
    """One university that lists Physics twice, once a campus, and one course every way the
    source spells one."""
    physics = _listing(
        "phy 101", "Physics I", "فيزياء 1", academic_year=1, category="major_compulsory"
    )
    university = {
        "id": UNIVERSITY,
        "name_en": "Northfield University",
        "name_ar": "جامعة نورثفيلد",
        "official_site": "https://www.northfield.example",
        "majors": [
            _major(
                "Physics",
                "الفيزياء",
                physics,
                _listing("PHY 201", "فيزياء 2", "فيزياء 2", prerequisites=["PHY 101", "phy 201"]),
                _listing("PHY 900", "Thesis", None, credit_hours=300),
            ),
            _major(
                "Physics (Campus B)",
                "الفيزياء",
                _listing("PHY 101", "Physics I", None, category="major_elective"),
                _listing("Field Training", "Field Training", None),
            ),
        ],
    }
    outline = {
        "university_id": UNIVERSITY,
        "course_code": "PHY 101",
        "sources": [{"url": "https://northfield.example/phy101"}],
        "materials": {
            "description": {
                "en_official": "How things move. Fubini?s theorem.",
                "ar": "ملخص كتبه الموقع",
                "ar_is_site_summary": True,
            },
            "official_syllabus": None,
            "learning_outcomes": None,
            "faculty_guide": None,
            "grading": {"components": [{"component_ar": "الامتحان النهائي", "percent": 50}]},
            "outline_topics_ar": None,
            "weekly_topics": [
                {"topic": "Motion, Ch. 2"},
                {"topic": "Midterm exam"},
                {"topic": "Energy"},
            ],
            "textbooks": [],
        },
    }
    extras = {
        "alternative_course_codes": [
            {"university_id": UNIVERSITY, "course_code": "PHY 101", "alternative_code": "PH1"}
        ],
        "passing_marks": [
            {
                "university_id": UNIVERSITY,
                "grading_system": "percentage",
                "cumulative_average_threshold": [{"value": 60, "out_of": 100}],
                "course_passing_mark_percent": 50,
                "points_scale_as_published_ar": None,
                "source_url": "http://plain.example",
            }
        ],
    }
    for name, document in (
        ("jordan_universities_dataset", {"universities": [university]}),
        ("jordan_logos_course_materials_schools", {"courses": [outline]}),
        ("jordan_university_majors_extras", extras),
    ):
        (tmp_path / f"{name}.json").write_text(
            json.dumps(document, ensure_ascii=False), encoding="utf-8"
        )
    return tmp_path


def test_a_universitys_listings_become_one_consistent_file(datasets: Path, tmp_path: Path) -> None:
    (tmp_path / "northfield.webp").write_bytes(b"logo")

    built = jordan_catalogue.build(datasets, tmp_path)

    assert list(built) == ["northfield"]
    entry = built["northfield"]
    assert (entry["logo"], entry["aliases"], entry["country"]) == (
        "northfield",
        ["NORTHFIELD"],
        "JO",
    )
    assert catalogue.validate(catalogue.Catalogue.model_validate({"universities": [entry]})) == []


def test_a_name_is_kept_only_in_the_language_it_was_published_in(datasets: Path) -> None:
    """The source repeats one language's name in the other's field; the copy is not a
    translation, so the course has one name."""
    courses = {
        course.get("code"): course
        for course in jordan_catalogue.build(datasets)["northfield"]["courses"]
    }

    assert courses["PHY 201"]["name_ar"] == "فيزياء 2"
    assert "name_en" not in courses["PHY 201"]
    assert courses["PHY 201"]["prerequisites"] == ["PHY 101"]
    assert courses[None]["name_en"] == "Field Training"
    assert "credit_hours" not in courses["PHY 900"]
    assert courses["PHY 101"]["other_codes"] == ["PH1"]


def test_a_major_listed_once_a_campus_is_one_with_both_plans(datasets: Path) -> None:
    [physics] = jordan_catalogue.build(datasets)["northfield"]["programmes"]

    assert physics["major_ar"] == "الفيزياء"
    assert physics["major_en"] in {"Physics", "Physics (Campus B)"}
    assert len(physics["major_aliases"]) == 1
    # What the first campus's plan says of a course stands.
    assert physics["plan"][0] == {"course": "PHY 101", "year": 1, "elective": False}
    assert {entry["course"] for entry in physics["plan"]} >= {"PHY 101", "Field Training"}


def test_an_outline_keeps_what_was_published_and_not_what_the_directory_wrote(
    datasets: Path,
) -> None:
    [course] = [
        course
        for course in jordan_catalogue.build(datasets)["northfield"]["courses"]
        if course.get("code") == "PHY 101"
    ]

    assert course["outline"] == {
        "description_en": "How things move. Fubini's theorem.",
        "topics": ["Motion", "Energy"],
        "assessment": [{"name": "الامتحان النهائي", "percent": 50}],
        "source_url": "https://northfield.example/phy101",
    }


def test_a_file_is_written_a_course_to_a_line_and_reads_back(datasets: Path) -> None:
    entry = jordan_catalogue.build(datasets)["northfield"]

    written = jordan_catalogue._written(entry)

    assert json.loads(written) == {"universities": [entry]}
    assert sum(line.startswith("  {") for line in written.splitlines()) == len(
        entry["courses"]
    ) + len(entry["programmes"])


def test_a_rebuild_keeps_what_was_read_by_hand(datasets: Path, tmp_path: Path) -> None:
    """No dataset holds a handbook, nor the marking rules checked against the regulations with it,
    so writing the files again must not lose either."""
    entry = jordan_catalogue.build(datasets)["northfield"]
    written = tmp_path / "written"
    written.mkdir()
    path = written / "northfield.json"
    assert jordan_catalogue._read_by_hand(path) == {}

    path.write_text(jordan_catalogue._written(entry), encoding="utf-8")
    assert jordan_catalogue._read_by_hand(path) == {}

    read = {"grading": {"scale": "points", "out_of": 4}, "handbook": _book()}
    path.write_text(jordan_catalogue._written({**entry, **read}), encoding="utf-8")
    assert jordan_catalogue._read_by_hand(path) == read
    assert catalogue.validate(catalogue.load(written)) == []
