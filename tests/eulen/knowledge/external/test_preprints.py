"""Which sources are preprints (§22.4).

The academic rung describes its whole result set as "peer-reviewed or preprint literature",
which is true of the set and of no particular passage in it. `preprints` decides which sources are
a preprint server's deposit; `sources.preprint_disclosure` is what the model is then told, and is
tested with `disclosure_for` in `tests/eulen/knowledge/test_sources.py`.
"""

from __future__ import annotations

import pytest

from eulen.knowledge.external import preprints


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
