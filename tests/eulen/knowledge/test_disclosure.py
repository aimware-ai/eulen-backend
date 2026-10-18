"""§22.4's words for a preprint, and how a document's own fact selects them.

The academic rung describes its whole result set as "peer-reviewed or preprint literature". A
document that is a preprint server's deposit (`CorpusDocument.preprint`) is described as the
preprint it is, by whichever rung serves it.
"""

from __future__ import annotations

from eulen.knowledge.models import DocumentKind
from eulen.knowledge.sources import (
    PREPRINT_NOTE,
    SourceKind,
    disclosure_for,
    preprint_disclosure,
)


def test_the_academic_rungs_generic_label_is_replaced_for_a_known_preprint() -> None:
    """The generic string says peer-reviewed *or* preprint, which a known preprint settles."""
    assert preprint_disclosure(SourceKind.ACADEMIC.disclosure) == PREPRINT_NOTE


def test_a_more_specific_label_keeps_what_it_says() -> None:
    """Rung 4's "the abstract of an academic paper" says an abstract is not a body passage
    (§10.8); the note is added to it, not substituted for it."""
    specific = "the abstract of an academic paper"

    assert preprint_disclosure(specific) == f"{specific} ({PREPRINT_NOTE})"


def test_a_preprint_paper_is_described_as_one_whatever_the_rung_says() -> None:
    assert (
        disclosure_for(DocumentKind.PAPER, default="the student's own material", preprint=True)
        == PREPRINT_NOTE
    )


def test_a_paper_that_is_not_a_preprint_is_described_as_before() -> None:
    assert (
        disclosure_for(DocumentKind.PAPER, default="the student's own material")
        == SourceKind.ACADEMIC.disclosure
    )


def test_the_flag_means_nothing_for_a_document_that_is_not_a_paper() -> None:
    """Only a paper can be a preprint; a flag on anything else must not change its words."""
    assert disclosure_for(DocumentKind.WEB, default="x", preprint=True) == (
        SourceKind.WEB_SEARCH.disclosure
    )
    assert disclosure_for(DocumentKind.BOOK, default="x", preprint=True) == (
        SourceKind.BOOK_LIBRARY.disclosure
    )
