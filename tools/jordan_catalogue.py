"""Build Jordan's bundled academic catalogue from the collected datasets (§32.127).

Reads the JSON files in `datasets/` (collected 2026-12-21 from public university pages, through a
directory of them) and writes `eulen/accounts/assets/catalogue/jo/<slug>.json`, one file per
university, in the format `eulen.accounts.catalogue` loads. The datasets are 49 MB of everything a
directory holds and stay out of the repository; what they are turned into is committed, reviewed
and shipped.

    uv run --frozen python -m tools.jordan_catalogue datasets [--logos <folder of logos>]

**Nothing is translated or invented.** Where a university names a course or major in one language
only, the other name is taken from another entry that is demonstrably the same thing — the same
course code at the same university, or a major of the same name elsewhere — and is otherwise left
empty. Text the directory wrote itself is left out: its summaries, its career advice, its question
sets. So is everything Eulen has no use for: admissions, fees, housing, secondary schools.

**What is reconciled, and how.**

- *Majors.* One major is spelled a dozen ways across universities. Two entries are the same major
  when they share an English or an Arabic name (`reference.normalise`), directly or through a
  third. Each keeps its most used spelling, and the others become names it also answers to.
- *Campuses.* A university that lists a major once per campus offers it once, with the courses of
  every campus's plan.
- *Courses.* A course is its code at its university. Its most used spelling is its name.
- *Text.* What reading a PDF or listing a name did to it is undone: a page's foot in the middle of
  a sentence, the next column in a name, a zero for a full stop, `Ii` for `II`.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

from eulen.accounts import catalogue
from eulen.accounts.reference import normalise

logger = logging.getLogger(__name__)

COUNTRY: Final = "JO"
OUTPUT: Final = catalogue.BUNDLED / COUNTRY.lower()

MAX_PLAUSIBLE_CREDITS: Final = 30
"""A course worth more is a misread cell of its plan, and its hours are left out."""

_ARABIC: Final = re.compile(r"[\u0621-\u064a]")
_GARBLED: Final = re.compile(r"[\ufb50-\ufdff\ufe70-\ufeff\ufffd]")
"""Presentation forms: what a PDF's Arabic becomes when its text layer is read in glyph order."""

_LOST_APOSTROPHE: Final = re.compile(r"(?<=[a-z])\?(?=(?:s|t|re|ve|ll)\b)")
"""A typographic apostrophe its page's encoding turned into a question mark (`Fubini?s`)."""

_LOST_CAPITALS: Final = re.compile(
    r"\b(?:Ii|Iii|Iv|Vi|Ac|Ai|Bms|Cad|Dc|Dvm|Eda|Ee|Ems|Ev|Gis|Ic|Iot|Md|Mems|Plc|Rf|Tefl|Tv|Uav"
    r"|Vlsi)(?=s?\b)|\AIt\b"
)
"""A numeral or an abbreviation its listing wrote as a word (`Graduation Project Ii`)."""

_NEXT_COLUMN: Final = re.compile(
    r"\A(?:وجاهي|مدمج|عن بعد|المعتمدة|السابق الساعات|اسم المادة الساعات) "
    r"| (?:وجاهي(?: .*)?|مدمج|---|أن يتقدم في بداية الفصل.*)\Z"
)
"""What stands beside a name in its study plan, read into it: how the course is taught, the heading
of its hours, a note."""

_ZERO_FOR_A_STOP: Final = re.compile(
    r"(?<=[\u0621-\u064a)])(?<!\bمن)(?<!\bبين) ?[0\u0660](?=\s|\Z|[\u0621-\u064a])"
)
"""A full stop typed as a zero, which Arabic writes as a dot. After `from` and `between` it is a
number."""

_FOOT_OF_PAGE: Final = re.compile(
    r"(?:\b\d{1,3} )?(?:QF-AQAC-[\d.]+ Study Plan-? ?[Bb]achelor\S*"
    r"|The University of Jordan \u202b[^\u202c]*\u202c)(?: Type of learning .*)?"
    r"|\b(?:Relationship to Program Student Outcomes|Date Printed:).*"
)
"""What a page prints under its text, read into a text that reaches or crosses it."""

