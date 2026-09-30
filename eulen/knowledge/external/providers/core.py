"""CORE: the world's largest aggregation of open-access repositories (§10.7, §10.7.1).

**Why it is a candidate at all.** CORE harvests institutional and subject repositories, theses
and journals — including the Arab world's university repositories, which the journal-centred
indexes under-cover. A live call for `مرض السكري الأطفال` returned 8,897 works, most of them
Arabic-language theses and articles with abstracts, and none of the six other providers is
organised around repositories. Whether that coverage is *relevant* coverage, in either language,
is what the campaign measures (`FREE_STACK_CORE_S2_PREREGISTRATION.md`); this module only makes
the source askable.

**Authentication is a bearer header, never a query parameter.** CORE accepts `api_key` in the
query string as well, and a key in a URL is a key in every proxy log, `Referer` and trace. The
header is the documented alternative and is the only form this module sends.

**The trailing slash is part of the address.** `/v3/search/works` answers `301` to
`/v3/search/works/`; following a redirect costs a round trip on every search and, on a client that
does not re-send headers across one, the credential. The documented path is used as it is.

**`exclude` is undocumented and measured.** CORE's works carry their whole extracted full text —
one result is 232 KB with it and 17 KB without — and `exclude=` drops fields. A 25-result response
is 0.40 MB with `fullText` excluded and 0.06 MB with every field this module does not read
excluded. Latency is mostly the vendor's own work per result (about 0.9 s plus 0.05 s per result,
measured), so the page is held to `PAGE_SIZE_MAXIMUM` rather than the rung's 50: at fifty
results one search takes 3.3-3.8 s, the whole of a provider's 4-second share. If the parameter
were ever ignored the responses would be larger, not wrong: nothing here reads a field it
excluded.

**Query syntax is Lucene-like, and three facts about it shaped the expression.** An unadorned
multi-word `q` is a disjunction (2.9 million hits for `insulin resistance obesity`), so conjunction
is written out; a bare term searches the whole record including full text, where a match in a
bibliography is not evidence about the work, so every term is pinned to `title` and `abstract`
(`fullText:` itself is rejected with a `500`); and a parenthesised multi-word group without an
operator is a `500` as well, so every multi-word member is quoted. A `500` from CORE with an
"Azure search failed" body is therefore a defect in the expression this module built, not an
outage, and surfaces as a `ProviderError` like any other.

**Its language field is mostly absent on the language that matters.** In the Arabic results
sampled, one of fifteen carried `language.code` at all. Adding a `language.code:ar` filter would
therefore discard most Arabic records rather than verify them, so no language filter is sent;
an Arabic question is asked in Arabic words and `language.LanguageResolver` labels what returns
from its own text (§10.7.1).

**Duplicates are the norm, and are collapsed here.** One repository deposit per row means the same
thesis arrives two or three times with different CORE ids. Records with the same normalised title
and year are one work (the highest-ranked wins); without this a single thesis occupies several
slots of the page.

**Identity.** A DOI when the record has one, otherwise `core:<id>` — scheme-prefixed so it cannot
collide with another provider's identifier. CORE's `citationCount` is 0 on almost every record and
0 here means "not counted", so it is carried as unknown rather than as a measured zero that could
outrank another provider's real count in a merge.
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
    ProviderError,
    clean_abstract,
    get_json,
    int_field,
    text_field,
)
from eulen.knowledge.external.query import QueryPlan, normalise
from eulen.knowledge.models import DocumentKind

NAME: Final = "core"
WORKS_ENDPOINT: Final = "https://api.core.ac.uk/v3/search/works/"

PAGE_SIZE_MAXIMUM: Final = 20
"""The most results one search asks for — a latency decision, measured, not CORE's ceiling.

CORE's search time grows with the page (25 results ≈ 2.1 s, 50 ≈ 3.3 s against ≈ 1.3 s for 10), and
a provider's share of the rung is four seconds for up to two rungs. Twenty results cost about
1.9 s, which leaves the second rung a chance when the first is empty."""

EXCLUDED_FIELDS: Final = (
    "fullText,references,authors,contributors,links,outputs,identifiers,dataProviders,"
    "sourceFulltextUrls,oaiIds,journals"
)
"""Everything a record carries that this module never reads. See the module docstring."""

_OPERATOR_WORDS: Final = frozenset({"and", "or", "not"})
"""Words a Lucene parser reads as operators. A member equal to one is dropped: it is a stopword
the analysis failed to remove, and as a bare token it would change the query's structure."""

_SYNTAX: Final = re.compile(r'[+\-&|!(){}\[\]^"~*?:\\/]')
"""Characters that are syntax, not text, in CORE's query language. `query.normalise` has already
removed punctuation, so this is the belt to that braces: a member is never allowed to carry one."""


