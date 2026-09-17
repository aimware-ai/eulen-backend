"""§10.7's academic source stack, one module per API (§10.7, §10.7.1, §10.7.2, §10.8).

**Free and open-access only for MVP** (§10.7). PubMed/PMC's open-access subset, arXiv,
Springer Nature's free tier, Crossref, DOAJ, OpenAlex and Elicit's own corpus — all usable
today with no licensing negotiation.

- **`openalex`** — OpenAlex. **Metered since February 2026**: a key is mandatory for
  production, $1/day is free, and search is billed at $1 per 1,000 calls (§10.7.2).
- **`doaj`** — the Directory of Open Access Journals. Free, **no API key**, 2 requests per
  second with a burst of five.
- **`crossref`** — Crossref, including Retraction Watch. Free; polite pool via a contact
  address.
- **`pubmed`** — PubMed / PMC's open-access subset. Free; a key raises the rate limit.
- **`arxiv`** — arXiv. Free, Atom XML.
- **`springer`** — Springer Nature's free tier. Keyed.
- **`elicit`** — Elicit, **raw-retrieval endpoints only** (§32.41). Commercial agreement
  still under negotiation (§0.5).

**Three exclusions travel with this package and none is a deferral.**

- **JSTOR is excluded outright** (§10.7). Its terms explicitly prohibit using its data "to
  build, train, fine-tune, or otherwise enhance the output of any LLM" — a hard legal
  blocker, not a cost question. There is no JSTOR module and there is no configuration that
  would produce one.
- **Semantic Scholar is unavailable-until-confirmed** (§10.7). It has stated it is not
  currently approving new third-party API keys, so **no ranking signal may hard-depend on
  it**. There is no module, and nothing in `credibility.py` reads a field only it supplies.
- **Elicit's synthesis endpoints are never called** (§32.41). `POST /sessions/reports` and
  the Research Agent have no raw-only mode, and using them would put an un-inspectable,
  un-attributable narrative layer inside a product whose entire trust architecture is
  per-claim verifiable grounding.

**Every provider degrades to nothing rather than raising into a turn.** §10.11's states are
fallback triggers, not terminal conditions: a provider that is unconfigured, rate-limited or
down contributes no candidates and the rung above it records why. The rung, not the
provider, decides what that means for the descent.

**A timeout, a rejected credential and a rate limit are three different facts**, so they leave
this package as three different exceptions — `ProviderError`, `ProviderRejectedError` and
`ProviderRateLimitedError` — and `pacing.ProviderPacer` is what turns the last two into a
cooldown and a skip rather than another live round trip on the next turn. Collapsing them into
one `ProviderError` was how a revoked key could cost a request per turn indefinitely and a
`429` could be re-hit at full rate until a vendor escalated.

**Both Arabic surfaces are re-verified locally before they can ground anything**
(§10.7.1). `openalex` and `doaj` both expose an Arabic filter and both flags are
demonstrably noisy; `language.LanguageVerifier` is applied by the rung to every candidate a
language-scoped query returned, and a candidate that fails its own check is dropped from the
Arabic result set rather than surfaced.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Final, Protocol, runtime_checkable

import httpx2

from eulen.knowledge.external.materialise import ExternalCandidate

logger = logging.getLogger(__name__)

MAX_ABSTRACT_CHARACTERS: Final = 20_000
"""The longest abstract this package will carry from any provider.