_NEXT_ENTRY: Final = re.compile(r" (?:Credit|Course|(?<=\. )\d{1,2})\Z")
"""What follows a description in its study plan, read as its last word: the next one's heading, or
the page's number."""

_READING: Final = re.compile(
    r"\s*(?:\b[Ff]rom\s+(?:[A-Z\d]|ref|text|lab|manual|handout)"
    r"|\b[Ww]eeks?\s+\d"
    r"|\b(?i:chapters?|ch|sections?|sec|pages?|pp|exp|ref(?:erence)?)\.?\s*[:#]?\s*\d).*$"
)
"""Where a week's topic turns into what to read for it."""

_NOT_A_TOPIC: Final = re.compile(
    r"exam|quiz|holiday|revision|review week|presentation|submission|syllabus|orientation"
    r"|امتحان|اختبار|عطلة|مراجعة",
    re.IGNORECASE,
)

_SEMESTERS: Final[Mapping[object, int]] = {1: 1, 2: 2, "summer": 3}


def _text(value: object) -> str | None:
    """One published string, single-spaced, or `None` for a blank or a garbled one."""
    if not isinstance(value, str) or _GARBLED.search(value):
        return None
    # The stroke that stretches an Arabic word, and what one font's becomes when it is read.
    text = re.sub("[\u0640\u0467]", "", unicodedata.normalize("NFC", value))
    text = _LOST_APOSTROPHE.sub("'", text)
    cleaned = " ".join(text.replace("[[Active learning]]", "").split())
    return " ".join(_FOOT_OF_PAGE.sub("", cleaned).split()) or None


def _names(entry: Mapping[str, Any], suffix: str = "name") -> tuple[str | None, str | None]:
    """An entry's English and Arabic names, each only where it is in that language: the source
    sometimes repeats one language's name in the other's field."""
    english, arabic = _text(entry.get(f"{suffix}_en")), _text(entry.get(f"{suffix}_ar"))
    if english is not None:
        english = re.sub(r"\s*\(draft\)$", "", english.lstrip(": "), flags=re.IGNORECASE)
        english = _LOST_CAPITALS.sub(lambda word: word.group().upper(), english)
        english = re.sub(r"\bIOT(?=s?\b)", "IoT", english)
        if _ARABIC.search(english):
            english = None
    if arabic is not None:
        arabic = _ZERO_FOR_A_STOP.sub(". ", _NEXT_COLUMN.sub("", arabic)).rstrip(" .")
        if not _ARABIC.search(arabic):
            arabic = None
    return english, arabic


def _commonest(values: Iterable[str | None]) -> str | None:
    """The most used value; between equals, the one that sorts first, so a rebuild is stable."""
    counted = Counter(value for value in values if value)
    return min(counted, key=lambda value: (-counted[value], value)) if counted else None


# ----------------------------------------------------------------------------- majors ---


class _Majors:
    """Which entries are one major (union–find over their normalised names)."""

    def __init__(self, entries: Iterable[Mapping[str, Any]]) -> None:
        self._parent: dict[str, str] = {}
        spellings: list[tuple[str, str | None, str | None]] = []
        for entry in entries:
            english, arabic = _names(entry)
            keys = [f"{normalise(name)}" for name in (english, arabic) if name]
            for key in keys:
                self._parent[self._root(key)] = self._root(keys[0])
            if keys:
                spellings.append((keys[0], english, arabic))
        grouped: dict[str, list[tuple[str | None, str | None]]] = defaultdict(list)
        for key, english, arabic in spellings:
            grouped[self._root(key)].append((english, arabic))
        self._named = {
            root: (
                _commonest(english for english, _ in names),
                _commonest(arabic for _, arabic in names),
                {name for pair in names for name in pair if name},
            )
            for root, names in grouped.items()
        }

    def _root(self, key: str) -> str:
        self._parent.setdefault(key, key)
        while self._parent[key] != key:
            self._parent[key] = self._parent[self._parent[key]]
            key = self._parent[key]
        return key

    def of(self, entry: Mapping[str, Any]) -> str | None:
        name = next((each for each in _names(entry) if each), None)
        return self._root(normalise(name)) if name is not None else None

    def fields(self, root: str) -> dict[str, Any]:
        """The major's names, and every other spelling it answers to."""
        english, arabic, spellings = self._named[root]
        shown = {normalise(name) for name in (english, arabic) if name}
        aliases: dict[str, str] = {}
        for name in sorted(spellings):
            if normalise(name) not in shown:
                aliases.setdefault(normalise(name), name)
        return {"major_en": english, "major_ar": arabic, "major_aliases": list(aliases.values())}


