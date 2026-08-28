"""arXiv: preprints, free, and the one source with no DOI to key on (§10.7).

**In MVP and free** (§10.7), with no key and no negotiation. It answers Atom XML rather than
JSON, parsed through `providers.parse_xml` with entity expansion off for the reason PubMed's
module records — §21.3 treats an external response as untrusted regardless of how reputable
the endpoint is.

**The one source that routinely has no DOI, which is why `external_ids` exists.** A preprint
before journal publication has an arXiv identifier and nothing else, and a `source_records`
schema that keyed only on DOI would be unable to store a credibility signal for a large part
of the physics, mathematics and computer-science literature. `CredibilitySignals.key` falls
through to `arxiv:2103.01234` and the GIN index on `external_ids` serves the lookup.

**A preprint is labelled as one, in the passage the model reads.** §22.4's rule is that a
non-academic source is never presented as an academic one; the finer distinction — that a
preprint has not been peer reviewed — is carried by `SourceKind.ACADEMIC`'s disclosure,
which says "peer-reviewed **or preprint** literature" rather than asserting review. That
wording is already in `sources.py` and is load-bearing here: arXiv is the rung's largest
un-reviewed contributor.

**Versioning is deliberately not tracked.** arXiv identifiers carry a version suffix
(`2103.01234v3`), and the abstract Eulen stores is whichever version answered. Stripping the
suffix keys every version to one document, which is right for retrieval — a student asking
about a paper means the paper — and means a revised abstract updates the stored one rather
than creating a second citable copy of the same work.
"""

from __future__ import annotations

import re
from typing import Any, Final

import httpx2

from eulen.knowledge.external.credibility import CredibilitySignals, normalise_doi
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.providers import (
    MAX_ABSTRACT_CHARACTERS,
    get_text,
    parse_xml,
)
from eulen.knowledge.models import DocumentKind

NAME: Final = "arxiv"
QUERY_ENDPOINT: Final = "https://export.arxiv.org/api/query"

_ATOM: Final = "{http://www.w3.org/2005/Atom}"
_ARXIV: Final = "{http://arxiv.org/schemas/atom}"

_VERSION_SUFFIX: Final = re.compile(r"v\d+$")
_YEAR: Final = re.compile(r"^(\d{4})-")


class ArxivProvider:
    """arXiv's Atom query API (§10.7)."""

    def __init__(self, client: httpx2.AsyncClient) -> None:
        self._client = client

    @property
    def name(self) -> str:
        return NAME

    def available(self) -> bool:
        """Always. arXiv needs no key and no agreement."""
        return True

    async def search(
        self, query: str, *, language: str, limit: int, timeout: float
    ) -> tuple[ExternalCandidate, ...]:
        """One arXiv query, sorted by relevance.

        `all:` searches every indexed field rather than titles alone, which matters because
        arXiv titles are terse and the abstract is where a subject is actually described.

        **No Arabic filter, because arXiv has no Arabic corpus to filter.** Submissions are
        effectively all English. Passing a language filter would return nothing and make an
        Arabic turn look like a failed search rather than a source with no coverage — so an
        Arabic query simply reaches this provider like any other, ranks poorly, and falls
        through to the sources §10.7.1 identifies as the Arabic surfaces.
        """
        terms = query.strip()
        if not terms:
            return ()
        document = await get_text(
            self._client,
            NAME,
            QUERY_ENDPOINT,
            params={
                "search_query": f"all:{terms}",
                "max_results": max(1, min(limit, 50)),
                "sortBy": "relevance",
            },
            timeout=timeout,
        )
        root = parse_xml(NAME, document)
        return tuple(
            candidate
            for entry in root.iter(f"{_ATOM}entry")
            if (candidate := _as_candidate(entry, language=language)) is not None
        )


def _text(entry: Any, tag: str) -> str:
    node = entry.find(tag)
    if node is None or node.text is None:
        return ""
    # arXiv wraps abstracts and titles at column width, so a naive read produces newlines
    # mid-sentence. Collapsing them is the one normalisation applied, and it is applied
    # *before* the text is stored — so §10.12 verifies quotations against the collapsed form,
    # which is also the form the model reads. Storing the wrapped text and collapsing at
    # render time would put those two out of step.
    return " ".join(node.text.split())


def _identifier(entry: Any) -> str:
    """The bare arXiv id, version suffix removed. See this module's docstring."""
    raw = _text(entry, f"{_ATOM}id")
    if not raw:
        return ""
    return _VERSION_SUFFIX.sub("", raw.rsplit("/abs/", 1)[-1].rsplit("/", 1)[-1])


def _as_candidate(entry: Any, *, language: str) -> ExternalCandidate | None:
    abstract = _text(entry, f"{_ATOM}summary")[:MAX_ABSTRACT_CHARACTERS].strip()
    if not abstract:
        return None
    identifier = _identifier(entry)
    if not identifier:
        return None

    doi_node = entry.find(f"{_ARXIV}doi")
    doi = normalise_doi(doi_node.text if doi_node is not None else None)
    signals = CredibilitySignals(
        doi=doi,
        external_ids={"arxiv": identifier},
        year=_published_year(entry),
    )
    canonical = signals.key
    if canonical is None:
        return None

    return ExternalCandidate(
        canonical_id=canonical,
        title=_text(entry, f"{_ATOM}title") or identifier,
        text=abstract,
        # arXiv declares no per-item language and its corpus is effectively English. The
        # turn's language is carried so the rung's re-verification sees the claim Eulen
        # actually made rather than an invented one — and for an Arabic turn the check then
        # drops the record, which is correct: it is not an Arabic source.
        language=language,
        kind=DocumentKind.PAPER,
        url=f"https://arxiv.org/abs/{identifier}",
        signals=signals,
        external_ids={"arxiv": identifier},
    )


def _published_year(entry: Any) -> int | None:
    match = _YEAR.match(_text(entry, f"{_ATOM}published"))
    return int(match.group(1)) if match else None


__all__ = ["NAME", "QUERY_ENDPOINT", "ArxivProvider"]
