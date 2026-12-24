"""CORE and Semantic Scholar, one behaviour at a time (C4 close-out).

The response shapes are the ones the live services returned on 2026-09-30 (fields trimmed to the
ones the providers read, values from real records), and every request assertion is about something
measured against the live API: the bearer header and trailing slash CORE needs, the conjunction
written out because its default is a disjunction, the plain words S2 searches, the single request
per search its one-request-a-second limit requires.
"""

from __future__ import annotations

from dataclasses import replace

import httpx2
import pytest

from eulen.knowledge.external import plans, query
from eulen.knowledge.external.providers import (
    ProviderError,
    ProviderRateLimitedError,
    ProviderRejectedError,
)
from eulen.knowledge.external.providers import core as core_module
from eulen.knowledge.external.providers import semanticscholar as s2_module
from eulen.knowledge.external.providers.core import CoreProvider
from eulen.knowledge.external.providers.semanticscholar import SemanticScholarProvider
from eulen.knowledge.models import DocumentKind
from tests.eulen.knowledge.external.test_providers import client, one_rung

ARABIC_ABSTRACT = (
    "هدفت هذه الدراسة إلى قياس أثر التعليم الإلكتروني على التحصيل الدراسي لدى طلبة الجامعات "
    "الأردنية خلال العام الدراسي الماضي، وأظهرت النتائج فروقا ذات دلالة إحصائية."
)

CORE_WORK = {
    "id": "4957874",
    "doi": "10.1242/DMM.017905",
    "title": "Deficiency of the bone mineralization inhibitor NPP1 protects against obesity",
    "abstract": "Obesity and type 2 diabetes are associated with insulin resistance in adults.",
    "language": {"code": "en", "name": "English"},
    "yearPublished": 2014,
    "citationCount": 0,
    "arxivId": None,
    "pubmedId": "25228315",
    "magId": None,
    "downloadUrl": "https://core.ac.uk/download/11671404.pdf",
}


def s2_policy(language: str = "en") -> plans.ProviderPlan:
    """The plan entry S2 is actually asked with, in `language`."""
    parked = next(
        policy
        for policy in plans.ENRICHMENT
        if policy.provider == "semanticscholar" and policy.language == "en"
    )
    return replace(parked, language=language)


S2_PAPER = {
    "paperId": "3de97e99e70437fe73a9122d47be0eb773328a76",
    "title": "Homeostasis model assessment: insulin resistance and beta-cell function",
    "abstract": "The homeostasis model assessment estimates insulin resistance from glucose.",
    "year": 1985,
    "citationCount": 28104,
    "externalIds": {"DOI": "10.1007/BF00280883", "PubMed": "3899825", "CorpusId": 123},
}


# ------------------------------------------------------------------------------- CORE ---


async def test_core_needs_a_key_and_sends_it_as_a_bearer_header_never_in_the_url() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={"results": [CORE_WORK]})

    assert CoreProvider(client(handler), api_key=None).available() is False
    assert (
        await CoreProvider(client(handler), api_key=None).search(
            query.build("insulin resistance", language="en"),
            policy=one_rung(CoreProvider(client(handler), api_key=None)),
            language="en",
            limit=5,
            timeout=1.0,
        )
        == ()
    )
    assert seen == []

    provider = CoreProvider(client(handler), api_key="core-secret")
    found = await provider.search(
        query.build("insulin resistance", language="en"),
        policy=one_rung(provider),
        language="en",
        limit=5,
        timeout=1.0,
    )

    assert len(found) == 1
    assert seen[0].headers["authorization"] == "Bearer core-secret"
    assert "core-secret" not in str(seen[0].url)
    assert "api_key" not in seen[0].url.params


async def test_core_asks_the_documented_path_with_its_trailing_slash() -> None:
    """`/v3/search/works` answers `301`; every search would pay a redirect."""
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={"results": []})

    provider = CoreProvider(client(handler), api_key="k")
    await provider.search(
        query.build("insulin resistance", language="en"),
        policy=one_rung(provider),
        language="en",
        limit=5,
        timeout=1.0,
    )

    assert seen[0].url.path == "/v3/search/works/"
    assert core_module.WORKS_ENDPOINT.endswith("/v3/search/works/")


