"""The eight academic providers' shared guards, and their parsers' refusals, in one place.

Every provider walks the same ladder the same way: a plan with nothing searchable asks
nothing, a policy naming no rung the analysis produced asks nothing, an exhausted deadline
stops the walk before the next request, and a rung with no members for this provider's
language is skipped rather than sent empty. Each parser refuses a record it cannot turn into
a groundable, identifiable candidate rather than inventing one. Held for all eight at once so a
ninth provider is one row here.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any

import httpx2
import pytest

from eulen.knowledge.external import plans, query
from eulen.knowledge.external.firecrawl import _year_field
from eulen.knowledge.external.providers import AcademicProvider, parse_xml
from eulen.knowledge.external.providers import core as core_module
from eulen.knowledge.external.providers import crossref as crossref_module
from eulen.knowledge.external.providers import doaj as doaj_module
from eulen.knowledge.external.providers import openalex as openalex_module
from eulen.knowledge.external.providers import pubmed as pubmed_module
from eulen.knowledge.external.providers import semanticscholar as s2_module
from eulen.knowledge.external.providers import springer as springer_module
from eulen.knowledge.external.providers.arxiv import ArxivProvider
from eulen.knowledge.external.providers.core import CoreProvider
from eulen.knowledge.external.providers.crossref import CrossrefProvider
from eulen.knowledge.external.providers.doaj import DoajProvider
from eulen.knowledge.external.providers.openalex import OpenAlexProvider
from eulen.knowledge.external.providers.pubmed import PubMedProvider
from eulen.knowledge.external.providers.semanticscholar import SemanticScholarProvider
from eulen.knowledge.external.providers.springer import SpringerProvider

BUILDERS: dict[str, Callable[[httpx2.AsyncClient], AcademicProvider]] = {
    "openalex": lambda http: OpenAlexProvider(http, api_key="key", mailto="r@eulen.test"),
    "doaj": DoajProvider,
    "crossref": lambda http: CrossrefProvider(http, contact_email="r@eulen.test"),
    "pubmed": lambda http: PubMedProvider(http, api_key=None, contact_email="r@eulen.test"),
    "arxiv": ArxivProvider,
    "springer": lambda http: SpringerProvider(http, api_key="key"),
    "core": lambda http: CoreProvider(http, api_key="key"),
    "semanticscholar": lambda http: SemanticScholarProvider(http, api_key="key"),
}


class Recorder:
    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []

    def respond(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return httpx2.Response(500)


def _policy(name: str) -> plans.ProviderPlan:
    """The declared parameters for a provider, wherever they are declared.

    A parked surface (`plans.PARKED`) is built, tested and configured but named by no plan, so a
    guard test cannot reach its policy through the tables alone.
    """
    for policy in (*plans.PRIMARY, *plans.NATIVE, *plans.ENRICHMENT, *plans.PARKED):
        if policy.provider == name:
            return replace(policy, language="en")
    raise AssertionError(f"no plan names {name}")


@pytest.mark.parametrize("name", sorted(BUILDERS))
async def test_nothing_searchable_asks_nothing(name: str) -> None:
    recorder = Recorder()
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(recorder.respond)) as http:
        provider = BUILDERS[name](http)
        policy = _policy(name)
        plan = query.build("photosynthesis in plants", language="en")

        empty = await provider.search(
            query.build("", language="en"), policy=policy, language="en", limit=5, timeout=5.0
        )
        unrunged = await provider.search(
            plan,
            policy=replace(policy, rungs=("no-such-rung",)),
            language="en",
            limit=5,
            timeout=5.0,
        )
        expired = await provider.search(plan, policy=policy, language="en", limit=5, timeout=0.0)

    assert (empty, unrunged, expired) == ((), (), ())
    assert recorder.requests == []


@pytest.mark.parametrize("name", sorted(BUILDERS))
async def test_a_rung_with_no_members_for_this_language_is_skipped(name: str) -> None:
    """Asked in Arabic, a plan whose only searchable members are an English translation has
    nothing to send in Arabic — so nothing is sent, rather than an empty expression."""
    recorder = Recorder()
    plan = replace(
        query.build("photosynthesis", language="en", translated=("photosynthesis",)),
        terms=(),
        phrases=(),
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(recorder.respond)) as http:
        found = await BUILDERS[name](http).search(
            plan,
            policy=replace(_policy(name), language="ar"),
            language="ar",
            limit=5,
            timeout=5.0,
        )

    assert found == ()
    assert recorder.requests == []


JSON_PARSERS: dict[str, Callable[..., Any]] = {
    "openalex": openalex_module._as_candidate,
    "doaj": doaj_module._as_candidate,
    "crossref": crossref_module._as_candidate,
    "springer": springer_module._as_candidate,
    "core": core_module._as_candidate,
    "semanticscholar": s2_module._as_candidate,
}


@pytest.mark.parametrize("name", sorted(JSON_PARSERS))
@pytest.mark.parametrize(
    "record",
    [
        "not a record",
        {},
        {"bibjson": "not an object", "abstract": None, "title": "No abstract"},
        {
            "bibjson": {"abstract": "An abstract with no identifier.", "identifier": ["x"]},
            "abstract": "An abstract with no identifier.",
            "abstract_inverted_index": {"An": [0], "abstract": [1]},
            "title": "No identifier",
        },
    ],
    ids=["not-a-dict", "empty", "no-abstract", "no-identifier"],
)
def test_a_record_that_cannot_be_grounded_or_identified_is_refused(
    name: str, record: object
) -> None:
    assert JSON_PARSERS[name](record, language="en") is None


def test_a_date_that_does_not_open_with_a_year_has_none() -> None:
    """A superscript is a digit to Python and a number to nothing."""
    date = "\u00b2\u2070\u00b2\u2074-01-01"

    assert _year_field({"createdDate": date}, "createdDate") is None
    assert springer_module._year({"publicationDate": date}) is None
    article = parse_xml("pubmed", f"<a><pub-date><year>{date[:4]}</year></pub-date></a>")
    assert pubmed_module._year(article) is None