# ---------------------------------------------------------------------------- courses ---


def _identity(listing: Mapping[str, Any]) -> tuple[str, str | None] | None:
    """What a listing's course is known by, and its code, or `None` for a listing that names
    nothing. A plan that gives no code has the course's name in its place in the source, so a
    "code" that is the name is none."""
    code = catalogue.course_code(_text(listing["code"]))
    names = {normalise(name) for name in _names(listing) if name}
    if code is not None and normalise(code) not in names:
        return code, code
    name = next((each for each in _names(listing) if each), None)
    return (name, None) if name is not None else None


def _lines(values: Iterable[object], *, limit: int) -> list[str]:
    """Published lines, cleaned, in order and each once."""
    kept: dict[str, str] = {}
    for value in values:
        line = _text(value)
        if line is not None and 2 < len(line) <= 400:
            kept.setdefault(normalise(line), line)
    return list(kept.values())[:limit]


def _weekly(entries: Sequence[Mapping[str, Any]]) -> list[str]:
    """What a course covers week by week, without what to read and without the exams."""
    topics = [_READING.sub("", str(entry.get("topic") or "")).strip(" .,-–:") for entry in entries]
    return [topic for topic in topics if not _NOT_A_TOPIC.search(topic)]


def _outline(course: Mapping[str, Any]) -> dict[str, Any] | None:
    """What a course's university publishes about it, or `None` where it publishes nothing."""
    materials = course["materials"]
    description = materials["description"] or {}
    syllabus = materials["official_syllabus"] or {}
    outcomes = materials["learning_outcomes"] or materials["faculty_guide"] or {}
    arabic = None if description.get("ar_is_site_summary") else _text(description.get("ar"))
    grading = materials["grading"] or {}
    outline: dict[str, Any] = {
        "description_en": _description(_text(description.get("en_official"))),
        "description_ar": _description(arabic),
        "topics": _lines(
            syllabus.get("topics")
            or materials["outline_topics_ar"]
            or _weekly(materials["weekly_topics"] or []),
            limit=30,
        ),
        "outcomes": _lines(
            syllabus.get("learning_outcomes") or outcomes.get("items") or [], limit=20
        ),
        "textbooks": _lines(
            (
                " — ".join(part for part in (book.get("title"), book.get("details")) if part)
                for book in materials["textbooks"] or []
            ),
            limit=6,
        ),
        "assessment": [
            {"name": part["component_ar"], "percent": part["percent"]}
            for part in grading.get("components") or []
            if part.get("percent")
        ],
    }
    outline = {key: value for key, value in outline.items() if value}
    if not outline:
        return None
    sources = [_url(grading.get("source_url")), *(_url(each["url"]) for each in course["sources"])]
    source = next((url for url in sources if url is not None), None)
    return {**outline, "source_url": source} if source is not None else outline