class CoreProvider:
    """CORE works search, keyed (§10.7)."""

    def __init__(self, client: httpx2.AsyncClient, *, api_key: str | None) -> None:
        self._client = client
        self._api_key = api_key

    @property
    def name(self) -> str:
        return NAME

    def available(self) -> bool:
        """Whether a key is configured.

        CORE answers unauthenticated requests at a lower rate, but an unkeyed deployment is one
        nobody agreed terms for, and a rung that quietly used the anonymous route would work until
        the day it did not. Same rule as OpenAlex's (§10.7.2).
        """
        return bool(self._api_key)

    async def search(
        self,
        plan: QueryPlan,
        *,
        policy: ProviderPlan,
        language: str,
        limit: int,
        timeout: float,
    ) -> tuple[ExternalCandidate, ...]:
        """One CORE search, walking the plan's ladder until a rung answers.

        The same ladder every provider walks: a conjunction first, a disjunction if that finds
        nothing. Both are fielded over `title` and `abstract` — see the module docstring.
        """
        if not self.available() or plan.empty:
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
            expression = _expression(members, rung.operator)
            if not expression:
                continue
            candidates = await self._rung(
                expression, language=language, limit=limit, timeout=remaining
            )
            if candidates:
                return candidates
        return ()

    async def _rung(
        self, expression: str, *, language: str, limit: int, timeout: float
    ) -> tuple[ExternalCandidate, ...]:
        """One rung, as one request."""
        payload = await get_json(
            self._client,
            NAME,
            WORKS_ENDPOINT,
            params={
                "q": expression,
                "limit": max(1, min(limit, PAGE_SIZE_MAXIMUM)),
                "exclude": EXCLUDED_FIELDS,
            },
            headers={"Authorization": f"Bearer {self._api_key}"},
            timeout=timeout,
        )
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            raise ProviderError(NAME, "the response carried no results array")
        return _distinct(
            candidate
            for item in results
            if (candidate := _as_candidate(item, language=language)) is not None
        )


def _expression(members: tuple[str, ...], operator: str) -> str:
    """The members as a Lucene expression over `title` and `abstract`, or `""` if none survive.

    A conjunction is one clause per member, `(title:m OR abstract:m)`, joined with `AND`: a
    member may match in either field, every member must match somewhere. A disjunction is the
    same clauses joined with `OR`. A multi-word member is quoted; a single word is not.
    """
    clauses = []
    for member in members:
        cleaned = " ".join(_SYNTAX.sub(" ", member).split())
        if not cleaned or cleaned.casefold() in _OPERATOR_WORDS:
            continue
        value = f'"{cleaned}"' if " " in cleaned else cleaned
        clauses.append(f"(title:{value} OR abstract:{value})")
    return f" {operator} ".join(clauses)


def _identifier(item: dict[str, Any], field: str) -> str:
    """An identifier field as text. CORE sends its own `id` as a number (`4957874`) and PubMed's
    as a string, and `text_field` reads only strings: a work whose only identifier was numeric had
    none, and was dropped -- which took two thirds of a live Arabic page until this was measured."""
    value = item.get(field)
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    return value.strip() if isinstance(value, str) else ""


def _identity(item: dict[str, Any]) -> CredibilitySignals:
    core_id = _identifier(item, "id")
    external: dict[str, str] = {}
    if core_id:
        external["core"] = core_id
    for scheme, field in (("arxiv", "arxivId"), ("pmid", "pubmedId"), ("mag", "magId")):
        value = _identifier(item, field)
        if value:
            external[scheme] = value
    count = int_field(item, "citationCount")
    return CredibilitySignals(
        doi=normalise_doi(text_field(item, "doi")),
        external_ids=external,
        # 0 is CORE's "not counted", not a measurement. See the module docstring.
        citation_count=count if count else None,
        year=int_field(item, "yearPublished"),
    )


def _as_candidate(item: object, *, language: str) -> ExternalCandidate | None:
    if not isinstance(item, dict):
        return None
    abstract = clean_abstract(item.get("abstract"))
    if not abstract:
        return None
    signals = _identity(item)
    canonical = signals.key
    if canonical is None:
        return None
    declared = item.get("language")
    declared_code = text_field(declared, "code") if isinstance(declared, dict) else ""
    return ExternalCandidate(
        canonical_id=canonical,
        title=text_field(item, "title") or canonical,
        text=abstract,
        # The declared language where CORE gave one, which it mostly does not; carried so the rung
        # can resolve it against the text and never trusted here (§10.7.1).
        language=declared_code or language,
        kind=DocumentKind.PAPER,
        url=_locator(item, signals),
        signals=signals,
        external_ids=dict(signals.external_ids),
    )


def _locator(item: dict[str, Any], signals: CredibilitySignals) -> str:
    if signals.doi:
        return f"https://doi.org/{signals.doi}"
    core_id = signals.external_ids.get("core")
    if core_id:
        return f"https://core.ac.uk/works/{core_id}"
    return text_field(item, "downloadUrl")


def _distinct(candidates: Any) -> tuple[ExternalCandidate, ...]:
    """`candidates` with repeated works removed, in rank order.

    Two records are one work when their normalised titles and years match; the first, which is
    the higher-ranked, is kept. A record with the same DOI as an earlier one is the same work
    whatever its title says.
    """
    kept: list[ExternalCandidate] = []
    seen_titles: set[tuple[str, int | None]] = set()
    seen_ids: set[str] = set()
    for candidate in candidates:
        year = candidate.signals.year if candidate.signals is not None else None
        title_key = (normalise(candidate.title).casefold(), year)
        if candidate.canonical_id in seen_ids or title_key in seen_titles:
            continue
        seen_ids.add(candidate.canonical_id)
        seen_titles.add(title_key)
        kept.append(candidate)
    return tuple(kept)


__all__ = ["NAME", "WORKS_ENDPOINT", "CoreProvider"]
