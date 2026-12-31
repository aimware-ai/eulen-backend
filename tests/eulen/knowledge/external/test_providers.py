"""§10.7's academic source stack, one provider at a time.

Exercised against `httpx2.MockTransport` rather than against the live services, following
`tests/eulen/security/test_turnstile.py`'s pattern: what these modules own is *how a
response shape becomes a candidate*, and a live call would test a third party's uptime
instead. The response fixtures are the real shapes each API documents — OpenAlex's inverted
abstract index, Crossref's `update-to` array, PMC's JATS XML, arXiv's Atom.

**Two exclusions are asserted as absences**, because §10.7 states them as decisions rather
than as defaults: there is no JSTOR module and no Elicit module — removed as a dependency and a
candidate by founder decision, 2026-09-18 (§10.8). Semantic Scholar was a third until a key was
issued (C4 close-out); what survives of that entry is the rule that no ranking signal depends on it.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx2
import pytest

from eulen.knowledge.external import plans, query
from eulen.knowledge.external.credibility import CredibilitySignals
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.providers import (
    AcademicProvider,
    ProviderError,
    ProviderRateLimitedError,
    ProviderRejectedError,
    get_json,
    parse_xml,
)
from eulen.knowledge.external.providers.arxiv import ArxivProvider
from eulen.knowledge.external.providers.crossref import CrossrefProvider
from eulen.knowledge.external.providers.doaj import DoajProvider
from eulen.knowledge.external.providers.openalex import OpenAlexProvider, reconstruct_abstract
from eulen.knowledge.external.providers.pubmed import PubMedProvider
from eulen.knowledge.external.providers.springer import SpringerProvider
from eulen.knowledge.models import DocumentKind

Handler = Callable[[httpx2.Request], httpx2.Response]


def client(handler: Handler) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))


def json_response(payload: object, *, status: int = 200) -> Handler:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, json=payload)

    return handler


def text_response(body: str, *, status: int = 200) -> Handler:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, text=body)

    return handler


def plan(text: str) -> query.QueryPlan:
    """One question analysed the way `academic.py` analyses it, for a provider to render."""
    return query.build(text)


def one_rung(
    provider: AcademicProvider, *, language: str = "en", rung: str = "strict"
) -> plans.ProviderPlan:
    """A policy that walks exactly one named rung, so a mock transport is called once.

    A provider stops at the first rung that answers, so a test asserting on the *request*
    rather than on the result has to bound the walk to a single rung.
    """
    return plans.ProviderPlan(provider.name, language, 1.0, (rung,), max_calls=1)


# ----------------------------------------------------------------------- OpenAlex ---


OPENALEX_WORK = {
    "id": "https://openalex.org/W2741809807",
    "doi": "https://doi.org/10.7717/peerj.4375",
    "display_name": "The state of OA",
    "language": "en",
    "publication_year": 2018,
    "cited_by_count": 934,
    "is_retracted": False,
    "ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/29456894"},
    "abstract_inverted_index": {
        "Despite": [0],
        "growing": [1],
        "interest": [2],
        "in": [3],
        "open": [4],
        "access": [5],
        "to": [6],
        "scholarly": [7],
        "literature": [8],
        "there": [9],
        "is": [10],
        "no": [11],
        "clear": [12],
        "estimate": [13],
        "of": [14],
        "its": [15],
        "prevalence": [16],
    },
}


def test_an_inverted_abstract_index_reconstructs_in_order() -> None:
    """OpenAlex publishes a token-to-positions map rather than prose, for its own licensing
    reasons.

    Reconstruction has to be exact: §10.12 verifies quotations against these bytes, so a
    reconstruction that guessed at spacing would produce text no quotation could match.
    """
    text = reconstruct_abstract(OPENALEX_WORK["abstract_inverted_index"])

    assert text.startswith("Despite growing interest in open access")
    assert text.endswith("prevalence")


def test_a_missing_position_is_skipped_rather_than_padded() -> None:
    """A gap means OpenAlex did not publish that token.

    Inventing a placeholder would put a word in an abstract its authors did not write, into a
    corpus whose whole point is that a quotation can be verified against it.
    """
    assert reconstruct_abstract({"alpha": [0], "gamma": [2]}) == "alpha gamma"
    assert reconstruct_abstract({}) == ""
    assert reconstruct_abstract(None) == ""


async def test_openalex_requires_a_key() -> None:
    """**A key is mandatory for production use** (§10.7.2).

    An unkeyed deployment reports unavailable rather than falling back to the keyless call
    that misled the earlier draft — a rung quietly using an unsupported route would work
    until it did not, at the moment volume made it matter.
    """
    provider = OpenAlexProvider(client(json_response({})), api_key=None, mailto=None)

    assert not provider.available()
    assert (
        await provider.search(
            plan("mitosis"), policy=one_rung(provider), language="en", limit=5, timeout=1.0
        )
        == ()
    )


async def test_openalex_maps_a_work_and_counts_the_billed_search() -> None:
    """§10.7.2 bills search at $1 per 1,000 calls, and §33.1 item 9 settles the
    metered-versus-snapshot question on measured volume — so the count has to be real."""
    provider = OpenAlexProvider(
        client(json_response({"results": [OPENALEX_WORK]})), api_key="k", mailto="a@b.test"
    )

    candidates = await provider.search(
        plan("open access"), policy=one_rung(provider), language="en", limit=5, timeout=1.0
    )

    assert provider.searches == 1
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.canonical_id == "doi:10.7717/peerj.4375"
    assert candidate.kind is DocumentKind.PAPER
    assert candidate.signals is not None
    assert candidate.signals.citation_count == 934
    assert candidate.signals.year == 2018
    assert candidate.signals.external_ids["openalex"] == "W2741809807"


async def test_an_arabic_query_asks_openalex_for_arabic() -> None:
    """The filter is the only way to reach the Arabic corpus at all (§10.7.1) — and the
    result is re-verified locally afterwards, because the filter's own flag is unreliable.

    It rides on the **narrow** rungs only. `strict` and `relaxed` narrow to the Arabic
    corpus, because a page fixed in size that is mostly the right language is the difference
    between ten usable candidates and four.
    """
    seen: list[dict[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(dict(request.url.params))
        return httpx2.Response(200, json={"results": []})

    provider = OpenAlexProvider(client(handler), api_key="k", mailto=None)
    for rung in ("strict", "relaxed"):
        await provider.search(
            plan("التعليم الإلكتروني"),
            policy=one_rung(provider, language="ar", rung=rung),
            language="ar",
            limit=5,
            timeout=1.0,
        )

    assert len(seen) == 2
    assert all("language:ar" in params["filter"] for params in seen)


async def test_the_broad_rung_does_not_ask_openalex_for_arabic() -> None:
    """A rung exists to buy reach, so the corpus-narrowing filter is dropped (§10.7.1).

    The `broad` rung is a disjunction, which is what reaches a corpus whose vocabulary does
    not overlap the student's. Adding `language:ar` to it would spend a billed search on a
    question narrowed to the very subset the rung is trying to escape.
    """
    seen: list[dict[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(dict(request.url.params))
        return httpx2.Response(200, json={"results": []})

    provider = OpenAlexProvider(client(handler), api_key="k", mailto=None)
    await provider.search(
        plan("التعليم الإلكتروني"),
        policy=one_rung(provider, language="ar", rung="broad"),
        language="ar",
        limit=5,
        timeout=1.0,
    )

    assert len(seen) == 1
    assert seen[0]["filter"] == "has_abstract:true"


async def test_the_openalex_query_is_a_boolean_expression_over_the_content_terms() -> None:
    """`search=` takes a Boolean expression, and the sentence was the defect it fixes.

    OpenAlex treats words not separated by an operator as a conjunction of *every* word —
    the function words included — so a full sentence matched nothing. The analysis keeps the
    quoted phrases and the content terms, joined by an explicit operator; the student's
    sentence is never what is searched for.
    """
    seen: list[dict[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(dict(request.url.params))
        return httpx2.Response(200, json={"results": []})

    provider = OpenAlexProvider(client(handler), api_key="k", mailto=None)
    question = "what is the difference between type 1 and type 2 diabetes mechanism"
    await provider.search(
        plan(question), policy=one_rung(provider), language="en", limit=5, timeout=1.0
    )

    sent = seen[0]["search"]
    assert '"type 1"' in sent
    assert '"type 2"' in sent
    assert " AND " in sent
    assert question not in sent


async def test_a_work_without_an_abstract_contributes_nothing() -> None:
    """A record with no quotable span grounds nothing — §10.8's rule applies here as much as
    to Elicit."""
    provider = OpenAlexProvider(
        client(json_response({"results": [{"id": "https://openalex.org/W1", "doi": "10.1/x"}]})),
        api_key="k",
        mailto=None,
    )

    assert (
        await provider.search(
            plan("mitosis"), policy=one_rung(provider), language="en", limit=5, timeout=1.0
        )
        == ()
    )


async def test_a_malformed_openalex_response_raises_rather_than_reporting_empty() -> None:
    """An unrecognised shape is a source that failed, and reporting it as `empty` would be
    the substitution §10.11 forbids."""
    provider = OpenAlexProvider(
        client(json_response({"unexpected": True})), api_key="k", mailto=None
    )

    with pytest.raises(ProviderError):
        await provider.search(
            plan("mitosis"), policy=one_rung(provider), language="en", limit=5, timeout=1.0
        )


async def test_an_http_error_names_the_provider_and_no_body() -> None:
    """§21.1's scrubbing is cheapest at the source: not putting the response into the
    exception in the first place."""
    provider = OpenAlexProvider(
        client(text_response("<html>secret key abc</html>", status=503)), api_key="k", mailto=None
    )

    with pytest.raises(ProviderError) as raised:
        await provider.search(
            plan("mitosis"), policy=one_rung(provider), language="en", limit=5, timeout=1.0
        )

    assert "openalex" in str(raised.value)
    assert "secret" not in str(raised.value)


# --------------------------------------------------------------------------- DOAJ ---


DOAJ_ARTICLE = {
    "id": "abc123",
    "bibjson": {
        "title": "أثر التعليم الإلكتروني",
        "abstract": "هدفت الدراسة إلى معرفة أثر التعليم الإلكتروني في الجامعات الأردنية.",
        "year": "2024",
        "identifier": [
            {"type": "doi", "id": "10.5555/ar.2024"},
            {"type": "eissn", "id": "1234-5678"},
        ],
        "journal": {"language": ["ar"]},
        "link": [{"url": "https://journal.example/article"}],
    },
}


async def test_doaj_needs_no_key_and_marks_membership() -> None:
    """§10.7.1 verified DOAJ as free with no API key, and §10.7 makes membership the stack's
    one positive legitimacy signal — the only one resting on somebody having actually
    looked."""
    provider = DoajProvider(client(json_response({"results": [DOAJ_ARTICLE]})))

    assert provider.available()
    candidates = await provider.search(
        plan("تعليم"),
        policy=one_rung(provider, language="ar"),
        language="ar",
        limit=5,
        timeout=1.0,
    )

    assert len(candidates) == 1
    assert candidates[0].signals is not None
    assert candidates[0].signals.in_doaj is True
    assert candidates[0].language == "ar"


async def test_a_journal_issn_is_not_stored_as_a_work_identifier() -> None:
    """`eissn` identifies the *journal*, not the article.

    Storing it in a work's `external_ids` would make two articles from one journal look like
    one work — which would merge their credibility records and their corpus documents.
    """
    provider = DoajProvider(client(json_response({"results": [DOAJ_ARTICLE]})))

    candidates = await provider.search(
        plan("تعليم"),
        policy=one_rung(provider, language="ar"),
        language="ar",
        limit=5,
        timeout=1.0,
    )

    assert candidates[0].signals is not None
    assert "eissn" not in candidates[0].signals.external_ids


async def test_the_doaj_query_is_percent_encoded_into_the_path() -> None:
    """DOAJ puts the query in the path, which is its API shape rather than a choice — so the
    rendered expression must change what is searched for, not which endpoint is addressed.

    The expression carries parentheses, field colons and spaces, and it is quoted with
    `safe=""`: a `(` or `:` left unencoded would be read as Elasticsearch structure rather
    than as the query.
    """
    seen: list[bytes] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        # `url.path` is decoded for display; `raw_path` is what actually goes on the wire,
        # which is the only form that can answer whether the encoding happened.
        seen.append(request.url.raw_path)
        return httpx2.Response(200, json={"results": []})

    provider = DoajProvider(client(handler))
    await provider.search(
        plan("type 1 diabetes"), policy=one_rung(provider), language="en", limit=5, timeout=1.0
    )

    assert b"/articles/%28title%3A" in seen[0]
    assert b"%20AND%20" in seen[0]


async def test_the_doaj_query_names_the_title_and_abstract_fields_with_an_operator() -> None:
    """Every operator and field is written out, because DOAJ no longer states a default.

    The sentence describing its default query operator is commented out of the live page, so
    a query relying on one relies on something the vendor does not document. Fields are named
    (`title`, `abstract`) for the same reason.
    """
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.path)
        return httpx2.Response(200, json={"results": []})

    provider = DoajProvider(client(handler))
    await provider.search(
        plan("type 1 diabetes"), policy=one_rung(provider), language="en", limit=5, timeout=1.0
    )

    assert "title:" in seen[0]
    assert "abstract:" in seen[0]
    assert " AND " in seen[0]


# ----------------------------------------------------------------------- Crossref ---


RETRACTION_NOTICE = {
    "DOI": "10.1000/notice.1",
    "update-to": [{"type": "retraction", "DOI": "10.1000/retracted.paper"}],
}


async def test_the_retraction_sweep_yields_the_retracted_paper_not_the_notice() -> None:
    """**The inversion that would look like it was working.**

    Crossref models a retraction as an *update* from the notice to the retracted work, so
    `filter=update-type:retraction` returns the notices. A sweep that recorded each item's own
    DOI would mark the announcements retracted and leave the retracted papers citable.
    """
    pages = iter(
        [
            {"message": {"items": [RETRACTION_NOTICE], "next-cursor": "c2"}},
            {"message": {"items": []}},
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=next(pages))

    provider = CrossrefProvider(client(handler), contact_email="a@b.test")

    first, cursor = await provider.retraction_page(cursor="*", since=None, timeout=1.0)
    assert first == ("10.1000/retracted.paper",)
    assert cursor == "c2"

    # The caller owns the walk (§32.73), so an empty page is the caller's stop condition
    # rather than something this method decides on its own.
    second, cursor = await provider.retraction_page(cursor=cursor, since=None, timeout=1.0)
    assert second == ()
    assert cursor is None


async def test_the_sweep_walks_by_cursor_and_stops_when_it_repeats() -> None:
    """Crossref's deep paging is cursor-based; an offset walk over a set that grows while it
    is read skips and repeats rows."""
    pages = iter(
        [
            {"message": {"items": [RETRACTION_NOTICE], "next-cursor": "same"}},
            {"message": {"items": [RETRACTION_NOTICE], "next-cursor": "same"}},
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=next(pages))

    provider = CrossrefProvider(client(handler), contact_email=None)

    first, cursor = await provider.retraction_page(cursor="*", since=None, timeout=1.0)
    assert first == ("10.1000/retracted.paper",)
    assert cursor == "same"

    # A cursor the vendor repeats ends the walk instead of looping for ever.
    second, cursor = await provider.retraction_page(cursor=cursor, since=None, timeout=1.0)
    assert second == ("10.1000/retracted.paper",)
    assert cursor is None


async def test_error_statuses_are_typed_by_what_they_mean() -> None:
    """**§32.73's classification, at the single place every provider call passes through.**

    A `429` is an instruction, a refused credential or balance is a configuration fault, and
    anything else is an ordinary failure. `pacing.ProviderPacer` treats the first two as signals
    and only counts the third towards a threshold, so collapsing them into one `ProviderError`
    here would silently undo that.
    """

    def handler(request: httpx2.Request) -> httpx2.Response:
        headers = {"retry-after": "30"} if request.url.params.get("retry") else {}
        return httpx2.Response(int(request.url.params["status"]), headers=headers, json={})

    async def ask(status: int, *, retry: bool = False) -> ProviderError:
        params: dict[str, str] = {"status": str(status)}
        if retry:
            params["retry"] = "1"
        with pytest.raises(ProviderError) as raised:
            await get_json(
                client(handler), "test", "https://api.test/works", params=params, timeout=1.0
            )
        return raised.value

    assert isinstance(await ask(429), ProviderRateLimitedError)
    # arXiv answers `406` as well as `429` when it wants to be left alone (measured, see
    # `raise_for_status`): it must stay a slow-down and never become a rejection.
    assert isinstance(await ask(406), ProviderRateLimitedError)
    assert isinstance(await ask(401), ProviderRejectedError)
    assert isinstance(await ask(402), ProviderRejectedError)
    assert isinstance(await ask(403), ProviderRejectedError)
    assert isinstance(await ask(503), ProviderError)
    assert not isinstance(await ask(503), ProviderRateLimitedError)

    # RFC 9110 permits `Retry-After` on 503, and a vendor asking to be left alone should not
    # have to choose one particular status to be understood.
    limited = await ask(503, retry=True)
    assert isinstance(limited, ProviderRateLimitedError)
    assert limited.retry_after == "30"

    # And the header is passed through untouched rather than interpreted here, because the
    # component that owns the pacing state is the one entitled to decide how long to wait.
    stated = await ask(429, retry=True)
    assert isinstance(stated, ProviderRateLimitedError)
    assert stated.retry_after == "30"


async def test_the_polite_pool_contact_is_sent_when_configured() -> None:
    """§21.4's honest identification, applied to an API. An unattributable client is the one
    that gets rate-limited into uselessness — which for this provider would cost Eulen the
    retraction feed §32.40 depends on."""
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(str(request.url))
        return httpx2.Response(200, json={"message": {"items": []}})

    provider = CrossrefProvider(client(handler), contact_email="ops@eulen.ai")
    await provider.search(
        plan("mitosis"), policy=one_rung(provider), language="en", limit=5, timeout=1.0
    )

    assert "mailto=ops%40eulen.ai" in seen[0]


async def test_crossref_asks_the_bibliographic_query_and_not_the_bare_one() -> None:
    """`query=` searches every indexed field including the reference list, which makes it a
    fuzzy "anything vaguely like this": measured, a full Arabic question returned 8,618
    records of which three in ten carried an abstract, and three other Arabic questions of the
    same shape returned over 300,000 each. `query.bibliographic` is the documented field for a
    citation-like query and had a materially better keep rate.
    """
    seen: list[dict[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(dict(request.url.params))
        return httpx2.Response(200, json={"message": {"items": []}})

    provider = CrossrefProvider(client(handler), contact_email=None)
    await provider.search(
        plan("mitosis"), policy=one_rung(provider), language="en", limit=5, timeout=1.0
    )

    assert "query.bibliographic" in seen[0]
    assert "query" not in seen[0]


async def test_crossref_does_not_ask_for_a_select_the_route_rejects() -> None:
    """**A regression test for a provider that was dead in production.**

    `/works` publishes 59 selectable fields and `language` is not one of them, so asking
    for it made Crossref answer `400 select-not-available` to *every* search — the rung
    silently ran on three providers instead of four, and nothing said so. The valid
    selects are asserted positively too, so trimming the list later fails here rather than
    in production.
    """
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(str(request.url))
        return httpx2.Response(200, json={"message": {"items": []}})

    provider = CrossrefProvider(client(handler), contact_email=None)
    await provider.search(
        plan("mitosis"), policy=one_rung(provider), language="en", limit=5, timeout=1.0
    )

    selected = seen[0].split("select=")[1].split("&")[0]
    assert "language" not in selected
    assert selected == (
        "DOI%2Ctype%2Ctitle%2Cabstract%2Cissued%2Cis-referenced-by-count%2CURL%2Cupdated-by"
    )


async def test_crossref_reports_a_retraction_of_a_work_it_has_no_abstract_of() -> None:
    """The shape of 10.1016/s0140-6736(20)31180-6, read 2026-12-31. It is no candidate, and does
    not count as an answer: the next rung is still asked."""
    retracted = {"DOI": "10.1/Withdrawn", "updated-by": [{"type": "retraction"}]}
    sound = {"DOI": "10.1/sound", "title": ["Sound"], "abstract": "A real abstract."}
    pages = iter([[retracted, {"DOI": "10.1/bare"}], [sound]])

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"message": {"items": next(pages)}})

    provider = CrossrefProvider(client(handler), contact_email=None)
    found = await provider.search(
        plan("mitosis spindle checkpoint"),
        policy=plans.ProviderPlan(provider.name, "en", 1.0, ("strict", "broad"), max_calls=2),
        language="en",
        limit=5,
        timeout=1.0,
    )

    candidate, reported = found
    assert isinstance(candidate, ExternalCandidate) and candidate.title == "Sound"
    assert isinstance(reported, CredibilitySignals)
    assert (reported.doi, reported.retracted) == ("10.1/withdrawn", True)


async def test_crossref_falls_back_to_the_requested_language() -> None:
    """Dropping `language` from `select` must not silently mislabel a record: the record
    keeps whatever Crossref returns, and the requested language is the documented fallback
    for the ones that carry none."""
    payload = {
        "message": {
            "items": [
                {
                    "DOI": "10.1/x",
                    "title": ["A paper"],
                    "abstract": "<jats:p>A real abstract about mitosis.</jats:p>",
                    "URL": "https://example.test/x",
                }
            ]
        }
    }

    provider = CrossrefProvider(client(json_response(payload)), contact_email=None)
    found = await provider.search(
        plan("mitosis"),
        policy=one_rung(provider),
        language="ar",
        limit=5,
        timeout=1.0,
    )

    [candidate] = found
    assert isinstance(candidate, ExternalCandidate)
    assert candidate.language == "ar"


async def test_crossref_is_available_without_a_contact_address() -> None:
    """A contact address is politeness rather than authentication, and disabling the source
    on a missing configuration value would disable §32.40's exclusion — not a trade this
    module is entitled to make."""
    assert CrossrefProvider(client(json_response({})), contact_email=None).available()


# ------------------------------------------------------------------------- PubMed ---


PMC_XML = """<?xml version="1.0"?>
<pmc-articleset><article>
  <front><article-meta>
    <article-id pub-id-type="pmcid">PMC123456</article-id>
    <article-id pub-id-type="pmid">29456894</article-id>
    <article-id pub-id-type="doi">10.7717/peerj.4375</article-id>
    <title-group><article-title>Photosynthesis in
    <italic>Arabidopsis</italic></article-title></title-group>
    <pub-date><year>2019</year></pub-date>
    <abstract><p>Chloroplasts convert light into chemical energy via
    <italic>thylakoid</italic> membranes.</p></abstract>
  </article-meta></front>