def _description(text: str | None, limit: int = 2_000) -> str | None:
    """What a course is about, cut at the last sentence that fits."""
    if text is None:
        return None
    text = _NEXT_ENTRY.sub("", _ZERO_FOR_A_STOP.sub(". ", text)).replace("  ", " ").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    return cut[: max(cut.rfind(". "), cut.rfind("، "), limit // 2) + 1].strip()


def _url(value: object) -> str | None:
    return value if isinstance(value, str) and value.startswith("https://") else None


def _courses(
    university: Mapping[str, Any],
    outlines: Mapping[tuple[str, str], Mapping[str, Any]],
    other_codes: Mapping[tuple[str, str], Sequence[str]],
) -> list[dict[str, Any]]:
    """Every course the university's plans list, once per code."""
    listings: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for major in university["majors"]:
        for listing in major["courses"]:
            identity = _identity(listing)
            if identity is not None:
                listings[identity[0]].append(listing)
    courses: list[dict[str, Any]] = []
    for known_by, entries in sorted(listings.items()):
        identity = _identity(entries[0])
        code = identity[1] if identity is not None else None
        names = [_names(entry) for entry in entries]
        hours = _commonest(
            str(entry["credit_hours"])
            for entry in entries
            if entry["credit_hours"] is not None and entry["credit_hours"] <= MAX_PLAUSIBLE_CREDITS
        )
        required = dict.fromkeys(
            other
            for entry in entries
            for value in entry["prerequisites"] or []
            if (other := catalogue.course_code(_text(value))) and other != code
        )
        english = _commonest(name for name, _ in names)
        arabic = _commonest(name for _, name in names)
        if english is None and arabic is None:
            continue
        course: dict[str, Any] = {"code": code, "name_en": english, "name_ar": arabic}
        key = (university["id"], known_by)
        if others := [other for other in other_codes.get(key, ()) if other not in listings]:
            course["other_codes"] = others
        if hours is not None:
            course["credit_hours"] = float(hours)
        if required:
            course["prerequisites"] = list(required)
        published = outlines.get(key)
        if published is not None and (outline := _outline(published)) is not None:
            course["outline"] = outline
        courses.append({field: value for field, value in course.items() if value is not None})
    return courses


# ------------------------------------------------------------------------- programmes ---


def _elective(category: str | None) -> bool | None:
    """Whether a plan's category lets the student choose the course, where it says so."""
    if category is None:
        return None
    if category.endswith("elective"):
        return True
    return False if category.endswith("compulsory") else None


def _programmes(
    university: Mapping[str, Any], majors: _Majors, listed: set[str]
) -> list[dict[str, Any]]:
    """Every major the university offers, once, with the courses of every campus's plan."""
    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for major in university["majors"]:
        root = majors.of(major)
        if root is not None:
            grouped[root].append(major)
    programmes: list[dict[str, Any]] = []
    for root, variants in grouped.items():
        plan: dict[str, dict[str, Any]] = {}
        for variant in variants:
            for listing in variant["courses"]:
                identity = _identity(listing)
                if identity is None or identity[0] not in listed:
                    continue
                placed = {
                    "year": listing["academic_year"],
                    "semester": _SEMESTERS.get(listing["semester"]),
                    "elective": _elective(listing["category"]),
                }
                held = plan.setdefault(identity[0], {"course": identity[0]})
                for field, value in placed.items():
                    if value is not None:
                        held.setdefault(field, value)
        faculties = [_names(variant, "faculty") for variant in variants]
        programme = {
            **majors.fields(root),
            "faculty_en": _commonest(english for english, _ in faculties),
            "faculty_ar": _commonest(arabic for _, arabic in faculties),
            "plan": list(plan.values()),
        }
        programmes.append({field: value for field, value in programme.items() if value})
    return sorted(programmes, key=lambda each: each.get("major_en") or each["major_ar"])


# ---------------------------------------------------------------------------- grading ---


def _grading(entry: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """How a university marks, from its own regulations, or `None` where none was collected."""
    if entry is None or entry["grading_system"] is None:
        return None
    percentage = entry["grading_system"] == "percentage"
    threshold: Mapping[str, Any] = next(iter(entry["cumulative_average_threshold"] or []), {})
    grading = {
        "scale": "percentage" if percentage else "points",
        "out_of": threshold.get("out_of") or (100 if percentage else 4),
        "pass_mark": entry["course_passing_mark_percent"],
        "minimum_average": threshold.get("value"),
        "points": _text(entry["points_scale_as_published_ar"]),
        "source_url": _url(entry["source_url"]),
    }
    return {field: value for field, value in grading.items() if value is not None}


# ------------------------------------------------------------------------------ build ---


def _load(path: Path) -> dict[str, Any]:
    document: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return document


def slug_of(university: Mapping[str, Any]) -> str:
    """The university's file and logo key: the name its own site goes by (`just`, `psut`)."""
    host = urlsplit(str(university["official_site"])).hostname or str(university["id"])
    return host.removeprefix("www.").split(".")[0]


def build(datasets: Path, logos: Path | None = None) -> dict[str, dict[str, Any]]:
    """The catalogue file of every university, by slug."""
    universities = _load(datasets / "jordan_universities_dataset.json")["universities"]
    materials = _load(datasets / "jordan_logos_course_materials_schools.json")["courses"]
    extras = _load(datasets / "jordan_university_majors_extras.json")

    outlines = {
        (course["university_id"], code): course
        for course in materials
        if (code := catalogue.course_code(_text(course["course_code"])))
    }
    other_codes: dict[tuple[str, str], list[str]] = defaultdict(list)
    for listed in extras["alternative_course_codes"]:
        code = catalogue.course_code(_text(listed["course_code"]))
        other = catalogue.course_code(_text(listed["alternative_code"]))
        if code and other and other not in other_codes[listed["university_id"], code]:
            other_codes[listed["university_id"], code].append(other)
    grading = {entry["university_id"]: entry for entry in extras["passing_marks"]}
    majors = _Majors(major for university in universities for major in university["majors"])

    files: dict[str, dict[str, Any]] = {}
    for university in universities:
        slug = slug_of(university)
        courses = _courses(university, outlines, other_codes)
        english, arabic = _names(university)
        entry: dict[str, Any] = {
            "name_en": english,
            "name_ar": arabic,
            "aliases": [slug.upper()],
            "country": COUNTRY,
            "grading": _grading(grading.get(university["id"])),
            "courses": courses,
            "programmes": _programmes(
                university,
                majors,
                {
                    course.get("code") or course.get("name_en") or course["name_ar"]
                    for course in courses
                },
            ),
        }
        if logos is not None and (logos / f"{slug}.webp").is_file():
            entry["logo"] = slug
        files[slug] = {field: value for field, value in entry.items() if value is not None}
    return files


def _read_by_hand(path: Path) -> dict[str, Any]:
    """What a file already holds that no dataset does: its handbook, the marking rules checked
    against the regulations with it, and the other names people write. A rebuild keeps them."""
    if not path.is_file():
        return {}
    held = _load(path)["universities"][0]
    kept = ("aliases", "grading", "handbook") if "handbook" in held else ("aliases",)
    return {field: held[field] for field in kept if field in held}


def _written(entry: Mapping[str, Any]) -> str:
    """One university's file: a course, a programme and a handbook's fact to a line, so a change
    reads as one."""

    def compact(value: object) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    def book(value: Mapping[str, Any]) -> str:
        parts = (
            f"  {compact(name)}:[\n" + ",\n".join(f"   {compact(item)}" for item in part) + "\n  ]"
            if isinstance(part, list)
            else f"  {compact(name)}:{compact(part)}"
            for name, part in value.items()
        )
        return "{\n" + ",\n".join(parts) + "\n }"

    head = ",\n".join(
        f" {compact(field)}:{book(value) if field == 'handbook' else compact(value)}"
        for field, value in entry.items()
        if field not in {"courses", "programmes"}
    )
    lists = ",\n".join(
        f" {compact(field)}:[\n"
        + ",\n".join(f"  {compact(item)}" for item in entry[field])
        + "\n ]"
        for field in ("courses", "programmes")
    )
    return f'{{"universities":[{{\n{head},\n{lists}\n}}]}}\n'


def main(argv: Sequence[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("datasets", type=Path, help="the folder of collected datasets")
    parser.add_argument("--logos", type=Path, help="the folder of logos the client ships")
    arguments = parser.parse_args(argv)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    files = build(arguments.datasets, arguments.logos)
    for stale in OUTPUT.glob("*.json"):
        if stale.stem not in files:
            stale.unlink()
    for slug, entry in files.items():
        entry.update(_read_by_hand(OUTPUT / f"{slug}.json"))
        (OUTPUT / f"{slug}.json").write_text(_written(entry), encoding="utf-8", newline="\n")
    problems = catalogue.validate(catalogue.load(OUTPUT))
    for problem in problems:
        logger.error("%s", problem)
    if problems:
        raise SystemExit(1)
    logger.info(
        "Wrote %d universities, %d programmes and %d courses",
        len(files),
        sum(len(entry["programmes"]) for entry in files.values()),
        sum(len(entry["courses"]) for entry in files.values()),
    )


if __name__ == "__main__":
    main()
