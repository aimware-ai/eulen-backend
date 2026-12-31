"""§10.7's academic source stack, one module per API (§10.7, §10.7.1, §10.7.2, §10.8).

**Free and open-access only for MVP** (§10.7). PubMed/PMC's open-access subset, arXiv,
Springer Nature's free tier, Crossref, DOAJ and OpenAlex — all usable today with no
licensing negotiation.

- **`openalex`** — OpenAlex. **Metered since February 2026**: a key is mandatory for
  production, $1/day is free, and search is billed at $1 per 1,000 calls (§10.7.2).
- **`doaj`** — the Directory of Open Access Journals. Free, **no API key**, 2 requests per
  second with a burst of five.
- **`crossref`** — Crossref, including Retraction Watch. Free; polite pool via a contact
  address.
- **`pubmed`** — PubMed / PMC's open-access subset. Free; a key raises the rate limit.
- **`arxiv`** — arXiv. Free, Atom XML.
- **`springer`** — Springer Nature's free tier. Keyed.

**Two exclusions travel with this package and neither is a deferral.**

- **JSTOR is excluded outright** (§10.7). Its terms explicitly prohibit using its data "to
  build, train, fine-tune, or otherwise enhance the output of any LLM" — a hard legal
  blocker, not a cost question. There is no JSTOR module and there is no configuration that
  would produce one.
- **Semantic Scholar is unavailable-until-confirmed** (§10.7). It has stated it is not
  currently approving new third-party API keys, so **no ranking signal may hard-depend on
  it**. There is no module, and nothing in `credibility.py` reads a field only it supplies.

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

**No provider's language label is trusted, and none is needed to be right** (§10.7.1). `openalex`
and `doaj` both expose an Arabic filter and both flags are demonstrably noisy, and `pubmed`,
`arxiv`, `crossref` and `springer` publish none on most records, so a candidate's `language` from a
provider is a claim, not a fact. `language.LanguageResolver` is applied by the rung to every
paper it writes and labels it with the language its own text is written in; nothing is dropped for
being in a different language from the question.
"""

from __future__ import annotations

import html
import logging
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any, Final, Protocol, runtime_checkable

import httpx2

from eulen.knowledge.external.credibility import CredibilitySignals
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.plans import ProviderPlan
from eulen.knowledge.external.query import QueryPlan, Rung
from eulen.knowledge.models import DocumentKind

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
    lets the rung treat six very different APIs as a list.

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
        self,
        plan: QueryPlan,
        *,
        policy: ProviderPlan,
        language: str,
        limit: int,
        timeout: float,
    ) -> tuple[ExternalCandidate | CredibilitySignals, ...]: ...

    """This provider's strongest question, given the rung's analysis and its own instructions.

    **Signals by themselves are a retracted work it has no text of**: nothing to rank or cite, and
    what keeps another source's copy of the paper out of the answer (§32.40).

    **A `QueryPlan` rather than a string, because the providers no longer want the same string.**
    Passing the student's sentence was the defect: OpenAlex reads `search` as a Boolean
    expression, DOAJ reads its path segment as an Elasticsearch `query_string`, arXiv reads
    `search_query` as a fielded Boolean, and Crossref scores `query.bibliographic` as free text
    with no operator syntax at all. One string cannot be right for all four, and the previous
    design made it wrong for every one of them.

    **Which rungs to walk is `policy`'s decision, not the provider's.** `plans.ProviderPlan`
    carries the rung names, the call budget, the language to ask in and the weight; a provider
    renders those rungs into its own syntax and stops when one answers. That split is what keeps
    provider-specific query strategy from becoming provider-specific *budget* policy, which is a
    rung-level concern.
    """


class ProviderError(RuntimeError):
    """A provider call failed. Carries no response body.

    Deliberately thin: §21.1 requires every tool exception scrubbed before its text can reach
    the model or a log, and the cheapest way to honour that at the source is not to put a
    provider's response into an exception message in the first place.

    `status` is the HTTP status the provider answered with, and `None` where it did not answer.
    """

    def __init__(self, provider: str, detail: str, *, status: int | None = None) -> None:
        self.provider = provider
        self.status = status
        super().__init__(f"{provider} could not be reached: {detail}.")


