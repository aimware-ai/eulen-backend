"""Which sources are preprints (§22.4, §10.7).

**The academic rung's disclosure is a statement about a whole result set.** `SourceKind.ACADEMIC`
describes every passage it returns as "peer-reviewed or preprint literature", which is true of
the set and tells the model nothing about any one passage in it. §22.4's rule is that the label
says what each passage *is* before the model writes about it, and a preprint is the one kind of
academic passage whose difference matters to a sentence: it has not been through the review that
"according to a study" implies. What the model is told about one is `sources.preprint_disclosure`;
this module decides which sources it applies to, and the answer is stored on the document
(`corpus_documents.preprint`) so it holds wherever the document is read.

**A candidate is a preprint when its identifier is one of a preprint server's, and only then.**
The decision is made from what Eulen already holds for every candidate — its scheme-prefixed
identity (`ExternalCandidate.canonical_id`) — because the venue, the year and the link are
missing from most provider records, and a rule that needed them would match almost nothing. The
list is closed and each entry is a prefix that registers preprint deposits and, as measured,
essentially nothing else; an identifier outside it is left as it was. That is the direction of
error this accepts: a preprint under a prefix not listed here keeps the generic label, which is
still true, where a guess would put "not peer reviewed" on a reviewed paper.

**How each entry earned its place** (measured on 2026-10-18). Every listed prefix is 99-100%
`posted-content` of subtype `preprint` at the registrant (Crossref), or an arXiv DOI at DataCite.
In Eulen's own committed candidate lists the rule fires on 21 of 2,211 DOIs and every one is a
preprint by its registrant's record. Against OpenAlex's roughly 4.0 million DOI-bearing works typed
`preprint`, the list covers about 81%. OpenAlex's own type is a cross-check and not ground truth:
it types every Cold Spring Harbor *journal* article under `10.1101/` as a preprint, which Crossref
contradicts (`journal-article`), so Crossref's record is what an entry is judged by.

**What it does not cover, and why that is deliberate.** About a fifth of OpenAlex's preprints sit
under prefixes whose DOIs are mostly not preprints, so the prefix cannot say: Zenodo (`10.5281`,
9.5% of its works), the Open Science Framework's project DOIs (`10.17605`, 71%), Qeios (4.4%),
eLife's reviewed-preprint model (10.7%), figshare (1.1%), ResearchGate (3.1%) and F1000 (2.3%).
Listing them would label a dataset or a refereed article "not peer reviewed". They keep the
generic label.

**`10.1101/` is listed by shape, not by prefix.** Cold Spring Harbor Laboratory registered bioRxiv
and medRxiv deposits and its own reviewed journals and books under that one prefix. A deposit's
DOI is either dated (`10.1101/2024.03.01.123456`) or, for the first years, six digits
(`10.1101/006098`); a journal article's is letters (`gad.351189.123`), and a book chapter's is
dotted (`087969672.42.605`). bioRxiv and medRxiv have since moved to openRxiv's `10.64898/`.
"""

from __future__ import annotations

import re
from typing import Final

_ARXIV_KEY: Final = "arxiv:"
"""The scheme `CredibilitySignals.key` gives a preprint that has no DOI."""

_DOI_PREFIXES: Final[tuple[str, ...]] = (
    "doi:10.48550/",  # arXiv (DataCite)
    "doi:10.2139/",  # SSRN
    "doi:10.21203/",  # Research Square
    "doi:10.20944/",  # Preprints.org
    "doi:10.26434/",  # ChemRxiv
    "doi:10.31223/",  # EarthArXiv
    "doi:10.31219/",  # OSF Preprints
    "doi:10.36227/",  # TechRxiv
    "doi:10.64898/",  # bioRxiv and medRxiv, as registered by openRxiv
    "doi:10.31234/",  # PsyArXiv
    "doi:10.31235/",  # SocArXiv
    "doi:10.35542/",  # EdArXiv
    "doi:10.31224/",  # engrXiv
    "doi:10.31730/",  # AfricArXiv
    "doi:10.31222/",  # MetaArXiv
    "doi:10.31228/",  # LawArXiv
    "doi:10.31237/",  # a preprint service hosted by the Center for Open Science
    "doi:10.31221/",  # a preprint service hosted by the Center for Open Science
    "doi:10.22541/",  # Authorea
)
"""The prefixes whose DOIs name a preprint server's deposits, as canonical identifiers
(`credibility.normalise_doi` has already lower-cased them)."""

_BIORXIV_DEPOSIT: Final = re.compile(r"doi:10\.1101/(?:\d{4}\.\d{2}\.\d{2}\.|\d{6}$)")
"""bioRxiv and medRxiv under the Cold Spring Harbor prefix: the posting date, or the six digits
of the first years. The prefix is shared with reviewed journals and books, whose suffixes are
neither."""


def is_preprint(canonical_id: str) -> bool:
    """Whether a source with this scheme-prefixed identity is a preprint server's deposit."""
    identity = canonical_id.strip().casefold()
    return (
        identity.startswith((_ARXIV_KEY, *_DOI_PREFIXES))
        or _BIORXIV_DEPOSIT.match(identity) is not None
    )


__all__ = ["is_preprint"]