</article></pmc-articleset>"""


async def test_pubmed_reads_identifiers_and_inline_markup() -> None:
    """PMC marks up abstracts with inline elements — italics for species names, `<sup>` for
    exponents — so reading only the first text node would truncate an abstract at its first
    italicised word."""
    responses = iter(
        [
            httpx2.Response(200, json={"esearchresult": {"idlist": ["123456"]}}),
            httpx2.Response(200, text=PMC_XML),
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        return next(responses)

    provider = PubMedProvider(client(handler), api_key=None)
    candidates = await provider.search(
        plan("photosynthesis"), policy=one_rung(provider), language="en", limit=5, timeout=1.0
    )

    assert len(candidates) == 1
    assert "Arabidopsis" in candidates[0].title
    assert "thylakoid" in candidates[0].text
    assert candidates[0].signals is not None
    assert candidates[0].signals.external_ids["pmcid"] == "123456"
    assert candidates[0].url == "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC123456/"


async def test_the_open_access_filter_is_applied_in_the_query() -> None:
    """§10.7 restricts this source to the subset whose licences permit reuse.

    Applied at the request rather than afterwards: a record Eulen must not store is one it
    should never have received.
    """
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(str(request.url))
        return httpx2.Response(200, json={"esearchresult": {"idlist": []}})

    provider = PubMedProvider(client(handler), api_key=None)
    await provider.search(
        plan("mitosis"), policy=one_rung(provider), language="en", limit=5, timeout=1.0
    )

    assert "open+access" in seen[0] or "open%20access" in seen[0]


async def test_pubmed_is_available_without_a_key() -> None:
    """A key raises NCBI's rate limit rather than granting access, so an unkeyed deployment
    is slower rather than blocked."""
    assert PubMedProvider(client(json_response({})), api_key=None).available()


async def test_pubmed_sends_tool_and_email_on_both_utilities() -> None:
    """`tool` and `email` are NCBI policy rather than options: the usage guidelines say the
    two "should be included in all E-utility requests", that the values must be *registered*
    with NCBI, and that a site posting above its rate may be blocked until they are.

    Neither was sent before, so every request this provider made was out of policy. Both the
    `esearch` and the `efetch` call have to carry them, and both are against `db=pmc`.
    """
    seen: list[dict[str, str]] = []
    responses = iter(
        [
            httpx2.Response(200, json={"esearchresult": {"idlist": ["29456894"]}}),
            httpx2.Response(200, text=PMC_XML),
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(dict(request.url.params))
        return next(responses)

    provider = PubMedProvider(client(handler), api_key=None, contact_email="ops@eulen.ai")
    await provider.search(
        plan("photosynthesis"), policy=one_rung(provider), language="en", limit=5, timeout=1.0
    )

    assert len(seen) == 2  # one esearch, one efetch
    for params in seen:
        assert params["tool"] == "eulen"
        assert params["email"] == "ops@eulen.ai"
        assert params["db"] == "pmc"


# ------------------------------------------------------ the hardened XML parser ---


BILLION_LAUGHS = """<?xml version="1.0"?><!DOCTYPE lolz [
 <!ENTITY lol "lol">
 <!ENTITY lol1 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
 <!ENTITY lol2 "&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;">
 <!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">
 <!ENTITY lol4 "&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;">
]><lolz>&lol4;</lolz>"""


def test_entity_expansion_is_switched_off() -> None:
    """**Measured, not assumed.**

    The standard library's parser expands this document to 30,000 characters on this runtime,
    and each further nesting level multiplies it tenfold. §21.3 treats externally fetched
    content as untrusted **including from a known endpoint** — a public service is exactly
    what a network attacker or a compromised upstream would impersonate, so "it comes from
    NCBI" is not a parser configuration.
    """
    root = parse_xml("pubmed", BILLION_LAUGHS)

    assert not (root.text or "")


def test_an_external_entity_is_not_resolved() -> None:
    """The classic XXE, refused by the same parser configuration."""
    document = (
        '<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]><d>&x;</d>'
    )

    root = parse_xml("pubmed", document)

    assert not (root.text or "")


def test_invalid_xml_is_a_typed_provider_failure() -> None:
    with pytest.raises(ProviderError):
        parse_xml("arxiv", "<not-xml")


# -------------------------------------------------------------------------- arXiv ---


ARXIV_ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
 <entry>
  <id>http://arxiv.org/abs/1706.03762v7</id>
  <published>2017-06-12T17:57:34Z</published>
  <title>Attention Is All
  You Need</title>
  <summary>The dominant sequence transduction models are based on complex
  recurrent or convolutional neural networks.</summary>
  <arxiv:doi>10.5555/attention</arxiv:doi>
 </entry>
</feed>"""


