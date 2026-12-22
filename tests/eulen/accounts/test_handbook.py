"""What a university publishes about being there (`eulen/accounts/handbook.py`, §8.3.2).

A handbook is refused where a claim has no source, an address would not work for the next reader,
or a date contradicts itself: each of those would be told to a student as their university's rule.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import catalogue
from eulen.accounts.handbook import Handbook
from tests.eulen.accounts.test_catalogue import NOW, _file


def _book(**overrides: Any) -> dict[str, Any]:
    book: dict[str, Any] = {
        "site": "https://northfield.example",
        "sources": [
            {
                "id": "rules",
                "title": "Bachelor's regulations",
                "url": "https://northfield.example/rules",
                "opened_on": "2026-12-22",
            }
        ],
        "facts": [
            {
                "topic": "attendance",
                "says": "Missing over 15% of a course's hours bars you from its final.",
                "source": "rules",
                "quote": "لا يسمح للطالب بالتغيب عن أكثر من 15% من الساعات المقررة",
            }
        ],
        "dates": [
            {
                "what": "Final exams",
                "kind": "exams",
                "term": "First semester 2026/2027",
                "starts": "2027-01-17",
                "ends": "2027-01-28",
                "source": "rules",
                "quote": "الامتحانات النهائية 17-01-2027 28-01-2027",
            }
        ],
    }
    return {**book, **overrides}


def _changed(part: str, **fields: Any) -> dict[str, Any]:
    book = _book()
    return {**book, part: [{**book[part][0], **fields}]}


@pytest.mark.parametrize(
    "book",
    [
        _changed("facts", source="elsewhere"),
        _changed("dates", source="elsewhere"),
        _changed("facts", quote=""),
        _changed("facts", topic="weather"),
        _changed("dates", ends="2027-01-01"),
        _changed("sources", url="https://web.archive.org/web/2020/northfield.example"),
        _changed("sources", url="https://northfield.example/rules;jsessionid=1"),
        _book(sources=_book()["sources"] * 2),
        _book(facts=_book()["facts"] * 2),
        _book(dates=_book()["dates"] * 2),
        _book(site="northfield.example"),
        _book(motto="Onwards"),
    ],
)
def test_a_handbook_that_could_mislead_is_refused(book: dict[str, Any]) -> None:
    Handbook.model_validate(_book())
    with pytest.raises(ValidationError):
        Handbook.model_validate(book)


async def test_an_import_stores_it_and_a_later_one_without_it_clears_it(
    session: AsyncSession,
) -> None:
    document = _file()
    document["universities"][0]["handbook"] = _book()
    await catalogue.apply(session, catalogue.Catalogue.model_validate(document), now=NOW)
    known = {u.known_by[0]: u for u in await catalogue.universities_known(session, arabic=False)}
    northfield, southvale = known["Northfield University"], known["Southvale University"]

    held = await catalogue.handbook_of(session, northfield.id)
    assert held == Handbook.model_validate(_book())
    assert "nfu" in northfield.known_by
    assert await catalogue.handbook_of(session, southvale.id) is None
    assert await catalogue.handbook_of(session, None) is None

    await catalogue.apply(session, catalogue.Catalogue.model_validate(_file()), now=NOW)
    assert await catalogue.handbook_of(session, northfield.id) is None


def test_every_bundled_university_says_where_it_publishes() -> None:
    """Each has an official site and at least one official page, and nothing without a source."""
    universities = catalogue.load(catalogue.BUNDLED).universities
    assert [u.name_en for u in universities if u.handbook is None] == []
    assert [u.name_en for u in universities if u.handbook and not u.handbook.pages] == []
    unsourced = [u.name_en for u in universities if u.grading and not u.grading.source_url]
    assert unsourced == []