class ProviderRejectedError(ProviderError):
    """A provider refused the account rather than the request — HTTP 401, 402 or 403.

    **Its own type because the remedy is different.** A revoked key, a spent balance or a
    lapsed contract fails *every* turn identically and for as long as nobody notices, so the
    pacing layer cools the vendor down on the first one rather than paying a live round trip
    per turn to be told the same thing. The turn that hits it still records `error`: the rung
    did ask, and the answer was no.
    """

    def __init__(self, provider: str, status: int) -> None:
        super().__init__(provider, f"HTTP {status} and the request was rejected", status=status)


class ProviderRateLimitedError(ProviderError):
    """A provider asked Eulen to slow down — HTTP 429, or a 5xx carrying `Retry-After`.

    **Carries the header rather than interpreting it.** The one parser for both permitted
    spellings is `services.backoff.retry_after_delay`, and the component that owns the pacing
    state is the one entitled to decide how long a vendor is left alone, so this type passes the
    raw value through and decides nothing.
    """

    def __init__(self, provider: str, *, status: int, retry_after: str | None) -> None:
        self.retry_after = retry_after
        super().__init__(provider, f"HTTP {status} and Eulen was asked to slow down", status=status)


RATE_LIMIT_STATUSES: Final[frozenset[int]] = frozenset({406, 429})
"""Statuses that mean "slow down" rather than "you may not" — see `raise_for_status`.

`403` is deliberately *not* here. It is genuinely ambiguous — it is what a revoked key produces,
and it is what a UA-based edge filter produces (C1, 2026-09-29: DOAJ answers any `User-Agent`
containing the substring `bot` with one) — and neither is something Eulen obeys by waiting.
Treating every `403` as a rate limit would remove the immediate cooldown that makes a revoked
credential cheap to notice, so `403` belongs on the rejection side: an identity or configuration
fact whose remedy is a fix, not a wait. The distinction is recorded here so the next reader does
not re-derive it.
"""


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

    **`406` is rate limiting too, and it was measured.** arXiv answered `406` with an empty body
    to every request shape, `User-Agent` and transport for several minutes, and then answered
    `200` again with nothing changed on this side. A `406` from an Atom API is not a
    content-negotiation failure Eulen could ever fix; it is the API declining to answer, and
    classifying it as a rejection would cool the vendor down while recording an authentication
    fault nobody could act on. DOAJ's `403` is *not* reclassified here even though it behaves the
    same way — see `RATE_LIMIT_STATUSES` for why, and `RATES`-style pacing for the real fix.

    Called before the body is parsed, so a rate-limit page or an HTML error document never
    reaches a JSON decoder and surfaces as a parse error that says nothing about what
    happened.
    """
    status = response.status_code
    if status < 400:
        return
    retry_after = response.headers.get("retry-after")
    if status in RATE_LIMIT_STATUSES:
        raise ProviderRateLimitedError(provider, status=status, retry_after=retry_after)
    if status in (401, 402, 403):
        raise ProviderRejectedError(provider, status)
    if status >= 500 and retry_after:
        raise ProviderRateLimitedError(provider, status=status, retry_after=retry_after)
    raise ProviderError(provider, f"HTTP {status}", status=status)


async def get_json(
    client: httpx2.AsyncClient,
    provider: str,
    url: str,
    *,
    params: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float,
    empty_when: Callable[[httpx2.Response], bool] | None = None,
) -> Any:
    """One JSON `GET` against a provider, with its failures typed rather than leaked.

    **The status is checked before the body is parsed**, so a rate-limit page or an HTML
    error document never reaches a JSON decoder and surfaces as a parse error that says
    nothing about what happened. The raised message names the provider and the status and
    carries no response text — see `ProviderError`.

    **`empty_when` is for a provider that says "nothing matched" with an error status.**
    Springer's open-access API does: a query with no hits is answered `404` with a body that says
    so, not `200` with an empty list. A response for which the predicate is true is returned as
    `None` — an empty answer, which is a measurement — instead of being raised as a failure, which
    is what it would otherwise be recorded as and counted against the vendor's health. The
    predicate must read the body as well as the status: a `404` for a wrong path is a failure.
    """
    try:
        response = await client.get(
            url, params=dict(params or {}), headers=dict(headers or {}), timeout=timeout
        )
    except Exception as error:
        raise ProviderError(provider, type(error).__name__) from error
    if empty_when is not None and response.status_code >= 400 and empty_when(response):
        return None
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


_BLOCK_ELEMENTS: Final = frozenset(
    {
        "abstract",
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "caption",
        "center",
        "dd",
        "disp-formula",
        "div",
        "dl",
        "dt",
        "figcaption",
        "figure",
        "fn",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "list",
        "list-item",
        "ol",
        "p",
        "pre",
        "sec",
        "section",
        "table",
        "title",
        "tr",
        "ul",
    }
)
"""Elements that end a paragraph: what `boundary.chunk_text` cuts a body on — JATS's and
HTML's, legacy ones included, because a repository's abstract field is whatever its form saved."""

_INLINE_ELEMENTS: Final = frozenset(
    {
        "a",
        "abbr",
        "b",
        "bdi",
        "bdo",
        "big",
        "bold",
        "cite",
        "code",
        "dfn",
        "em",
        "ext-link",
        "font",
        "i",
        "inline-formula",
        "italic",
        "kbd",
        "label",
        "mark",
        "monospace",
        "named-content",
        "q",
        "s",
        "samp",
        "sc",
        "small",
        "span",
        "strike",
        "strong",
        "styled-content",
        "sub",
        "sup",
        "td",
        "th",
        "tt",
        "u",
        "underline",
        "var",
        "xref",
    }
)
"""Elements that mark up words inside a sentence, and dissolve without a space."""

_TAG: Final = re.compile(r"<(/?)(?:([A-Za-z][\w.-]*):)?([A-Za-z][\w.-]*)(?:\s[^<>]*)?/?>")
"""One tag, with an optional namespace prefix (`jats:p`, `JATS1:p`, `mml:mi`)."""

PARAGRAPH_BREAK: Final = "\n\n"
"""What a block element becomes: the blank line `boundary.chunk_text` splits paragraphs on."""

_BLANK_LINE: Final = re.compile(r"\n\s*\n")


def _is_markup(match: re.Match[str]) -> bool:
    """Whether a tag-shaped span is an element rather than prose: any namespaced name, or one
    of the HTML and JATS elements providers are seen to emit. `<y>` in a sentence is neither."""
    prefix, name = match.group(2), match.group(3).lower()
    return prefix is not None or name in _BLOCK_ELEMENTS or name in _INLINE_ELEMENTS


ENCODING_LAYERS: Final = 3
"""The most layers of escaping `_paragraphs` will undo.

