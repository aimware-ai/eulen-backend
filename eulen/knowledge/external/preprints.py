"""Which sources are preprints (§22.4, §10.7).

**The academic rung's disclosure is a statement about a whole result set.** `SourceKind.ACADEMIC`
describes every passage it returns as "peer-reviewed or preprint literature", which is true of the
set and tells the model nothing about any one passage in it. §22.4's rule is that the label says
what each passage *is* before the model writes about it, and a preprint is the one kind of
academic passage whose difference matters to a sentence: it has not been through the review that
"according to a study" implies. What the model is told about one is `sources.preprint_disclosure`;
this module decides which sources it applies to, and the answer is stored on the document
(`corpus_documents.preprint`) so it holds wherever the document is read.

**Two rungs, and the order between them is the finding.** A DOI prefix names a *registrant*, not
a review status, so identity alone cannot answer the question — and neither can the registrant's
own type, because the two largest preprint servers do not use preprint type vocabularies. Measured
2026-10-18 against the registrants' own records:

- `is_preprint` is the **venue** rung, and it is decisive wherever it fires. An identifier under a
  preprint server is that server's deposit by construction, whatever type code the registrant
  files it under. SSRN deposits are `posted-content`/`preprint` *and* `journal-article` — the
  latter in the container "SSRN Electronic Journal", which is SSRN's own bucket for its abstracts
  and not a refereed journal — and arXiv registers at DataCite as `Text`/`Article`. Both are
  preprints. Letting a registrant's type override the venue would strip the label from every one.
- `registrant_is_preprint` is the **record** rung, and it is what closes the rest of the gap. A
  registrant that explicitly calls a work `posted-content` (Crossref) or `Preprint` (DataCite) is
  asserting it is unreviewed; nothing else can. This is the only rung that can reach a preprint
  under a general repository, which is where every remaining miss lives.

**Precedence: venue first, record only where the venue is silent.** `is_preprint(id) or
registrant_is_preprint(...)`. An identifier outside both is left as it was. That is the direction
of error this accepts: a preprint neither rung can name keeps the generic label, which is still
true, where a guess would put "not peer reviewed" on a reviewed paper.

**How each venue entry earned its place** (measured over the registrant's whole output under the
prefix, not a sample conditioned on OpenAlex labelling the work a preprint). Sixteen of the listed
Crossref prefixes are 100% `posted-content`; Research Square is 99.58%; Authorea is 99.87%, the
remainder 103 `dataset` records under a prefix whose 81,265 other records are preprints. SSRN is
83.92% `posted-content` and 16.08% `journal-article`, all of the latter in the "SSRN Electronic
Journal" container described above. Against OpenAlex's roughly 4.0 million DOI-bearing works typed
`preprint`, the list covers about 81%; with the record rung, recall on works the registrant itself
confirms is 259/259 on a 300-work sample where the venue rung alone reached 218/259. OpenAlex's
own type is a cross-check and not ground truth: 13.7% of that sample is typed `preprint` by
OpenAlex and something else by its registrant — Cold Spring Harbor *journal* articles under
`10.1101/`, OSF project registrations, AgEcon texts, Nature and APS articles. Those must keep the
generic label, and both rungs leave them there.

**What neither rung reaches.** About a fifth of OpenAlex's preprints sit under prefixes whose DOIs
are mostly not preprints, so the prefix cannot say: Zenodo (`10.5281`), the Open Science
Foundation's project DOIs (`10.17605`), and similar general repositories. The record rung reaches
the preprints among them — Zenodo's register at DataCite as `Preprint` — and correctly refuses the
datasets, registrations and conference papers beside them. A DOI whose registrant cannot be
reached is left unlabelled rather than guessed at.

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

CROSSREF_POSTED_CONTENT: Final = "posted-content"
"""Crossref's `type` for writing posted to a repository or preprint server.

Every subtype Crossref assigns to it is unreviewed material — `preprint`, `working-paper`, `other`
— so the type alone is the assertion, and it is the only part of the answer reachable through
this adapter's `select=` (Crossref's `/works` route publishes 59 selectable fields and `subtype`
is not among them). Copernicus files its preprint discussion papers as `posted-content`/`other`,
so a rule that waited for the `preprint` subtype would miss them; SSRN's and arXiv's preprints
never reach this constant at all, because the venue rung has already claimed them."""

DATACITE_PREPRINT: Final = "preprint"
"""DataCite's resource type for a preprint, matched case-insensitively.

`types.resourceTypeGeneral` and `types.resourceType` are both consulted: Zenodo sets the general
to `Preprint`, and a depositor may name the specific type alone."""


def is_preprint(canonical_id: str) -> bool:
    """Whether a source with this scheme-prefixed identity is a preprint server's deposit.

    The **venue** rung, and decisive wherever it fires — see the module docstring for why the
    registrant's own type does not override it. Pure and offline: the reference-manager import
    path calls it with nothing but a DOI in hand, and it is the safe answer whenever a registrant
    cannot be reached.
    """
    identity = canonical_id.strip().casefold()
    return (
        identity.startswith((_ARXIV_KEY, *_DOI_PREFIXES))
        or _BIORXIV_DEPOSIT.match(identity) is not None
    )


def registrant_is_preprint(
    *,
    crossref_type: str | None = None,
    datacite_general: str | None = None,
    datacite_specific: str | None = None,
) -> bool:
    """Whether a registrant's own content-type record asserts this work is a preprint.

    The **record** rung. `True` only on an explicit assertion — Crossref's `posted-content`, or
    DataCite's `Preprint` — and `False` on anything else, *including silence*. Silence is not an
    answer in either direction: a registrant that cannot be reached, or that holds no record, has
    said nothing, and the caller leaves the source as it was.

    Callers apply this only where `is_preprint` is already `False`. Applied alone it would strip
    the label from SSRN's and arXiv's preprints, which their registrants file as `journal-article`
    and `Text`/`Article`.
    """
    if crossref_type is not None and crossref_type.strip().casefold() == CROSSREF_POSTED_CONTENT:
        return True
    for declared in (datacite_general, datacite_specific):
        if declared is not None and declared.strip().casefold() == DATACITE_PREPRINT:
            return True
    return False


__all__ = ["is_preprint", "registrant_is_preprint"]