A bound on what a third party can put into Eulen's corpus in one record. Twenty thousand
characters is several times the longest structured abstract in practice and far below a
payload; §21.3 treats provider responses as untrusted content exactly as it treats a scraped
page, and a field with no bound is a field somebody can fill.
"""


@runtime_checkable
class AcademicProvider(Protocol):
    """One API in §10.7's stack, as the academic rung sees it.

    Narrow on purpose. A provider is asked one question — *what have you got for this query,
    in this language, within this many results* — and everything else about it (its auth
    scheme, its rate limit, whether it costs money per call) is its own concern. That is what
    lets the rung treat seven very different APIs as a list.

    **A provider never raises to report unavailability**, for the reason `sources.Source`
    does not: §10.11's states are fallback triggers and an exception is a terminal condition
    by construction. Returning no candidates is how a provider says it had nothing; the rung
    catches genuine bugs and records them.
    """

    @property
    def name(self) -> str: ...

    def available(self) -> bool:
        """Whether this deployment can call this provider at all.

        Where an unsigned contract and an unset key live (§0.5, §32.44). A provider that
        becomes available when a key is set is a configuration change, and one that lapses
        is the same change backwards.
        """
        ...

    async def search(
        self, query: str, *, language: str, limit: int, timeout: float
    ) -> tuple[ExternalCandidate, ...]: ...


class ProviderError(RuntimeError):
    """A provider call failed. Carries no response body.

    Deliberately thin: §21.1 requires every tool exception scrubbed before its text can reach
    the model or a log, and the cheapest way to honour that at the source is not to put a
    provider's response into an exception message in the first place. `scrub.scrub_exception`
    is the belt; this is the braces.
    """

    def __init__(self, provider: str, detail: str) -> None:
        self.provider = provider
        super().__init__(f"{provider} could not be reached: {detail}.")


class ProviderRejectedError(ProviderError):
    """A provider refused the request on identity or permission grounds — HTTP 401 or 403.

    **Its own type because the remedy is different.** A revoked key, an unapproved plan or a
    lapsed contract fails *every* turn identically and for as long as nobody notices, so the
    pacing layer cools the vendor down on the first one rather than paying a live round trip
    per turn to be told the same thing. The turn that hits it still records `error`: the rung
    did ask, and the answer was no.
    """

    def __init__(self, provider: str, status: int) -> None:
        self.status = status
        super().__init__(provider, f"HTTP {status} and the request was rejected")


class ProviderRateLimitedError(ProviderError):
    """A provider asked Eulen to slow down — HTTP 429, or a 5xx carrying `Retry-After`.

    **Carries the header rather than interpreting it.** The one parser for both permitted
    spellings is `throttle.retry_after_delay`, and the component that owns the pacing state is
    the one entitled to decide how long a vendor is left alone, so this type passes the raw
    value through and decides nothing.
    """

    def __init__(self, provider: str, *, status: int, retry_after: str | None) -> None:
        self.status = status
        self.retry_after = retry_after
        super().__init__(provider, f"HTTP {status} and Eulen was asked to slow down")


def raise_for_status(provider: str, response: httpx2.Response) -> None:
    """Turn a provider's error status into the type that says what to do about it.

    Three outcomes rather than one, because they have three different remedies.
    `ProviderRejected` is a configuration fault and cools the vendor down immediately.
    `ProviderRateLimited` is an instruction Eulen obeys, with the header passed through
    untouched. Anything else is an ordinary failure that has to repeat before it changes
    anything about the pacing state.

    **A 5xx carrying `Retry-After` counts as rate limiting.** RFC 9110 permits the header on
    any response and names 503 explicitly, and a vendor asking to be left alone should not
    have to choose one particular status to be understood.

    Called before the body is parsed, so a rate-limit page or an HTML error document never
    reaches a JSON decoder and surfaces as a parse error that says nothing about what
    happened.
    """
    status = response.status_code
    if status < 400:
        return
    if status in (401, 403):
        raise ProviderRejectedError(provider, status)
    retry_after = response.headers.get("retry-after")
    if status == 429 or (status >= 500 and retry_after):
        raise ProviderRateLimitedError(provider, status=status, retry_after=retry_after)
    raise ProviderError(provider, f"HTTP {status}")


async def get_json(
    client: httpx2.AsyncClient,
    provider: str,
    url: str,
    *,
    params: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float,
) -> Any:
    """One JSON `GET` against a provider, with its failures typed rather than leaked.

    **The status is checked before the body is parsed**, so a rate-limit page or an HTML
    error document never reaches a JSON decoder and surfaces as a parse error that says
    nothing about what happened. The raised message names the provider and the status and
    carries no response text — see `ProviderError`.
    """
    try:
        response = await client.get(
            url, params=dict(params or {}), headers=dict(headers or {}), timeout=timeout
        )
    except Exception as error:
        raise ProviderError(provider, type(error).__name__) from error
    raise_for_status(provider, response)
    try:
        return response.json()
    except Exception as error:
        raise ProviderError(provider, "the response was not JSON") from error


async def post_json(
    client: httpx2.AsyncClient,
    provider: str,
    url: str,
    *,
    body: Mapping[str, Any],
    headers: Mapping[str, str] | None = None,
    timeout: float,
) -> Any:
    """One JSON `POST`. The same discipline as `get_json`; Elicit's endpoints are POSTs."""
    try:
        response = await client.post(
            url, json=dict(body), headers=dict(headers or {}), timeout=timeout
        )
    except Exception as error:
        raise ProviderError(provider, type(error).__name__) from error
    raise_for_status(provider, response)
    try:
        return response.json()
    except Exception as error:
        raise ProviderError(provider, "the response was not JSON") from error