Crossref wraps some deposits' HTML, entity-escaped, inside its JATS — `<jats:p>&lt;p&gt;&lt;em
&gt;This study…` — so one pass leaves `<p><em>This study…`: 120 elements in the 2026-10-20
gold generation's passages. A known element that appears once an escape is undone is markup
encoded twice, not text an author wrote; the bound keeps a hostile record from looping."""


def _paragraphs(marked_up: str) -> str:
    """A marked-up abstract as the text it marks up, one paragraph per block.

    Tags first and entities after, layer by layer while a known element is still there
    (`ENCODING_LAYERS`); whitespace is then the markup's indentation rather than the
    author's, and each paragraph is collapsed to single spaces (`text.comparable` reads it
    that way regardless).
    """

    def replace(match: re.Match[str]) -> str:
        if not _is_markup(match):
            return match.group(0)
        return PARAGRAPH_BREAK if match.group(3).lower() in _BLOCK_ELEMENTS else ""

    text = marked_up
    for _ in range(ENCODING_LAYERS):
        text = _TAG.sub(replace, text)
        try:
            text = html.unescape(text)
        except ValueError:  # a character whose number is too long to convert: all stay as written
            break
        if not any(_is_markup(match) for match in _TAG.finditer(text)):
            break
    paragraphs = (" ".join(block.split()) for block in _BLANK_LINE.split(text))
    return PARAGRAPH_BREAK.join(paragraph for paragraph in paragraphs if paragraph)


def clean_abstract(value: object) -> str:
    """One provider's abstract field, as text Eulen will store and quote against.

    **Plain text is bounded by `MAX_ABSTRACT_CHARACTERS` and stripped, and nothing else** —
    no normalisation, no whitespace collapsing, no de-hyphenation. A comparison sign, a
    bracketed label or an escape an author typed is the provider's text.

    **Markup is converted to the text it marks up** (`_paragraphs`). Crossref returns JATS
    XML — `<jats:p>`, `<jats:italic>`, entities — and some repositories hand OpenAlex and
    DOAJ HTML; it was in 1,120 of the 1,132 passages the 2026-10-20 gold generation
    retrieved. Kept as it arrived it was tokens spent on tags in front of the model, the
    reranker and the language check, and a sentence carrying an inline element could never
    be quoted: the model writes `E. coli` and §10.12's literal check looks for it in
    `<jats:italic>E. coli</jats:italic>`. The guarantee is unaffected by converting, because
    what this returns is what is stored, shown to the model and verified against
    (`materialise`, `corpus.chunk_texts`) — the same bytes at every step, as before.
    """
    if not isinstance(value, str):
        return ""
    stripped = value.strip()
    if any(_is_markup(match) for match in _TAG.finditer(stripped)):
        stripped = _paragraphs(stripped)
    return stripped[:MAX_ABSTRACT_CHARACTERS]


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
        if isinstance(value, str) and value.strip().removeprefix("-").isdecimal():
            return int(value.strip())
    return None


def paper_candidate(
    signals: CredibilitySignals,
    *,
    title: str,
    abstract: str,
    language: str,
    url: str,
    registrant_preprint: bool | None = None,
) -> ExternalCandidate | None:
    """The candidate a registry-backed provider builds from one of its own records.

    **The eight providers differ in where a field is found, never in what they build.** Every
    one of them returns a `DocumentKind.PAPER` candidate whose canonical id is `signals.key`,
    whose quotable text is the abstract it just extracted, whose credibility fields are the
    `signals` it just derived, and whose title falls back to the canonical id when the record
    named nothing. Writing that once leaves each provider module doing only what is specific
    to its vendor's response shape.

    `None` when the record carried nothing to file it under: `signals.key` is `None` for a
    record with neither a DOI nor a provider id, and a candidate with no canonical id is a row
    nothing can cite, deduplicate or refresh.

    **`external_ids` comes from `signals`, not as its own argument, because it is the same
    fact twice** — a provider that supplied an id built its `signals` from that id. Crossref
    and Springer supply none, so their `signals` carry none and this yields
    `ExternalCandidate`'s own empty default.
    """
    canonical = signals.key
    if canonical is None:
        return None
    return ExternalCandidate(
        canonical_id=canonical,
        title=title or canonical,
        text=abstract,
        language=language,
        kind=DocumentKind.PAPER,
        url=url,
        signals=signals,
        external_ids=dict(signals.external_ids),
        registrant_preprint=registrant_preprint,
    )


def candidates_in(
    found: Iterable[ExternalCandidate | CredibilitySignals],
) -> tuple[ExternalCandidate, ...]:
    """What a search found that can be ranked and cited, without the works it only reported."""
    return tuple(each for each in found if isinstance(each, ExternalCandidate))


async def descend_rungs[Found: ExternalCandidate | CredibilitySignals](
    rungs: Sequence[Rung],
    *,
    timeout: float,
    consult: Callable[[Rung, float], Awaitable[tuple[Found, ...]]],
) -> tuple[Found, ...]:
    """Walk one provider's query rungs until one answers, on one shared deadline (§10.7).

    **This is not `retrieval.descend`.** That function walks §10.1.1's hierarchy of *source
    kinds*, each of which reaches a provider; this one walks the queries a single provider is
    asked, after `plans.select` has chosen it. The names differ because the ladders do.

    **The ladder is the stack's common shape, not a provider's choice**: ask the
    highest-precision question the analysis can build, and ask a wider one only if that found
    nothing. What one rung *is* — a fielded Boolean, a bare term set, a rendered expression —
    is the vendor's own business and is what `consult` does.

    **The deadline is shared, which is the part worth writing once.** `timeout` bounds the
    whole search rather than each request, so a slow first rung cannot buy the second a fresh
    budget; the second is offered only what the first left. A rung reached with nothing left
    is not asked at all, which is why this breaks instead of making a zero-second call.

    `consult` returns what its rung produced, and an empty result means *ask the next one* —
    the same outcome as a rung that had no query to send. So does one that holds no candidate and
    only reports a retraction, which is returned after whatever the next one found.
    """
    deadline = time.monotonic() + timeout
    reported: tuple[Found, ...] = ()
    for rung in rungs:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        found = await consult(rung, remaining)
        if candidates_in(found):
            return (*found, *reported)
        reported += found
    return reported


__all__ = [
    "MAX_ABSTRACT_CHARACTERS",
    "AcademicProvider",
    "ProviderError",
    "ProviderRateLimitedError",
    "ProviderRejectedError",
    "candidates_in",
    "clean_abstract",
    "descend_rungs",
    "get_json",
    "get_text",
    "int_field",
    "paper_candidate",
    "parse_xml",
    "raise_for_status",
    "text_field",
]