async def test_core_writes_the_conjunction_out_over_title_and_abstract() -> None:
    """An unadorned multi-word `q` is a disjunction (2.9 million hits), a bare term searches the
    full text, and `fullText:` is a `500` — so the expression is explicit and fielded."""
    seen: list[dict[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(dict(request.url.params))
        return httpx2.Response(200, json={"results": []})

    provider = CoreProvider(client(handler), api_key="k")
    await provider.search(
        query.build("type 1 diabetes and insulin resistance", language="en"),
        policy=one_rung(provider),
        language="en",
        limit=5,
        timeout=1.0,
    )

    sent = seen[0]["q"]
    assert " AND " in sent
    assert '(title:"type 1" OR abstract:"type 1")' in sent
    assert "(title:insulin OR abstract:insulin)" in sent
    assert "fullText" not in sent
    assert seen[0]["exclude"].startswith("fullText")


async def test_core_joins_the_broad_rung_with_or_and_quotes_only_phrases() -> None:
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.params["q"])
        return httpx2.Response(200, json={"results": []})

    provider = CoreProvider(client(handler), api_key="k")
    await provider.search(
        query.build("insulin resistance obesity", language="en"),
        policy=one_rung(provider, rung="broad"),
        language="en",
        limit=5,
        timeout=1.0,
    )

    assert " OR " in seen[0]
    assert " AND " not in seen[0]


def test_core_strips_query_syntax_and_operator_words_from_members() -> None:
    expression = core_module._expression(('a"b', "or", "c:d", "(x)", "  "), "AND")

    assert expression == (
        '(title:"a b" OR abstract:"a b") AND (title:"c d" OR abstract:"c d") '
        "AND (title:x OR abstract:x)"
    )
    assert core_module._expression(("and", "or", "not"), "AND") == ""


async def test_core_never_asks_for_more_than_its_page_ceiling() -> None:
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.params["limit"])
        return httpx2.Response(200, json={"results": []})

    provider = CoreProvider(client(handler), api_key="k")
    await provider.search(
        query.build("insulin resistance", language="en"),
        policy=one_rung(provider),
        language="en",
        limit=50,
        timeout=1.0,
    )

    assert seen == [str(core_module.PAGE_SIZE_MAXIMUM)]


async def test_core_asks_arabic_in_arabic_words_and_sends_no_language_filter() -> None:
    """Most Arabic records carry no language code, so a `language.code:ar` filter would discard
    them rather than verify them."""
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.params["q"])
        return httpx2.Response(200, json={"results": []})

    provider = CoreProvider(client(handler), api_key="k")
    await provider.search(
        query.build("مرض السكري الأطفال", language="ar"),
        policy=one_rung(provider, language="ar"),
        language="ar",
        limit=5,
        timeout=1.0,
    )

    assert "السكري" in seen[0]
    assert "language" not in seen[0]


async def test_core_asks_english_terms_of_an_arabic_question_in_english() -> None:
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.params["q"])
        return httpx2.Response(200, json={"results": []})

    provider = CoreProvider(client(handler), api_key="k")
    await provider.search(
        query.build(
            "مرض السكري الأطفال", language="ar", translated=("type 1 diabetes", "children")
        ),
        policy=one_rung(provider, language="en"),
        language="ar",
        limit=5,
        timeout=1.0,
    )

    assert "diabetes" in seen[0]
    assert "السكري" not in seen[0]


async def test_core_maps_a_work_and_treats_a_zero_citation_count_as_unknown() -> None:
    provider = CoreProvider(
        client(lambda _r: httpx2.Response(200, json={"results": [CORE_WORK]})), api_key="k"
    )

    (found,) = await provider.search(
        query.build("insulin", language="en"),
        policy=one_rung(provider),
        language="en",
        limit=5,
        timeout=1.0,
    )

    assert found.canonical_id == "doi:10.1242/dmm.017905"
    assert found.kind is DocumentKind.PAPER
    assert found.url == "https://doi.org/10.1242/dmm.017905"
    assert found.language == "en"
    assert found.signals is not None
    assert found.signals.citation_count is None
    assert found.signals.year == 2014
    assert found.external_ids == {"core": "4957874", "pmid": "25228315"}


