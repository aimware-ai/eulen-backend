"""§16.1's dedup keys: DOI, then normalised title+year. And the canonical item type three
vendors' vocabularies reduce to (§32.53)."""

from __future__ import annotations

import pytest

from eulen.workspace.reference_manager.entries import (
    ItemType,
    canonical_type,
    normalise_doi,
    normalise_title,
)


def test_normalise_title_folds_case_accents_and_punctuation() -> None:
    assert normalise_title("The Structure of Scientific Revolutions") == normalise_title(
        "the structure of scientific revolutions:"
    )
    assert normalise_title("Café society") == normalise_title("Cafe Society")


def test_normalise_title_collapses_whitespace() -> None:
    assert normalise_title("A  Title   With   Spaces") == normalise_title("A Title With Spaces")


def test_normalise_doi_strips_resolver_prefix_and_case() -> None:
    assert normalise_doi("https://doi.org/10.1234/ABC") == "10.1234/abc"
    assert normalise_doi("10.1234/abc") == "10.1234/abc"
    assert normalise_doi("doi:10.1234/ABC") == "10.1234/abc"


def test_normalise_doi_is_the_products_canonical_form_and_not_a_second_spelling() -> None:
    """The resolver spellings a vendor's own field carries, the legacy host included.

    This key was once its own prefix loop and it had drifted from
    `credibility.normalise_doi`: a `dx.doi.org` link was left whole, so one work imported
    under the old host and the same work imported bare became two records — and this value is
    what `reference_import_records.doi` stores, so the duplicate outlived the import.
    """
    legacy = normalise_doi("https://dx.doi.org/10.1234/ABC")
    secure = normalise_doi("http://dx.doi.org/10.1234/ABC")
    bare = normalise_doi("10.1234/abc")

    assert legacy == secure == bare == "10.1234/abc"
    assert normalise_doi("https://doi.org/10.1234/abc/") == "10.1234/abc"


@pytest.mark.parametrize(
    "raw",
    [
        "doi.org/10.1234/abc",
        "https://www.doi.org/10.1234/ABC",
        "DOI: 10.1234/abc",
        "urn:doi:10.1234/abc",
    ],
)
def test_normalise_doi_reads_the_spellings_a_reference_manager_writes(raw: str) -> None:
    assert normalise_doi(raw) == "10.1234/abc"


def test_normalise_doi_of_a_value_that_is_not_a_doi_is_none() -> None:
    """The key §16.1 dedups on: a value that is not a DOI must not become one, or every record
    carrying it is the same record."""
    assert normalise_doi("n/a") is None
    assert normalise_doi("https://publisher.example/article/7") is None


def test_normalise_doi_of_none_or_empty_is_none() -> None:
    assert normalise_doi(None) is None
    assert normalise_doi("") is None
    assert normalise_doi("   ") is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # The same article, spelled five ways by five sources.
        ("journalArticle", ItemType.ARTICLE),
        ("journal", ItemType.ARTICLE),
        ("JOUR", ItemType.ARTICLE),
        ("article", ItemType.ARTICLE),
        ("Journal Article", ItemType.ARTICLE),
        ("Electronic Article", ItemType.ARTICLE),
        ("NEWS", ItemType.ARTICLE),
        ("MGZN", ItemType.ARTICLE),
        ("book", ItemType.BOOK),
        ("BOOK", ItemType.BOOK),
        ("EBOOK", ItemType.BOOK),
        ("Edited Book", ItemType.BOOK),
        ("bookSection", ItemType.CHAPTER),
        ("incollection", ItemType.CHAPTER),
        ("ECHAP", ItemType.CHAPTER),
        ("Electronic Book Section", ItemType.CHAPTER),
        ("ENCYC", ItemType.CHAPTER),
        ("encyclopediaArticle", ItemType.CHAPTER),
        ("conferencePaper", ItemType.CONFERENCE),
        ("inproceedings", ItemType.CONFERENCE),
        ("CONF", ItemType.CONFERENCE),
        ("phdthesis", ItemType.THESIS),
        ("thesis", ItemType.THESIS),
        ("techreport", ItemType.REPORT),
        ("RPRT", ItemType.REPORT),
        ("Government Document", ItemType.REPORT),
        ("BLOG", ItemType.WEBPAGE),
        ("dataset", ItemType.DATASET),
    ],
)
def test_canonical_type_reduces_every_vendors_spelling(raw: str, expected: ItemType) -> None:
    assert canonical_type(raw) is expected


def test_canonical_type_defaults_to_misc_and_tolerates_absence() -> None:
    assert canonical_type(None) is ItemType.MISC
    assert canonical_type("") is ItemType.MISC
    assert canonical_type("somethingElse") is ItemType.MISC