async def get_text(
    client: httpx2.AsyncClient,
    provider: str,
    url: str,
    *,
    params: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float,
) -> str:
    """One `GET` returning text. arXiv answers in Atom XML, not JSON."""
    try:
        response = await client.get(
            url, params=dict(params or {}), headers=dict(headers or {}), timeout=timeout
        )
    except Exception as error:
        raise ProviderError(provider, type(error).__name__) from error
    raise_for_status(provider, response)
    return response.text


def parse_xml(provider: str, document: str) -> Any:
    """One provider's XML response, parsed with entity expansion switched off.

    **`lxml` with an explicitly hardened parser rather than `xml.etree.ElementTree`, and
    that was settled by measurement rather than by preference.** A billion-laughs document —
    four levels of nested entity definitions, a few lines long — expands to 30,000 characters
    under `ElementTree` on this runtime, and each further level multiplies it tenfold. Two of
    §10.7's sources answer in XML (PMC's `efetch`, arXiv's Atom), and §21.3's posture is that
    externally fetched content is untrusted **including from a known endpoint** — a public
    service is exactly what a network attacker or a compromised upstream would impersonate.
    "It comes from NCBI" is not a parser configuration.

    Every option here closes a specific attack rather than being defensive noise:
    `resolve_entities=False` stops the expansion above, `no_network=True` and `load_dtd=False`
    stop the parser fetching a remote DTD, and `huge_tree=False` keeps libxml2's own depth and
    size limits in force.

    `lxml` rather than adding `defusedxml`: it is already a declared direct dependency for
    §21.4's sanitiser, so this is one hardened parser in the codebase rather than two XML
    stacks with two configurations that can drift apart.
    """
    from lxml import etree

    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        huge_tree=False,
        recover=False,
    )
    try:
        return etree.fromstring(document.encode("utf-8"), parser=parser)
    except Exception as error:
        raise ProviderError(provider, "the response was not valid XML") from error


def clean_abstract(value: object) -> str:
    """One provider's abstract field, as text Eulen will store and quote against.

    Bounded by `MAX_ABSTRACT_CHARACTERS` and stripped, and **nothing else** — no
    normalisation, no whitespace collapsing, no de-hyphenation. §10.12 verifies a quotation
    against exactly these bytes, so text tidied on the way in is text no quotation can be
    proved against, and the tidying would show up as a verification failure paid for out of
    Eulen's own pocket (§18.9 Group B).
    """
    if not isinstance(value, str):
        return ""
    return value.strip()[:MAX_ABSTRACT_CHARACTERS]


def text_field(payload: object, *names: str) -> str:
    """A string field under whichever of `names` a provider used.

    Providers disagree about spelling for the same concept — `abstract`, `abstractText`,
    `description`, `summary` — and several return different keys on different endpoints.
    Reading several names is cheaper and more honest than a per-endpoint mapping table that
    silently returns empty when a vendor renames a field.
    """
    for name in names:
        value = payload.get(name) if isinstance(payload, dict) else getattr(payload, name, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def int_field(payload: object, *names: str) -> int | None:
    """An integer field, or `None` where the provider did not supply one.

    `None` rather than zero, deliberately: an uncited paper and a paper nobody counted are
    different facts, and `credibility.adjustment` ranks them differently.
    """
    for name in names:
        value = payload.get(name) if isinstance(payload, dict) else getattr(payload, name, None)
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.strip().lstrip("-").isdigit():
            return int(value.strip())
    return None


__all__ = [
    "MAX_ABSTRACT_CHARACTERS",
    "AcademicProvider",
    "ProviderError",
    "ProviderRateLimitedError",
    "ProviderRejectedError",
    "clean_abstract",
    "get_json",
    "get_text",
    "int_field",
    "parse_xml",
    "post_json",
    "raise_for_status",
    "text_field",
]
