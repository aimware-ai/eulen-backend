"""PubMed / PMC, restricted to the open-access subset (§10.7).

**The open-access subset, not PubMed at large, and the restriction is the licence.** §10.7
puts "PubMed / PMC (Open Access subset)" in MVP precisely because that subset carries
licences permitting reuse; the wider index contains abstracts Eulen has no right to store
and redistribute inside a commercial product. The filter is applied in the query rather than
checked afterwards, so a record outside the subset is never retrieved in the first place.

**Two calls per search, because that is E-utilities' shape.** `esearch` returns identifiers
matching a query and `efetch` returns the records for identifiers — there is no single
endpoint returning both. The pair is why this provider costs more latency than the others
and why its result count is capped tighter.

**XML rather than JSON, deliberately.** `esummary` answers JSON but omits the abstract
entirely, which is the one field Eulen needs — an abstract is the quotable span, and a
provider returning everything except it contributes nothing groundable. `efetch` answers XML
and includes it.

**The XML is parsed with entity expansion switched off** (`providers.parse_xml`). §21.3
treats externally fetched content as untrusted including from a known endpoint, and a
billion-laughs document expands under the standard library's parser on this runtime —
measured, not assumed. A public service is exactly what a network attacker or a compromised
upstream would impersonate, so "it comes from NCBI" is not a parser configuration.

**A key raises the rate limit and is not required.** NCBI permits three requests per second
unauthenticated and ten with a key, so an unkeyed deployment is slower rather than blocked —
which is why `available()` does not depend on one. **Eulen does not pace this call**: §21.4's
per-host throttle governs pages fetched through `FetchLadder`, and a provider API request does
not pass through it — it leaves on the shared `httpx2` client. A refusal therefore arrives as a
`ProviderError` that `academic.py` records as one failed provider, and what keeps Eulen inside
the published rate is how little this rung asks, not a limiter. `doaj.py` carries the same
statement in full, including why the alternative is a decision rather than a line.
"""

from __future__ import annotations

from typing import Any, Final

import httpx2

from eulen.knowledge.external.credibility import CredibilitySignals, normalise_doi
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.providers import (
    MAX_ABSTRACT_CHARACTERS,
    ProviderError,
    get_json,
    get_text,
    parse_xml,
)
from eulen.knowledge.models import DocumentKind

NAME: Final = "pubmed"
ESEARCH: Final = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
EFETCH: Final = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"

OPEN_ACCESS_FILTER: Final = "pubmed pmc open access[filter]"
"""§10.7's restriction, as PMC's own filter term.

Applied in the query so the subset is what is *searched*, not what is kept. Filtering
afterwards would mean Eulen had already received records it has no right to store, and would
make the licence boundary a property of this module's discipline rather than of the request.
"""

MAX_IDENTIFIERS: Final = 25
"""How many records one search fetches.

Tighter than the other providers because each result costs a second round trip's worth of
XML, and the descent's shared deadline (§10.1.1) is what pays for it. Twenty-five is well
past what a `top_k` of eight needs after ranking.
"""


class PubMedProvider:
    """PubMed Central's open-access subset (§10.7)."""

    def __init__(self, client: httpx2.AsyncClient, *, api_key: str | None) -> None:
        self._client = client
        self._api_key = api_key

    @property
    def name(self) -> str:
        return NAME

    def available(self) -> bool:
        """Always. A key raises NCBI's rate limit rather than granting access."""
        return True

    def _params(self, **extra: object) -> dict[str, object]:
        params: dict[str, object] = {"db": "pmc", **extra}
        if self._api_key:
            params["api_key"] = self._api_key
        return params

    async def search(
        self, query: str, *, language: str, limit: int, timeout: float
    ) -> tuple[ExternalCandidate, ...]:
        """`esearch` for identifiers, then `efetch` for the records."""
        terms = query.strip()
        if not terms:
            return ()
        found = await get_json(
            self._client,
            NAME,
            ESEARCH,
            params=self._params(
                term=f"({terms}) AND {OPEN_ACCESS_FILTER}",
                retmode="json",
                retmax=max(1, min(limit, MAX_IDENTIFIERS)),
            ),
            timeout=timeout,
        )
        result = found.get("esearchresult") if isinstance(found, dict) else None
        identifiers = result.get("idlist") if isinstance(result, dict) else None
        if not isinstance(identifiers, list):
            raise ProviderError(NAME, "the search response carried no identifier list")
        usable = [str(value) for value in identifiers if str(value).strip()]
        if not usable:
            return ()

        document = await get_text(
            self._client,
            NAME,
            EFETCH,
            params=self._params(id=",".join(usable), retmode="xml"),
            timeout=timeout,
        )
        return _parse(document, language=language)


def _parse(document: str, *, language: str) -> tuple[ExternalCandidate, ...]:
    """PMC's `efetch` XML into candidates, through the hardened parser."""
    root = parse_xml(NAME, document)
    candidates: list[ExternalCandidate] = []
    for article in root.iter("article"):
        candidate = _as_candidate(article, language=language)
        if candidate is not None:
            candidates.append(candidate)
    return tuple(candidates)


def _identifier(article: Any, kind: str) -> str:
    for node in article.iter("article-id"):
        if node.get("pub-id-type") == kind and node.text and node.text.strip():
            return str(node.text).strip()
    return ""


def _text(node: Any) -> str:
    """All text under a node, in document order.

    `itertext` rather than `.text`, because PMC marks up abstracts with inline elements —
    italics for species names, `<sup>` for exponents — and reading only the first text node
    would truncate an abstract at its first italicised word. Sections are separated by a
    space so `<p>` boundaries do not fuse two sentences into one word.
    """
    if node is None:
        return ""
    return str(" ".join(fragment.strip() for fragment in node.itertext() if fragment.strip()))


def _as_candidate(article: Any, *, language: str) -> ExternalCandidate | None:
    abstract = _text(article.find(".//abstract"))[:MAX_ABSTRACT_CHARACTERS].strip()
    if not abstract:
        return None
    pmcid = _identifier(article, "pmc")
    pmid = _identifier(article, "pmid")
    doi = normalise_doi(_identifier(article, "doi"))

    external: dict[str, str] = {}
    if pmcid:
        external["pmcid"] = pmcid
    if pmid:
        external["pmid"] = pmid
    signals = CredibilitySignals(doi=doi, external_ids=external, year=_year(article))
    canonical = signals.key
    if canonical is None:
        return None

    title = _text(article.find(".//article-title"))
    return ExternalCandidate(
        canonical_id=canonical,
        title=title or canonical,
        text=abstract,
        language=language,
        kind=DocumentKind.PAPER,
        url=(
            f"https://www.ncbi.nlm.nih.gov/pmc/articles/PMC{pmcid}/"
            if pmcid
            else (f"https://doi.org/{doi}" if doi else "")
        ),
        signals=signals,
        external_ids=external,
    )


def _year(article: Any) -> int | None:
    for node in article.iter("pub-date"):
        year = node.find("year")
        if year is not None and year.text and year.text.strip().isdigit():
            return int(year.text.strip())
    return None


__all__ = [
    "EFETCH",
    "ESEARCH",
    "MAX_IDENTIFIERS",
    "NAME",
    "OPEN_ACCESS_FILTER",
    "PubMedProvider",
]
