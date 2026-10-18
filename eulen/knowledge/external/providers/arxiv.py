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
preprint has not been peer reviewed — is made per candidate by `preprints`, which describes an
`arxiv:` identity (and a DOI under arXiv's own prefix) as "a preprint, not peer reviewed".
`SourceKind.ACADEMIC`'s "peer-reviewed **or preprint** literature" remains what the rung says
of a candidate that is not recognisably one: arXiv is the rung's largest un-reviewed
contributor, and the set-level wording is no longer the only thing standing between a student
and a sentence that implies review. A record that carries the author's journal DOI is keyed by
that DOI (`CredibilitySignals.key`), so it is not recognised and keeps the set-level wording.

**Versioning is deliberately not tracked.** arXiv identifiers carry a version suffix
(`2103.01234v3`), and the abstract Eulen stores is whichever version answered. Stripping the
suffix keys every version to one document, which is right for retrieval — a student asking
about a paper means the paper — and means a revised abstract updates the stored one rather
than creating a second citable copy of the same work.
"""

from __future__ import annotations

import re
import time
from typing import Any, Final

import httpx2

from eulen.knowledge.external.credibility import CredibilitySignals, normalise_doi
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.plans import ProviderPlan, members_for, rungs_for
from eulen.knowledge.external.providers import (
    MAX_ABSTRACT_CHARACTERS,
    get_text,
    parse_xml,
)
from eulen.knowledge.external.query import QueryPlan
from eulen.knowledge.models import DocumentKind

NAME: Final = "arxiv"
QUERY_ENDPOINT: Final = "https://export.arxiv.org/api/query"

MAX_RESULTS: Final = 50
"""Results one arXiv query asks for, well inside its documented slicing limit."""

SECONDS_BETWEEN_REQUESTS: Final = 3.0
"""arXiv's documented politeness delay, and the reason this is the slowest provider here.

"In cases where the API needs to be called multiple times in a row, we encourage you to play
nice and incorporate a 3 second delay in your code." A provider that costs three seconds per
call is a provider worth not calling at all when its corpus cannot answer — which is what the
Arabic routing now does.
"""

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
        self,
        plan: QueryPlan,
        *,
        policy: ProviderPlan,
        language: str,
        limit: int,
        timeout: float,
    ) -> tuple[ExternalCandidate, ...]:
        """One arXiv query, with an explicit Boolean `search_query`.

        **A bare space means something different here than the adapter assumed.** arXiv documents
        that a space "is used to extend a `search_query` to include multiple fields", so
        `all:how does the loop of henle concentrate urine` is not a conjunction of terms in one
        field — it is an under-specified expression whose behaviour the documentation does not
        define. `AND`, `OR` and `ANDNOT` are documented; this sends them explicitly.

        **Arabic is not asked at all, and the routing says so rather than this module guessing.**
        arXiv's corpus is effectively English, so a question in another language reaches it only
        as the English terms the router derived (`plans.select`). The old
        docstring argued that an Arabic query "simply reaches this provider like any other, ranks
        poorly, and falls through" — but a rung at one request per three seconds is not free to
        fall through, and it is the slowest provider in the stack.

        **A `406` is arXiv asking to be left alone.** Measured: every request shape, `User-Agent`
        and transport answered `406` with an empty body for several minutes, then answered `200`
        again with no change on this side; a six-request burst did not re-trigger it. That is a
        time-bounded throttle, and `providers.raise_for_status` classifies it as one.
        """
        if plan.empty:
            return ()
        rungs = rungs_for(plan, policy)
        if not rungs:
            return ()

        deadline = time.monotonic() + timeout
        for rung in rungs:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            members = members_for(plan, policy, rung, question_language=language)
            if not members:
                continue
            candidates = await self._rung(
                _search_query(members, rung.operator),
                language=language,
                limit=limit,
                timeout=remaining,
            )
            if candidates:
                return candidates
        return ()

    async def _rung(
        self, search_query: str, *, language: str, limit: int, timeout: float
    ) -> tuple[ExternalCandidate, ...]:
        """One rung, as one request."""
        document = await get_text(
            self._client,
            NAME,
            QUERY_ENDPOINT,
            params={
                "search_query": search_query,
                "max_results": max(1, min(limit, MAX_RESULTS)),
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


def _search_query(members: tuple[str, ...], operator: str) -> str:
    """The members as an explicit `all:` Boolean expression.

    Every member carries its own field prefix and every operator is written out, because arXiv
    documents a bare space as *extending the query to multiple fields* — not as a conjunction.
    A multi-word member is quoted, which arXiv documents for phrases.

    `all:` rather than `abs:`, because arXiv titles are terse and the abstract is where a subject
    is actually described; `all:` includes the title anyway.
    """
    rendered = [f'all:"{member}"' if " " in member else f"all:{member}" for member in members]
    return f" {operator} ".join(rendered)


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
        # arXiv declares no per-item language and its corpus is effectively English. The turn's
        # language is only a placeholder here: the rung's `LanguageResolver` overwrites it with
        # the language the abstract is written in, so an English preprint found for an Arabic
        # question is an English candidate, kept, and not an "Arabic" one that then fails a check.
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
