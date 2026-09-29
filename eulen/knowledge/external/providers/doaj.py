"""DOAJ: the positive legitimacy signal, and the second Arabic surface (§10.7, §10.7.1).

**Two distinct jobs in one API, and conflating them would break both.**

1. **A search source.** `bibjson.journal.language:ar` on the articles endpoint returns
   **238,909 articles**, verified by live call on 2026-09-29 (was 227,968 on 2026-08-21; the
   index has grown) — the second of the two free Arabic surfaces §10.7.1 found.
2. **The credibility stack's only positive legitimacy signal** (§10.7). DOAJ vets a journal's
   editorial process, licensing and transparency before listing it, which makes membership
   the one signal in this stack that rests on somebody having actually looked. Everything
   else Eulen has is either exclusionary (retraction) or a popularity proxy (citations).

**Free, no API key, 2 requests/second with a burst of five** (§10.7.1, verified 2026-08-21).

**Eulen paces this call, through `pacing.py`'s DOAJ row rather than through anything here.**
That row quotes the same published figure — two requests per second, burst five — and the
academic rung reserves against it before `DoajProvider.search` is entered (`academic.py`), so
the two requests one query can make draw on one budget shared across replicas. `throttle.py`'s
per-host limiter is a different control over a different object: it paces the *pages*
`FetchLadder` reads. (An earlier version of this paragraph said the API call left the shared
`httpx2` client unpaced and that only call volume held Eulen under the limit. That predates
§32.73's pacer and stopped being true when it landed; measuring C1's rate behaviour on
2026-09-29 confirmed the pacer is the guard — bypassing it produces a transient `502`, which the
pace avoids provoking.)

**The one refusal that looked permanent was this repository's own `User-Agent`** (C1, measured
2026-09-29). DOAJ's edge answers a plain `403` to any UA containing the case-insensitive
substring `bot`, which is an identity problem with an identity fix, not a block and not a rate
limit. The identity Eulen sends no longer carries the substring (`config.fetch_user_agent`), and
both languages retrieve again — verified live, five groundable candidates per language.

**Its article-level language filter is the *journal's* declared language, not the
article's** (§10.7.1). The journal-level signal is reliable; the article-level one is a
proxy, and the first article sampled from an Arabic-designated journal during verification
was written in Indonesian. So this module asks with the filter and never trusts it —
`language.LanguageVerifier` checks each candidate against its own title and abstract before
it can ground anything, exactly as it does for OpenAlex.

**A DOAJ hit sets `in_doaj=True`; a miss sets nothing.** Not `False` — §32.44's honesty
applied to a credibility signal. A paper absent from a DOAJ result set may simply not have
matched the query, and recording that as "not in DOAJ" would manufacture a negative from a
non-observation and quietly rank a legitimate journal down.
"""

from __future__ import annotations

import time
from typing import Any, Final
from urllib.parse import quote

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
from eulen.knowledge.external.query import QueryPlan
from eulen.knowledge.models import DocumentKind

NAME: Final = "doaj"
ARTICLES_ENDPOINT: Final = "https://doaj.org/api/search/articles"

PAGE_SIZE_MAXIMUM: Final = 100
"""DOAJ's documented `pageSize` ceiling — "the page size limit is 100"."""

RATE_PER_SECOND: Final = 2.0
"""DOAJ's documented rate limit, quoted from its API FAQ.

"a rate limit of two requests per second on all API routes", with bursts of "up to five requests
per user ... queued by the system". Kept here as the vendor fact this module is about; the
*enforcement* is `pacing.py`'s DOAJ row, which the academic rung consults before it calls this
provider.

**The `403`s this module's verification first met were not this limit** (C1, measured
2026-09-29). They were DOAJ's edge rejecting any `User-Agent` containing the substring `bot`,
which is a different mechanism with a different remedy — and, deliberately, not a rate-limit
signal: `raise_for_status` classifies `403` as a rejection. Overrunning the rate limit itself
was measured to produce a transient `502` that clears unaided, which is what the pacer exists to
avoid provoking.
"""


