"""Which candidates are preprints, and what the model is told about one (§22.4).

The academic rung describes its whole result set as "peer-reviewed or preprint literature",
which is true of the set and of no particular passage in it. `preprints` is what lets a
passage that is a preprint server's deposit say so.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from eulen.knowledge.external import preprints
from eulen.knowledge.external.candidate_ranking import _labelled
from eulen.knowledge.external.credibility import CredibilitySignals
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.models import DocumentKind
from eulen.knowledge.sources import SourceKind


@pytest.mark.parametrize(
    "canonical_id",
    [
        "arxiv:2103.01234",
        "doi:10.48550/arxiv.2312.03607",  # arXiv
        "doi:10.2139/ssrn.1234567",  # SSRN
        "doi:10.21203/rs.3.rs-1234567/v1",  # Research Square
        "doi:10.20944/preprints202401.0001.v1",  # Preprints.org
        "doi:10.26434/chemrxiv-2024-abcde",  # ChemRxiv
        "doi:10.31223/x5abcd",  # EarthArXiv
        "doi:10.31219/osf.io/abcde",  # OSF Preprints
        "doi:10.36227/techrxiv.12345678.v1",  # TechRxiv
        "doi:10.1101/2024.03.01.123456",  # bioRxiv / medRxiv
    ],
)
def test_a_preprint_servers_deposit_is_a_preprint(canonical_id: str) -> None:
    assert preprints.is_preprint(canonical_id)


@pytest.mark.parametrize(
    "canonical_id",
    [
        "doi:10.1016/j.cell.2024.01.001",
        "doi:10.1038/s41586-024-00001-1",
        # Cold Spring Harbor registers its reviewed journals under the same prefix as bioRxiv
        # and medRxiv; only a deposit's DOI carries its posting date.
        "doi:10.1101/gr.123456.121",
        "doi:10.1101/cshperspect.a001234",
        "doi:10.1101/2024.03",
        "openalex:w123456789",
        "pmid:12345678",
        "url:0123abcd",
        # A prefix is matched whole: a longer registrant code that starts with a listed one is
        # a different registrant.
        "doi:10.20944123/x",
        "doi:10.480000/x",
    ],
)
def test_anything_else_is_left_as_it_was(canonical_id: str) -> None:
    assert not preprints.is_preprint(canonical_id)


def test_the_academic_rungs_generic_label_is_replaced_for_a_known_preprint() -> None:
    """The generic string says peer-reviewed *or* preprint, which a known preprint settles."""
    assert preprints.disclose(SourceKind.ACADEMIC.disclosure) == preprints.NOTE


def test_a_more_specific_label_keeps_what_it_says() -> None:
    """Rung 4's "the abstract of an academic paper" says an abstract is not a body passage
    (§10.8); the note is added to it, not substituted for it."""
    specific = "the abstract of an academic paper"

    assert preprints.disclose(specific) == f"{specific} ({preprints.NOTE})"


def candidate(canonical_id: str, *, disclosure: str | None = None) -> ExternalCandidate:
    return ExternalCandidate(
        canonical_id=canonical_id,
        title="A paper",
        text="An abstract.",
        language="en",
        kind=DocumentKind.PAPER,
        signals=CredibilitySignals(),
        disclosure=disclosure,
    )


def test_a_preprint_candidate_carries_its_own_label_and_another_is_untouched() -> None:
    generic = SourceKind.ACADEMIC.disclosure
    journal = candidate("doi:10.1016/j.cell.2024.01.001")

    assert _labelled(candidate("arxiv:2103.01234"), generic).disclosure == preprints.NOTE
    assert _labelled(journal, generic) is journal


def test_a_preprint_found_by_the_paper_index_keeps_its_abstract_wording() -> None:
    abstract = "the abstract of an academic paper"
    labelled = _labelled(candidate("doi:10.48550/arxiv.2312.03607", disclosure=abstract), "ignored")

    assert labelled.disclosure == f"{abstract} ({preprints.NOTE})"
    assert replace(labelled, disclosure=abstract) == candidate(
        "doi:10.48550/arxiv.2312.03607", disclosure=abstract
    )