async def test_arxiv_strips_the_version_suffix_and_unwraps_column_breaks() -> None:
    """Versioning is deliberately not tracked: a student asking about a paper means the
    paper, so every version keys to one document and a revised abstract updates it rather
    than creating a second citable copy.

    The unwrapping happens *before* storage, so §10.12 verifies quotations against the same
    form the model reads.
    """
    provider = ArxivProvider(client(text_response(ARXIV_ATOM)))
    candidates = await provider.search(
        plan("attention"), policy=one_rung(provider), language="en", limit=5, timeout=1.0
    )

    assert len(candidates) == 1
    assert candidates[0].title == "Attention Is All You Need"
    assert "\n" not in candidates[0].text
    assert candidates[0].signals is not None
    assert candidates[0].signals.external_ids["arxiv"] == "1706.03762"
    assert candidates[0].signals.year == 2017


async def test_an_old_arxiv_deposit_keeps_its_archives_name() -> None:
    """Every archive numbered its own papers until April 2007, so the number alone names a
    different paper in each, and an address that leaves the archive out leads nowhere."""
    entry = ARXIV_ATOM.replace("1706.03762v7", "hep-th/9901001v2").replace(
        "<arxiv:doi>10.5555/attention</arxiv:doi>", ""
    )
    provider = ArxivProvider(client(text_response(entry)))

    (found,) = await provider.search(
        plan("attention"), policy=one_rung(provider), language="en", limit=5, timeout=1.0
    )

    assert found.external_ids == {"arxiv": "hep-th/9901001"}
    assert found.canonical_id == "doi:10.48550/arxiv.hep-th/9901001"
    assert found.url == "https://arxiv.org/abs/hep-th/9901001"


