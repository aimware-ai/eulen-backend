"""Which candidates are preprints, and what the model is told about one (§22.4, §10.7).

**The academic rung's disclosure is a statement about a whole result set.** `SourceKind.ACADEMIC`
describes every passage it returns as "peer-reviewed or preprint literature", which is true of
the set and tells the model nothing about any one passage in it. §22.4's rule is that the label
says what each passage *is* before the model writes about it, and a preprint is the one kind of
academic passage whose difference matters to a sentence: it has not been through the review that
"according to a study" implies.

**A candidate is a preprint when its identifier is one of a preprint server's, and only then.**
The decision is made from what Eulen already holds for every candidate — its scheme-prefixed
identity (`ExternalCandidate.canonical_id`) — because the venue, the year and the link are
missing from most provider records, and a rule that needed them would match almost nothing. The
list is closed and each entry is the prefix a preprint server registers its deposits under
(checked against the registrant each prefix names at Crossref and DataCite); an identifier
outside it is left as it was. That is the direction of error this accepts: a preprint under a
prefix not listed here keeps the generic label, which is still true, where a guess would put
"not peer reviewed" on a reviewed paper.

**Bare `10.1101/` is not on the list.** Cold Spring Harbor Laboratory registers bioRxiv and
medRxiv deposits and its own reviewed journals under that one prefix, so the prefix alone says
nothing. A deposit's DOI carries its posting date (`10.1101/2024.03.01.123456`) and a journal
article's does not, which is what tells them apart.
"""

from __future__ import annotations

import re
from typing import Final

from eulen.knowledge.sources import SourceKind

_ARXIV_KEY: Final = "arxiv:"
"""The scheme `CredibilitySignals.key` gives a preprint that has no DOI."""

_DOI_PREFIXES: Final[tuple[str, ...]] = (
    "doi:10.48550/",  # arXiv
    "doi:10.2139/",  # SSRN
    "doi:10.21203/",  # Research Square
    "doi:10.20944/",  # Preprints.org
    "doi:10.26434/",  # ChemRxiv
    "doi:10.31223/",  # EarthArXiv
    "doi:10.31219/",  # OSF Preprints
    "doi:10.36227/",  # TechRxiv
)
"""The registrants whose DOIs name a preprint server's deposits, as canonical identifiers
(`credibility.normalise_doi` has already lower-cased them)."""

_BIORXIV_DEPOSIT: Final = re.compile(r"doi:10\.1101/\d{4}\.\d{2}\.\d{2}\.")
"""bioRxiv and medRxiv: the prefix is shared with reviewed journals, the posting date is not."""

NOTE: Final = "a preprint, not peer reviewed"
"""What a preprint is, in the words the model reads (§22.4)."""


def is_preprint(canonical_id: str) -> bool:
    """Whether a candidate with this scheme-prefixed identity is a preprint server's deposit."""
    return (
        canonical_id.startswith((_ARXIV_KEY, *_DOI_PREFIXES))
        or _BIORXIV_DEPOSIT.match(canonical_id) is not None
    )


def disclose(held: str) -> str:
    """The disclosure for a preprint whose candidate would otherwise be described as `held`.

    The academic rung's own string says the passage is peer-reviewed *or* a preprint, which a
    known preprint settles, so it is replaced outright. Any other string is already specific —
    "the abstract of an academic paper" is the rung-4 form that says an abstract is not a body
    passage (§10.8) — and keeps what it says, with the note added.
    """
    if held == SourceKind.ACADEMIC.disclosure:
        return NOTE
    return f"{held} ({NOTE})"


__all__ = ["NOTE", "disclose", "is_preprint"]