async def test_core_identifies_a_work_with_no_doi_by_its_own_id() -> None:
    work = {**CORE_WORK, "doi": None, "pubmedId": None, "id": "77"}
    provider = CoreProvider(
        client(lambda _r: httpx2.Response(200, json={"results": [work]})), api_key="k"
    )

    (found,) = await provider.search(
        query.build("insulin", language="en"),
        policy=one_rung(provider),
        language="en",
        limit=5,
        timeout=1.0,
    )

    assert found.canonical_id == "core:77"
    assert found.url == "https://core.ac.uk/works/77"


async def test_core_reads_the_numeric_ids_it_actually_sends() -> None:
    """CORE's own `id` is a number in the live API. A fixture with string ids hid that for a day: a
    work without a DOI had no identifier, was dropped, and two thirds of a live Arabic page went
    with it."""
    work = {**CORE_WORK, "doi": None, "id": 4957874, "pubmedId": 25228315, "magId": 77}
    provider = CoreProvider(
        client(lambda _r: httpx2.Response(200, json={"results": [work]})), api_key="k"
    )

    (found,) = await provider.search(
        query.build("insulin", language="en"),
        policy=one_rung(provider),
        language="en",
        limit=5,
        timeout=1.0,
    )

    assert found.external_ids == {"core": "4957874", "pmid": "25228315", "mag": "77"}
    assert found.canonical_id == "pmid:25228315"


async def test_core_collapses_repeated_deposits_of_one_work() -> None:
    """The same thesis arrives two or three times with different CORE ids."""
    first = {
        **CORE_WORK,
        "doi": None,
        "id": "1",
        "pubmedId": None,
        "title": "A Thesis: On Insulin.",
    }
    second = {**first, "id": "2", "title": "a thesis on insulin"}
    other_year = {**first, "id": "3", "yearPublished": 2015}
    provider = CoreProvider(
        client(
            lambda _r: httpx2.Response(
                200, json={"results": [first, second, other_year, CORE_WORK]}
            )
        ),
        api_key="k",
    )

    found = await provider.search(
        query.build("insulin", language="en"),
        policy=one_rung(provider),
        language="en",
        limit=10,
        timeout=1.0,
    )

    assert [candidate.external_ids.get("core") for candidate in found] == ["1", "3", "4957874"]


async def test_core_resolves_arabic_text_without_a_language_code() -> None:
    work = {**CORE_WORK, "doi": None, "id": "9", "pubmedId": None, "language": None}
    work["abstract"] = ARABIC_ABSTRACT
    work["title"] = "أثر التعليم الإلكتروني"
    provider = CoreProvider(
        client(lambda _r: httpx2.Response(200, json={"results": [work]})), api_key="k"
    )

    (found,) = await provider.search(
        query.build("التعليم الإلكتروني", language="ar"),
        policy=one_rung(provider, language="ar"),
        language="ar",
        limit=5,
        timeout=1.0,
    )

    assert found.language == "ar"
    assert found.text == ARABIC_ABSTRACT


async def test_core_falls_through_to_the_broad_rung_when_the_strict_one_is_empty() -> None:
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.params["q"])
        results = [CORE_WORK] if ") OR (" in request.url.params["q"] else []
        return httpx2.Response(200, json={"results": results})

    provider = CoreProvider(client(handler), api_key="k")
    policy = plans.ProviderPlan("core", "en", 1.0, ("strict", "broad"), max_calls=2)

    found = await provider.search(
        query.build("insulin resistance obesity", language="en"),
        policy=policy,
        language="en",
        limit=5,
        timeout=5.0,
    )

    assert len(seen) == 2
    assert len(found) == 1


@pytest.mark.parametrize(
    ("status", "headers", "error"),
    [
        (429, {"retry-after": "7"}, ProviderRateLimitedError),
        (401, {}, ProviderRejectedError),
        (403, {}, ProviderRejectedError),
        (500, {}, ProviderError),
    ],
)
async def test_core_types_its_failures_by_what_they_mean(
    status: int, headers: dict[str, str], error: type[ProviderError]
) -> None:
    """A `500` with an "Azure search failed" body is a defect in the expression this module built,
    and is reported as an ordinary failure that carries no body."""
    body = "Azure search failed with status code: 400 secret-detail"
    provider = CoreProvider(
        client(lambda _r: httpx2.Response(status, text=body, headers=headers)), api_key="k"
    )

    with pytest.raises(error) as raised:
        await provider.search(
            query.build("insulin", language="en"),
            policy=one_rung(provider),
            language="en",
            limit=5,
            timeout=1.0,
        )

    assert "secret-detail" not in str(raised.value)


