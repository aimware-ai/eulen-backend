"""§16.1's dedup rule without a database: what "the same work" means once a DOI and a
title+year have both been compared.

The matching itself is exercised against Postgres in `test_service.py`. These cover the parts
of the rule that are decisions rather than queries, so they run anywhere.
"""

from __future__ import annotations

import pytest

from eulen.workspace.models import ReferenceImportRecord
from eulen.workspace.reference_manager import service
from eulen.workspace.reference_manager.entries import (
    UNTITLED,
    Author,
    normalise_title,
)


def record(
    *, doi: str | None = None, authors: list[dict[str, str]] | None = None
) -> ReferenceImportRecord:
    """A stored record, unattached to a session: only what the comparison reads."""
    return ReferenceImportRecord(doi=doi, authors=authors or [])


KUHN = {"given": "Thomas", "family": "Kuhn", "literal": ""}
POPPER = {"given": "", "family": "", "literal": "Popper, Karl"}


@pytest.mark.parametrize(
    ("literal", "expected"),
    [
        ("Kuhn, Thomas S.", "kuhn"),
        ("Thomas S. Kuhn", "kuhn"),
        ("Kuhn", "kuhn"),
        ("Café, Zoë", "cafe"),
        ("الغزالي, محمد", normalise_title("الغزالي")),
        ("الغزالي، محمد", normalise_title("الغزالي")),
        ("محمد الغزالي", normalise_title("الغزالي")),
        ("King, Martin Luther, Jr.", "king"),
        ("Martin Luther King Jr.", "king"),
        ("", ""),
    ],
)
def test_a_family_name_is_read_the_same_whichever_way_it_is_written(
    literal: str, expected: str
) -> None:
    assert Author(literal=literal).family_key() == expected


def test_a_split_name_is_read_from_its_family_part() -> None:
    assert Author(given="Thomas", family="Kuhn").family_key() == "kuhn"
    assert Author(given="Martin Luther", family="King Jr.").family_key() == "king"
    assert Author(given="Thomas").family_key() == ""


@pytest.mark.parametrize(
    ("title", "is_key"),
    [
        ("The Structure of Scientific Revolutions", True),
        ("Hamlet", True),
        ("الذكاء الاصطناعي", True),
        (UNTITLED, False),
        ("untitled", False),
        ("  ", False),
        ("???", False),
    ],
)
def test_only_a_real_title_is_a_dedup_key(title: str, is_key: bool) -> None:
    """The placeholder every adapter writes for a record with no title, and a title that is
    nothing but punctuation, name no work — and are shared by every record that has them."""
    assert service._is_title_key(normalise_title(title)) is is_key


def test_two_dois_that_differ_are_two_works() -> None:
    assert not service._same_work(
        record(doi="10.1/a"), doi="10.1/b", authors=(Author(family="Kuhn"),)
    )


def test_a_doi_held_in_an_older_spelling_is_still_the_same_doi() -> None:
    """A row written before the canonicaliser learned every resolver spelling must not be
    read as a different DOI from the one it was."""
    assert service._same_work(record(doi="doi.org/10.1/a"), doi="10.1/a", authors=())


def test_a_missing_doi_on_either_side_vetoes_nothing() -> None:
    assert service._same_work(record(doi=None), doi="10.1/a", authors=())
    assert service._same_work(record(doi="10.1/a"), doi=None, authors=())


def test_authors_that_share_no_family_name_are_two_works() -> None:
    assert not service._same_work(
        record(authors=[KUHN]), doi=None, authors=(Author(literal="Popper, Karl"),)
    )


def test_one_shared_family_name_is_enough() -> None:
    assert service._same_work(
        record(authors=[KUHN, POPPER]), doi=None, authors=(Author(literal="Kuhn, T."),)
    )


def test_no_authors_on_either_side_vetoes_nothing() -> None:
    assert service._same_work(record(authors=[]), doi=None, authors=(Author(family="Kuhn"),))
    assert service._same_work(record(authors=[KUHN]), doi=None, authors=())