async def test_arxiv_needs_no_key() -> None:
    assert ArxivProvider(client(text_response(ARXIV_ATOM))).available()


async def test_the_arxiv_query_is_a_fielded_boolean_expression() -> None:
    """arXiv documents a bare space as *extending the query to multiple fields*, not as a
    conjunction, so every member carries an `all:` prefix and every operator is written out.

    `all:` rather than `abs:`, because arXiv titles are terse and the abstract is where a
    subject is actually described — and `all:` includes the title anyway.
    """
    seen: list[dict[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(dict(request.url.params))
        return httpx2.Response(200, text=ARXIV_ATOM)

    provider = ArxivProvider(client(handler))
    await provider.search(
        plan("type 1 diabetes mechanism"),
        policy=one_rung(provider),
        language="en",
        limit=5,
        timeout=1.0,
    )

    search_query = seen[0]["search_query"]
    assert search_query.count("all:") >= 2
    assert " AND " in search_query
    assert "type 1 diabetes mechanism" not in search_query


# ----------------------------------------------------------------------- Springer ---


async def test_springer_uses_the_open_access_collection_and_needs_a_key() -> None:
    """The endpoint *is* the licence boundary (§10.7): `/openaccess` carries licences
    permitting reuse, while `/meta` returns abstracts for paywalled articles Eulen has no
    right to keep in a commercial corpus."""
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(str(request.url))
        return httpx2.Response(
            200,
            json={
                "records": [
                    {
                        "title": "A Springer paper",
                        "abstract": "An open-access abstract about biology.",
                        "doi": "10.1007/s00000-024-1",
                        "publicationDate": "2024-03-01",
                    }
                ]
            },
        )

    assert not SpringerProvider(client(handler), api_key=None).available()

    provider = SpringerProvider(client(handler), api_key="k")
    candidates = await provider.search(
        plan("biology"), policy=one_rung(provider), language="en", limit=5, timeout=1.0
    )

    assert "openaccess" in seen[0]
    assert candidates[0].signals is not None
    assert candidates[0].signals.year == 2024


def test_springer_reads_an_abstract_that_arrives_as_a_structure() -> None:
    """Springer's `abstract` is an object — a section heading and one or more paragraphs —
    not a string.

    Passing that object to `clean_abstract` discarded **every** Springer record, because
    `clean_abstract` accepts only text by design (§10.12 verifies a quotation against exactly
    the stored bytes, so it refuses to tidy anything). The provider returned twenty records per
    query and Eulen kept none, which is indistinguishable from a provider with nothing to
    offer. It survived because this file's fixture gave `abstract` as a plain string: the test
    was green and production was discarding everything.
    """
    abstract = {
        "h1": "Abstract",
        "p": "First paragraph about antimicrobial resistance.",
    }
    assert _springer_candidate_text(abstract) == "First paragraph about antimicrobial resistance."


def test_springer_joins_a_paragraph_list_and_drops_the_heading() -> None:
    """`p` is sometimes a list, and the heading is a section label rather than content.

    Keeping `h1` would put the word "Abstract" into the passage as though an author had
    written it there.
    """
    abstract = {
        "h1": "Highlights",
        "p": ["Potamogeton natans is widespread.", "It structures freshwater habitat."],
    }
    assert (
        _springer_candidate_text(abstract)
        == "Potamogeton natans is widespread. It structures freshwater habitat."
    )


def test_springer_refuses_an_abstract_it_cannot_read() -> None:
    """An unreadable abstract is still no candidate, rather than a candidate with no evidence."""
    assert _springer_candidate_text(None) == ""
    assert _springer_candidate_text({"p": 42}) == ""
    assert _springer_candidate_text({"h1": "Abstract"}) == ""


def _springer_candidate_text(abstract: object) -> str:
    """What `_as_candidate` would keep as the passage for a record with this abstract."""
    from eulen.knowledge.external.providers.springer import _as_candidate

    candidate = _as_candidate(
        {"title": "A paper", "abstract": abstract, "doi": "10.1007/s00000-024-1"},
        language="en",
    )
    return candidate.text if candidate is not None else ""


async def test_springer_never_asks_for_a_page_larger_than_twenty() -> None:
    """The Open Access API's documented maximum `p` on the Basic plan is 20, and an
    over-limit `p` is answered with `403` — verified live.

    This adapter asked for up to 50, which would have silently removed the provider from
    every turn: nothing about the request looked wrong.
    """
    seen: list[dict[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(dict(request.url.params))
        return httpx2.Response(200, json={"records": []})

    provider = SpringerProvider(client(handler), api_key="k")
    await provider.search(
        plan("biology"), policy=one_rung(provider), language="en", limit=50, timeout=1.0
    )

    assert int(seen[0]["p"]) <= 20


async def test_springer_answering_404_no_data_is_an_empty_answer_not_a_failed_provider() -> None:
    """Measured live: a query Springer's open-access collection holds nothing for is answered
    `404` with `"No data was found for the given query."`, not `200` with an empty list.

    Reading that as a failure recorded a legitimate empty result as an outage, and counted it
    towards the pacer's failure threshold — a strict query over a narrow topic returns nothing
    routinely, so a healthy vendor could be cooled down by its own honesty.
    """

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            404,
            json={
                "status": "Fail",
                "message": "No data was found for the given query.",
                "error": {
                    "error": "Not Found",
                    "error_description": "No matching data is available for the requested query.",
                },
            },
        )

    provider = SpringerProvider(client(handler), api_key="k")

    found = await provider.search(
        plan("zzqxjvv qqwwkk"), policy=one_rung(provider), language="en", limit=5, timeout=1.0
    )

    assert found == ()


async def test_springer_404_for_any_other_reason_is_still_a_failure() -> None:
    """The exemption is the body as well as the status: a `404` for a path that does not exist is
    a broken request, and must not be filed as a provider with nothing to say."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"message": "Route not found"})

    provider = SpringerProvider(client(handler), api_key="k")

    with pytest.raises(ProviderError):
        await provider.search(
            plan("biology"), policy=one_rung(provider), language="en", limit=5, timeout=1.0
        )


async def test_a_no_data_404_falls_through_to_the_next_rung() -> None:
    """A strict rung that matched nothing hands over to the broader one, exactly as an empty
    `200` does — the ladder is the point of asking twice."""
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.params["q"])
        if len(seen) == 1:
            return httpx2.Response(404, json={"message": "No data was found for the given query."})
        return httpx2.Response(
            200,
            json={
                "records": [
                    {
                        "title": "A Springer paper",
                        "abstract": "An open-access abstract about biology.",
                        "doi": "10.1007/s00000-024-2",
                        "publicationDate": "2024-03-01",
                    }
                ]
            },
        )

    provider = SpringerProvider(client(handler), api_key="k")

    found = await provider.search(
        plan("cell division stages"),
        policy=plans.ProviderPlan(provider.name, "en", 1.0, ("strict", "broad"), max_calls=2),
        language="en",
        limit=5,
        timeout=1.0,
    )

    assert len(seen) == 2
    assert len(found) == 1


# ------------------------------------------------------------- the named exclusions ---


def test_no_jstor_module_exists() -> None:
    """**Excluded outright, not deferred** (§10.7).

    JSTOR's terms explicitly prohibit using its data "to build, train, fine-tune, or otherwise
    enhance the output of any LLM" — a hard legal blocker rather than a cost question. There is
    no module and no configuration that would produce one.
    """
    from pathlib import Path

    from eulen.knowledge.external import providers

    modules = {path.stem for path in Path(providers.__file__).parent.glob("*.py")}

    assert "jstor" not in modules


def test_no_ranking_signal_depends_on_semantic_scholar() -> None:
    """**No ranking signal may depend on Semantic Scholar** (§10.7). It was flagged
    unavailable-until-confirmed because it had stopped approving new keys; a key has since been
    issued and it is a provider like the others, but the rule stands because its gateway refuses a
    quarter to a half of requests (`FREE_STACK_CORE_S2_PREREGISTRATION.md` §3): a signal only it
    supplied would be absent on a large share of turns."""
    from pathlib import Path

    from eulen.knowledge.external import providers

    modules = {path.stem for path in Path(providers.__file__).parent.glob("*.py")}
    source = (
        Path(providers.__file__)
        .parent.parent.joinpath("credibility.py")
        .read_text(encoding="utf-8")
    )

    assert "semanticscholar" in modules
    assert "semanticscholar" not in source.lower()
    assert "semantic_scholar" not in source.lower()


def test_no_elicit_module_exists() -> None:
    """**Removed as a dependency and a candidate, permanently** [DECIDED — founder,
    2026-09-18] (§10.8, §33.2 item 1). It never answered the Enterprise-plan enquiry,
    its remaining commercial plans do not meet Eulen's production requirements, and
    there is no usable free API plan. There is no module and no configuration that
    would produce one.
    """
    from pathlib import Path

    from eulen.knowledge.external import providers

    modules = {path.stem for path in Path(providers.__file__).parent.glob("*.py")}

    assert "elicit" not in modules


def test_the_abstract_bound_is_enforced() -> None:
    """A bound on what a third party can put into Eulen's corpus in one record.

    §21.3 treats provider responses as untrusted content exactly as it treats a scraped page,
    and a field with no bound is a field somebody can fill.
    """
    from eulen.knowledge.external.providers import MAX_ABSTRACT_CHARACTERS, clean_abstract

    assert len(clean_abstract("x" * 100_000)) == MAX_ABSTRACT_CHARACTERS
    assert clean_abstract(None) == ""
    assert clean_abstract(12) == ""


JATS_ABSTRACT = (
    "<jats:title>Abstract</jats:title>\n"
    "                <jats:sec>\n"
    "                  <jats:title>Background</jats:title>\n"
    "                  <jats:p>Strains of <jats:italic>E. coli</jats:italic> explained "
    "R<jats:sup>2</jats:sup> = 0.41 of the variance (p &lt; 0.05).</jats:p>\n"
    "                </jats:sec>\n"
    "                <jats:p>Results &amp; discussion follow.</jats:p>"
)
"""A Crossref abstract as the 2026-10-20 gold generation received them: JATS markup, block
and inline, with entities — in 1,120 of its 1,132 retrieved passages."""


def test_a_marked_up_abstract_is_stored_as_the_text_it_marks_up() -> None:
    """Every passage reaches the model, the reranker and the stored chunk as this text, so the
    tags were tokens spent on markup and, worse, a sentence carrying an inline tag could never
    be quoted: a model writes `E. coli`, and §10.12's literal check looks for it in
    `<jats:italic>E. coli</jats:italic>`. Blocks become paragraphs — the boundaries
    `boundary.chunk_text` cuts on — and inline elements dissolve without inserting a space."""
    from eulen.knowledge.external.providers import clean_abstract

    assert clean_abstract(JATS_ABSTRACT) == (
        "Abstract\n\nBackground\n\n"
        "Strains of E. coli explained R2 = 0.41 of the variance (p < 0.05).\n\n"
        "Results & discussion follow."
    )


def test_a_quotation_spanning_inline_markup_verifies_against_the_stored_text() -> None:
    """The property the conversion is for, stated as §10.12 checks it."""
    from eulen.knowledge import text as text_tools
    from eulen.knowledge.external.providers import clean_abstract

    quote = "Strains of E. coli explained R2 = 0.41 of the variance"

    assert text_tools.contains(JATS_ABSTRACT, quote) == -1
    assert text_tools.contains(clean_abstract(JATS_ABSTRACT), quote) >= 0


@pytest.mark.parametrize(
    "plain",
    [
        "Mortality fell (P<0.05) where a < b > c held.",
        "Treatment <y> was compared with treatment <z> in two arms.",
        "  Whitespace   inside a plain abstract\n\nis the provider's own.  ",
        "Fish &amp; chips, written by an author who escaped the ampersand.",
    ],
)
def test_a_plain_abstract_keeps_its_exact_bytes(plain: str) -> None:
    """Nothing is converted unless the record is markup: a comparison sign, a bracketed label
    that names no element, or an escape an author typed into plain text is the provider's
    text, and stored as it arrived (stripped and bounded, as before)."""
    from eulen.knowledge.external.providers import clean_abstract

    assert clean_abstract(plain) == plain.strip()


def test_html_escaped_inside_jats_is_unwrapped_too() -> None:
    """Crossref wraps some deposits' HTML, entity-escaped, inside its own JATS; one layer of
    unwrapping left `<p><em>This study…` in front of the model (120 elements in the
    2026-10-20 gold generation's passages)."""
    from eulen.knowledge.external.providers import clean_abstract

    escaped = "<jats:p>&lt;p&gt;&lt;em&gt;This study&lt;/em&gt; explores&lt;/p&gt;</jats:p>"

    assert clean_abstract(escaped) == "This study explores"


def test_a_character_numbered_without_end_is_left_as_written() -> None:
    """One such record made its whole source fail, and every other paper it had found was lost
    (2026-12-25)."""
    from eulen.knowledge.external.providers import clean_abstract

    endless = f"&#{'9' * 5_000};"

    assert clean_abstract(f"<p>One.</p><p>{endless}</p>") == f"One.\n\n{endless}"


def test_a_namespaced_or_html_element_is_markup_wherever_it_appears() -> None:
    """The prefixes Crossref is seen to emit (`jats:`, `JATS1:`, `mml:`) and the HTML some
    repositories hand OpenAlex and DOAJ are all tags; so is a self-closing break."""
    from eulen.knowledge.external.providers import clean_abstract

    assert clean_abstract("<JATS1:p>One.</JATS1:p><p>Two<br/>three.</p>") == (
        "One.\n\nTwo\n\nthree."
    )
    assert clean_abstract("x = <mml:math><mml:mi>y</mml:mi></mml:math> here") == "x = y here"
    # Legacy HTML a repository's form saved, as ar-078's passage carried it on 2026-10-21.
    assert clean_abstract(
        '<font size="3"><font face="Times New Roman">Up until the Crusades</font></font>'
    ) == ("Up until the Crusades")


def test_json_round_trips_through_the_shared_helpers() -> None:
    """A guard that the field readers accept both spellings providers actually use."""
    from eulen.knowledge.external.providers import int_field, text_field

    payload = json.loads('{"citationCount": "12", "flagged": true, "title": " A "}')

    assert text_field(payload, "name", "title") == "A"
    assert int_field(payload, "citation_count", "citationCount") == 12
    assert int_field(payload, "flagged") is None