class DoajProvider:
    """DOAJ article search, free and key-less (§10.7.1).

    `available()` is unconditionally true, which is unusual in this package and is the point:
    DOAJ needs no key and no contract, so it is the one academic source that cannot become
    unavailable through configuration. It can still be *unreachable*, which the rung records
    as `error` — a different fact, kept apart (§10.11).
    """

    def __init__(self, client: httpx2.AsyncClient) -> None:
        self._client = client

    @property
    def name(self) -> str:
        return NAME

    def available(self) -> bool:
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
        """One DOAJ article search, walking the plan's ladder until a rung answers.

        **The shipping shape returned nothing, in both languages.** DOAJ's query rides in the
        path and is an Elasticsearch `query_string`, so a student's sentence arrived as a Lucene
        expression. Measured: the sentence
        `ما الفرق بين داء السكري من النوع الأول والنوع الثاني` appended with
        `AND bibjson.journal.language:ar` returned `x-total-count: 0`, and so did the English
        sentence `how does the loop of henle concentrate urine` — while a fielded Boolean over
        the same Arabic words returned 186. Measured live; the committed record of these figures
        is `FREE_STACK_RETRIEVAL_FINAL_REPORT.md` §1 as first committed, in `d8c7e0a`. (Every
        DOAJ row of `eval/papers/free-stack-probes.json` is a `403` for a different reason — the
        probe's `User-Agent` carried the substring `bot`, which DOAJ's edge rejects. See C1.)

        **Every operator is written explicitly.** DOAJ's documentation does not state the default
        query operator — the sentence describing it is commented out of the live page — so a
        query that relies on a default is a query whose meaning is undocumented. Fields are named
        (`title`, `abstract`) rather than left to a full-text default for the same reason.

        **The journal-language filter is gone.** It was appended with `AND` to every Arabic query,
        and it is the *journal's* declared language rather than the article's — this module's own
        docstring records the first article sampled from an Arabic-designated journal being
        written in Indonesian. It also halved the candidate set (100 against 186, measured live
        before DOAJ's block; no committed record of that pair exists beyond this sentence), and
        `language.LanguageVerifier` checks each candidate's own title and abstract afterwards,
        which is the check that actually establishes the article's language.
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
                _expression(members, rung.operator),
                language=language,
                limit=limit,
                timeout=remaining,
            )
            if candidates:
                return candidates
        return ()

    async def _rung(
        self, expression: str, *, language: str, limit: int, timeout: float
    ) -> tuple[ExternalCandidate, ...]:
        """One rung, as one request.

        The query goes in the **path**, which is DOAJ's own API shape rather than a choice, so it
        is percent-encoded with `safe=""` — a query containing a slash or a colon would otherwise
        change which endpoint is addressed rather than what is searched for.
        """
        payload = await get_json(
            self._client,
            NAME,
            f"{ARTICLES_ENDPOINT}/{quote(expression, safe='')}",
            params={"pageSize": max(1, min(limit, PAGE_SIZE_MAXIMUM))},
            timeout=timeout,
        )
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            raise ProviderError(NAME, "the response carried no results array")
        return tuple(
            candidate
            for item in results
            if (candidate := _as_candidate(item, language=language)) is not None
        )


def _expression(members: tuple[str, ...], operator: str) -> str:
    """The members as a fielded Elasticsearch expression over `title` and `abstract`.

    **The conjunction has to be written per field, not across them.** `title:(a AND b)` asks for a
    title containing both, and `(title:(a) OR abstract:(b))` asks for a *titled* `a` or an
    abstracted `b` — neither is "a work about both", which is what the strict rung means. The
    conjunction is therefore `(title:(a) OR abstract:(a)) AND (title:(b) OR abstract:(b))`, one
    clause per member. A disjunction needs no such treatment: `title:(a OR b) OR abstract:(a OR b)`
    is already the union, because OR distributes.

    Fields are named rather than left to DOAJ's full-text default, and every operator is written
    out: the documented default operator is commented out of DOAJ's live page, so a query relying
    on it relies on something the vendor no longer states.

    Members arrive from `query.normalise`, which has already removed punctuation and reserved
    characters, so nothing here needs escaping — which matters, because DOAJ documents wildcard,
    regex, fuzzy and proximity syntax as disabled and a stray `:` or `/` would otherwise be read
    as syntax rather than as text.
    """
    if operator == "OR":
        joined = " OR ".join(f'"{member}"' if " " in member else member for member in members)
        return f"(title:({joined}) OR abstract:({joined}))"
    clauses = [
        f'(title:("{member}") OR abstract:("{member}"))'
        if " " in member
        else f"(title:({member}) OR abstract:({member}))"
        for member in members
    ]
    return " AND ".join(clauses)


def _identifiers(bibjson: dict[str, Any]) -> tuple[str | None, dict[str, str]]:
    """The DOI and every other identifier a DOAJ record carries.

    DOAJ nests identifiers as a list of `{type, id}` objects rather than as named fields, so
    they are read by type. `pissn` and `eissn` are deliberately not collected: they identify
    the *journal*, not the article, and storing a journal identifier in a work's
    `external_ids` would make two articles from one journal look like one work.
    """
    doi: str | None = None
    external: dict[str, str] = {}
    for entry in bibjson.get("identifier") or ():
        if not isinstance(entry, dict):
            continue
        kind = text_field(entry, "type").casefold()
        value = text_field(entry, "id")
        if not value:
            continue
        if kind == "doi":
            doi = normalise_doi(value)
        elif kind in ("pmid", "pmcid"):
            external[kind] = value
    return doi, external


def _as_candidate(item: object, *, language: str) -> ExternalCandidate | None:
    if not isinstance(item, dict):
        return None
    bibjson = item.get("bibjson")
    if not isinstance(bibjson, dict):
        return None
    abstract = clean_abstract(bibjson.get("abstract"))
    if not abstract:
        return None

    doi, external = _identifiers(bibjson)
    doaj_id = text_field(item, "id")
    if doaj_id:
        external["doaj"] = doaj_id
    signals = CredibilitySignals(
        doi=doi,
        external_ids=external,
        # The whole reason DOAJ is in the credibility stack: a hit here is a vetted journal.
        # A miss records nothing — see this module's docstring.
        in_doaj=True,
        year=int_field(bibjson, "year"),
    )
    canonical = signals.key
    if canonical is None:
        return None

    journal = bibjson.get("journal")
    declared = ""
    if isinstance(journal, dict):
        languages = journal.get("language")
        if isinstance(languages, list) and languages:
            first = languages[0]
            declared = first.strip() if isinstance(first, str) else ""

    return ExternalCandidate(
        canonical_id=canonical,
        title=text_field(bibjson, "title") or canonical,
        text=abstract,
        # The journal's declared language — a proxy for the article's, which is exactly why
        # §10.7.1 makes local re-verification mandatory rather than optional.
        language=declared or language,
        kind=DocumentKind.PAPER,
        url=_link(bibjson) or (f"https://doi.org/{doi}" if doi else ""),
        signals=signals,
        external_ids=dict(external),
    )


def _link(bibjson: dict[str, Any]) -> str:
    for entry in bibjson.get("link") or ():
        if isinstance(entry, dict):
            url = text_field(entry, "url")
            if url:
                return url
    return ""


__all__ = ["ARTICLES_ENDPOINT", "NAME", "DoajProvider"]