async def test_core_refuses_a_response_with_no_results_array() -> None:
    provider = CoreProvider(client(lambda _r: httpx2.Response(200, json={"oops": 1})), api_key="k")

    with pytest.raises(ProviderError):
        await provider.search(
            query.build("insulin", language="en"),
            policy=one_rung(provider),
            language="en",
            limit=5,
            timeout=1.0,
        )


# ----------------------------------------------------------------------- Semantic Scholar ---


async def test_s2_needs_a_key_and_sends_it_as_the_case_sensitive_header() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={"data": [S2_PAPER]})

    unkeyed = SemanticScholarProvider(client(handler), api_key=None)
    assert unkeyed.available() is False
    assert (
        await unkeyed.search(
            query.build("insulin resistance", language="en"),
            policy=s2_policy(),
            language="en",
            limit=5,
            timeout=1.0,
        )
        == ()
    )
    assert seen == []

    provider = SemanticScholarProvider(client(handler), api_key="s2-secret")
    await provider.search(
        query.build("insulin resistance", language="en"),
        policy=s2_policy(),
        language="en",
        limit=5,
        timeout=1.0,
    )

    assert seen[0].headers["x-api-key"] == "s2-secret"
    assert "s2-secret" not in str(seen[0].url)
    assert seen[0].url.path == "/graph/v1/paper/search"


async def test_s2_makes_exactly_one_request_per_search_whatever_the_policy_walks() -> None:
    """Its key is "1 RPS on all endpoints": a second request inside one consultation would spend a
    token the pacer never handed out."""
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={"total": 0, "data": []})

    provider = SemanticScholarProvider(client(handler), api_key="k")
    parked = next(
        policy
        for policy in plans.ENRICHMENT
        if policy.provider == "semanticscholar" and policy.language == "en"
    )

    found = await provider.search(
        query.build("insulin resistance obesity adolescents", language="en"),
        policy=parked,
        language="en",
        limit=5,
        timeout=5.0,
    )

    assert found == ()
    assert len(seen) == 1


