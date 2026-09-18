"""DOAJ: the positive legitimacy signal, and the second Arabic surface (§10.7, §10.7.1).

**Two distinct jobs in one API, and conflating them would break both.**

1. **A search source.** `bibjson.journal.language:ar` on the articles endpoint returns
   **227,968 articles**, verified by live call — the second of the two free Arabic surfaces
   §10.7.1 found.
2. **The credibility stack's only positive legitimacy signal** (§10.7). DOAJ vets a journal's
   editorial process, licensing and transparency before listing it, which makes membership
   the one signal in this stack that rests on somebody having actually looked. Everything
   else Eulen has is either exclusionary (retraction) or a popularity proxy (citations).

**Free, no API key, 2 requests/second with a burst of five** (§10.7.1, verified 2026-08-21).

**Eulen does not pace this call, and this module says so rather than implying otherwise.**
The easy reading — that §21.4's per-host throttle covers everything Eulen sends — is not what
the code does: that throttle lives inside `FetchLadder` and paces the *pages Eulen reads*,
while a provider API call leaves on the shared `httpx2` client unpaced. So the published rate
is DOAJ's to enforce, and a refusal arrives as a `ProviderError` that `academic.py` absorbs as
one failed provider rather than as a failed turn. What holds Eulen under the limit today is
call volume — the rung asks each provider once per grounded turn — and that is a property of
the workload rather than a guard. Recorded here because a later reader tuning concurrency
should know which of the two they are relying on. The alternative, a per-provider limiter,
needs a rate per vendor rather than one number for all seven, which is why it is a decision
rather than a line.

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

from typing import Any, Final
from urllib.parse import quote

import httpx2

from eulen.knowledge.external.credibility import CredibilitySignals, normalise_doi
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.providers import (
    ProviderError,
    clean_abstract,
    get_json,
    int_field,
    text_field,
)
from eulen.knowledge.models import DocumentKind
from eulen.knowledge.text import ARABIC_SUBTAG

NAME: Final = "doaj"
ARTICLES_ENDPOINT: Final = "https://doaj.org/api/search/articles"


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
        self, query: str, *, language: str, limit: int, timeout: float
    ) -> tuple[ExternalCandidate, ...]:
        """One DOAJ article search.

        The query goes in the **path**, which is DOAJ's own API shape rather than a choice,
        so it is percent-encoded with `safe=""` — a query containing a slash or a colon would
        otherwise change which endpoint is addressed rather than what is searched for.
        """
        terms = query.strip()
        if not terms:
            return ()
        subtag = language.strip().casefold().split("-")[0]
        if subtag == ARABIC_SUBTAG:
            terms = f"{terms} AND bibjson.journal.language:{ARABIC_SUBTAG}"

        payload = await get_json(
            self._client,
            NAME,
            f"{ARTICLES_ENDPOINT}/{quote(terms, safe='')}",
            params={"pageSize": max(1, min(limit, 100))},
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