async def test_s2_searches_the_leading_words_as_plain_text() -> None:
    """A conjunction over plain words: a full sentence returns nothing, so the relaxed rung's
    leading members are sent, unquoted and unhyphenated."""
    seen: list[dict[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(dict(request.url.params))
        return httpx2.Response(200, json={"data": []})

    provider = SemanticScholarProvider(client(handler), api_key="k")
    question = "what is the difference between type 1 and type 2 diabetes mechanism"
    await provider.search(
        query.build(question, language="en"),
        policy=s2_policy(),
        language="en",
        limit=5,
        timeout=1.0,
    )

    sent = seen[0]["query"]
    assert '"' not in sent
    assert "-" not in sent
    assert question not in sent
    assert len(sent.split()) <= s2_module.MAX_WORDS
    assert seen[0]["limit"] == str(s2_module.PAGE_SIZE_MAXIMUM)
    assert "tldr" not in seen[0]["fields"]


def test_s2_words_are_deduplicated_in_order_and_bounded() -> None:
    assert s2_module._words(("type 1 diabetes", "type 2 diabetes")) == "type 1 diabetes 2"
    many = tuple(f"w{index}" for index in range(30))
    assert s2_module._words(many).split() == list(many[: s2_module.MAX_WORDS])
    assert s2_module._words(()) == ""


async def test_s2_asks_an_arabic_question_in_arabic_words_and_its_english_terms_in_english() -> (
    None
):
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.params["query"])
        return httpx2.Response(200, json={"data": []})

    provider = SemanticScholarProvider(client(handler), api_key="k")
    question = query.build(
        "مرض السكري الأطفال", language="ar", translated=("type 1 diabetes", "children")
    )
    for language in ("ar", "en"):
        await provider.search(
            question,
            policy=s2_policy(language),
            language="ar",
            limit=5,
            timeout=1.0,
        )

    assert "السكري" in seen[0]
    assert "diabetes" in seen[1]
    assert "السكري" not in seen[1]


async def test_s2_drops_what_has_no_abstract_then_trims_to_the_limit() -> None:
    """Most of a page has no abstract; the page is requested whole and trimmed afterwards."""
    bare = {**S2_PAPER, "paperId": "bare", "abstract": None, "externalIds": {}}
    many = [
        {**S2_PAPER, "paperId": f"p{index}", "externalIds": {"DOI": f"10.1/x{index}"}}
        for index in range(6)
    ]
    provider = SemanticScholarProvider(
        client(lambda _r: httpx2.Response(200, json={"data": [bare, *many]})), api_key="k"
    )

    found = await provider.search(
        query.build("insulin", language="en"),
        policy=s2_policy(),
        language="en",
        limit=4,
        timeout=1.0,
    )

    assert [candidate.canonical_id for candidate in found] == [
        "doi:10.1/x0",
        "doi:10.1/x1",
        "doi:10.1/x2",
        "doi:10.1/x3",
    ]


async def test_s2_maps_identity_citations_and_year() -> None:
    provider = SemanticScholarProvider(
        client(lambda _r: httpx2.Response(200, json={"data": [S2_PAPER]})), api_key="k"
    )

    (found,) = await provider.search(
        query.build("insulin", language="en"),
        policy=s2_policy(),
        language="en",
        limit=5,
        timeout=1.0,
    )

    assert found.canonical_id == "doi:10.1007/bf00280883"
    assert found.url == "https://doi.org/10.1007/bf00280883"
    assert found.signals is not None
    assert (found.signals.citation_count, found.signals.year) == (28104, 1985)
    assert found.external_ids == {
        "s2": "3de97e99e70437fe73a9122d47be0eb773328a76",
        "pmid": "3899825",
    }
    assert found.kind is DocumentKind.PAPER


async def test_s2_identifies_a_work_with_no_doi_by_its_paper_id() -> None:
    paper = {**S2_PAPER, "externalIds": {}}
    provider = SemanticScholarProvider(
        client(lambda _r: httpx2.Response(200, json={"data": [paper]})), api_key="k"
    )

    (found,) = await provider.search(
        query.build("insulin", language="en"),
        policy=s2_policy(),
        language="en",
        limit=5,
        timeout=1.0,
    )

    assert found.canonical_id == "s2:3de97e99e70437fe73a9122d47be0eb773328a76"
    assert found.url.endswith("/paper/3de97e99e70437fe73a9122d47be0eb773328a76")


@pytest.mark.parametrize(
    ("status", "error"),
    [(429, ProviderRateLimitedError), (403, ProviderRejectedError), (500, ProviderError)],
)
async def test_s2_types_its_failures_by_what_they_mean(
    status: int, error: type[ProviderError]
) -> None:
    body = '{"message": "Too Many Requests. apply for a key secret-detail"}'
    provider = SemanticScholarProvider(
        client(lambda _r: httpx2.Response(status, text=body)), api_key="k"
    )

    with pytest.raises(error) as raised:
        await provider.search(
            query.build("insulin", language="en"),
            policy=s2_policy(),
            language="en",
            limit=5,
            timeout=1.0,
        )

    assert "secret-detail" not in str(raised.value)
    if error is ProviderRateLimitedError:
        assert raised.value.retry_after is None  # type: ignore[attr-defined]


async def test_s2_answers_no_hits_with_an_empty_result_not_a_failure() -> None:
    """A search with no hits has no `data` key -- measured on an Arabic sentence the conjunction
    empties -- and recording that as a malformed response made an answer look like an outage."""
    provider = SemanticScholarProvider(
        client(lambda _r: httpx2.Response(200, json={"total": 0, "offset": 0})), api_key="k"
    )

    found = await provider.search(
        query.build("ارتفاع ضغط الدم", language="ar"),
        policy=s2_policy("ar"),
        language="ar",
        limit=5,
        timeout=1.0,
    )

    assert found == ()


async def test_s2_refuses_a_response_with_no_data_array() -> None:
    provider = SemanticScholarProvider(
        client(lambda _r: httpx2.Response(200, json={"oops": 1})), api_key="k"
    )

    with pytest.raises(ProviderError):
        await provider.search(
            query.build("insulin", language="en"),
            policy=s2_policy(),
            language="en",
            limit=5,
            timeout=1.0,
        )


def test_the_parked_s2_plan_allows_retries_and_one_request_per_attempt() -> None:
    parked = next(
        policy
        for policy in plans.ENRICHMENT
        if policy.provider == "semanticscholar" and policy.language == "en"
    )

    assert parked.attempts == 3
    assert parked.max_calls == 1
