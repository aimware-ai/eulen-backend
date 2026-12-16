"""Which retrieval rungs file vendor spend, and what they file (§18.9 Groups C and F).

§0.3 puts nothing in front of a provider except the credit service. Three rungs reach paid
providers — web search, the paper rung's Firecrawl index, and the academic stack's OpenAlex —
and each files what it bought: to the student's action it ran for, which is charged it
exactly, or as Eulen's where there is none.

The rules being pinned are the ones that decide whether the register is a measurement:

* a request the vendor answered is an invoice line, **including one that answered nothing**,
  where the vendor bills that way — and only one that returned results where it does not;
* a request the pacer refused never reached the vendor and is not one;
* a provider that bills nothing writes no row, so the register stays a list of costs;
* and a failed record never costs a student their rung.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import pytest

from eulen.accounts.pricing.vendors import Vendor
from eulen.knowledge.external.websearch import SearchMeter, SearchResult, WebSearchSource
from eulen.knowledge.models import CapabilityState
from eulen.knowledge.sources import SourceRequest
from tests.eulen.knowledge.external.conftest import RecordingCredits


@dataclass
class BillingSearch:
    """A discovery provider that answers under a vendor's real name.

    `test_websearch.StubSearch` is called `stub`, which `billed_as` correctly resolves to no
    vendor — a provider that costs nothing writes no row. A test about what gets billed has
    to name something that bills, and the name is the whole mechanism: it is the pacing
    table's identity and the ledger's wire value at once.
    """

    results: tuple[SearchResult, ...] = ()
    languages: list[str] = field(default_factory=list)
    vendor: str = "brave"

    @property
    def name(self) -> str:
        return self.vendor

    @property
    def bills_unanswered(self) -> bool:
        return self.vendor != "deepseek"

    def available(self) -> bool:
        return True

    async def search(
        self, query: str, *, language: str, limit: int, timeout: float
    ) -> tuple[SearchResult, ...]:
        self.languages.append(language)
        return self.results

    async def aclose(self) -> None:
        return None


class TestTheWebSearchRung:
    """Each discovery provider is recorded as its vendor bills it (§32.11, §32.110)."""

    @staticmethod
    def _source(provider: BillingSearch) -> WebSearchSource:
        from tests.eulen.knowledge.external.conftest import unpaced

        return WebSearchSource(
            providers=(provider,),
            ladder=None,  # type: ignore[arg-type]
            cache=None,  # type: ignore[arg-type]
            database=None,  # type: ignore[arg-type]
            reranker=None,  # type: ignore[arg-type]
            metering=RecordingCredits().as_service(),
            pacer=unpaced(),
            english_configuration="english",
            arabic_configuration="arabic",
        )

    async def test_a_discovery_call_the_vendor_answered_is_a_billed_use(self) -> None:
        """The rung collects what it bought for its own settlement, which charges the
        student's search exactly that (§18.6)."""
        from tests.eulen.knowledge.external.test_websearch import request

        meter = _meter(request(language="ar"))
        provider = BillingSearch()
        await self._source(provider)._discover(provider, meter.request, meter, _deadline())

        (use,) = meter.uses
        assert use.vendor is Vendor.BRAVE
        assert use.units == 1

    async def test_an_empty_result_set_is_still_a_billed_request(self) -> None:
        """A search that matched nothing is billed exactly as one that matched ten, so the
        unit is the request. Short-circuiting before the use would undercharge the vendor by
        every fruitless query — which is the query a student is most likely to repeat."""
        from tests.eulen.knowledge.external.test_websearch import request

        meter = _meter(request(language="en"))
        provider = BillingSearch()
        results = await self._source(provider)._discover(
            provider, meter.request, meter, _deadline()
        )

        assert results == ()
        assert len(meter.uses) == 1

    async def test_a_provider_that_bills_only_results_records_nothing_for_an_empty_search(
        self,
    ) -> None:
        """The chat provider's Search API bills a search that returned results and nothing for
        an empty one, so an empty search is no invoice line — and recording one would charge a
        student for a call that cost nothing."""
        from tests.eulen.knowledge.external.test_websearch import request

        meter = _meter(request(language="en"))
        provider = BillingSearch(vendor="deepseek")
        await self._source(provider)._discover(provider, meter.request, meter, _deadline())

        assert meter.uses == []

    async def test_a_provider_that_bills_only_results_records_one_that_returned_some(
        self,
    ) -> None:
        from tests.eulen.knowledge.external.test_websearch import request

        meter = _meter(request(language="en"))
        provider = BillingSearch(
            vendor="deepseek", results=(SearchResult(url="https://a.org/", title="A", snippet=""),)
        )
        await self._source(provider)._discover(provider, meter.request, meter, _deadline())

        (use,) = meter.uses
        assert use.vendor is Vendor.DEEPSEEK
        assert use.units == 1
        assert not use.estimated

    async def test_a_failed_search_at_a_provider_that_bills_only_results_is_not_estimated(
        self,
    ) -> None:
        """A server error at Brave may be on the invoice and is recorded as estimated; the same
        error at a provider that bills only answered searches is not."""
        from eulen.knowledge.external.websearch import WebSearchError
        from tests.eulen.knowledge.external.test_websearch import request

        class Failing(BillingSearch):
            async def search(
                self, query: str, *, language: str, limit: int, timeout: float
            ) -> tuple[SearchResult, ...]:
                raise WebSearchError(self.name, "HTTP 503", status=503)

        for vendor, recorded in (("deepseek", 0), ("brave", 1)):
            meter = _meter(request(language="en"))
            provider = Failing(vendor=vendor)
            with pytest.raises(WebSearchError):
                await self._source(provider)._discover(provider, meter.request, meter, _deadline())
            assert len(meter.uses) == recorded
            assert all(use.estimated for use in meter.uses)

    async def test_a_refused_request_is_not_a_billed_use(self) -> None:
        """A call that raised never produced an invoice line, so nothing is charged for it."""
        from tests.eulen.knowledge.external.test_websearch import request

        class Refusing(BillingSearch):
            async def search(
                self, query: str, *, language: str, limit: int, timeout: float
            ) -> tuple[SearchResult, ...]:
                raise ConnectionError("the vendor refused the request")

        meter = _meter(request(language="en"))
        provider = Refusing()
        with pytest.raises(ConnectionError):
            await self._source(provider)._discover(provider, meter.request, meter, _deadline())

        assert meter.uses == []


def _deadline() -> float:
    """A discovery deadline far enough out that no test here meets it."""
    return time.monotonic() + 30.0


def _meter(search: SourceRequest) -> SearchMeter:
    """A search's meter with nothing to hold against: `_consult` only records into it."""
    return SearchMeter(
        credits=None,  # type: ignore[arg-type]
        database=None,  # type: ignore[arg-type]
        request=search,
        reservation=None,  # type: ignore[arg-type]
    )


class TestThePaperRung:
    """Firecrawl bills in credits, and its research index bills none — measured at zero
    across 500 calls (`eval/launch/price_catalog_evidence.json`)."""

    async def test_the_free_research_index_records_no_spend(self) -> None:
        """Recording a call the vendor did not bill would invent spend in an append-only
        store; the invoice reconciliation is what would notice if it started to cost."""
        from tests.eulen.knowledge.external.test_papers import StubFirecrawl, request, rung

        ledger = RecordingCredits()
        source = rung(StubFirecrawl(hits=()), ledger=ledger)

        await source.search(request())

        assert ledger.vendor_calls == []

    async def test_a_pacing_refusal_reaches_the_vendor_and_records_nothing(self) -> None:
        """A call Eulen paced itself out of never left the harness, so it has no invoice
        line. Recording one would invent spend — the one direction §18.9's register cannot
        be corrected in, because the row is already in an append-only store."""
        from eulen.knowledge.external.language import LanguageResolver
        from eulen.knowledge.external.papers import PaperPassageSource
        from eulen.knowledge.rerank import NoReranker
        from tests.eulen.knowledge.external.test_papers import (
            StubFirecrawl,
            _AlwaysRefusesPacer,
            hit,
            request,
        )

        ledger = RecordingCredits()
        source = PaperPassageSource(
            firecrawl=StubFirecrawl(hits=(hit("p1"),)),  # type: ignore[arg-type]
            pacer=_AlwaysRefusesPacer(),  # type: ignore[arg-type]
            database=None,  # type: ignore[arg-type]
            metering=ledger.as_service(),
            reranker=NoReranker(),
            resolver=LanguageResolver(arabic_ratio=0.25),
            english_configuration="english",
            arabic_configuration="arabic",
            candidate_limit=20,
        )

        outcome = await source.search(request())

        assert outcome.state is CapabilityState.NOT_CHECKED
        assert ledger.vendor_calls == []


class TestTheAcademicStack:
    """OpenAlex bills $1 per 1,000 searches (§10.7.2); the other five providers are free."""

    async def test_only_the_billing_provider_writes_a_row(self) -> None:
        """Driven through `_fetch`, which is where the provider call and the row both are.

        `search` would additionally materialise candidates against Postgres, which this has
        no opinion about — and a test that needed a database to assert a billing rule would
        be skipped on exactly the machines where the rule is most likely to be edited.
        """
        from eulen.knowledge.external import plans, query
        from eulen.knowledge.external.academic import AcademicSource
        from eulen.knowledge.external.language import LanguageResolver
        from eulen.knowledge.rerank import NoReranker
        from tests.eulen.knowledge.external.test_hierarchy import (
            StubProvider,
            request,
            stub_pacer,
        )

        ledger = RecordingCredits()
        providers = (StubProvider("openalex"), StubProvider("arxiv"))
        source = AcademicSource(
            providers=list(providers),
            pacer=stub_pacer(*providers),
            database=None,  # type: ignore[arg-type]
            metering=ledger.as_service(),
            reranker=NoReranker(),
            resolver=LanguageResolver(arabic_ratio=0.25),
            english_configuration="english",
            arabic_configuration="arabic",
            candidate_limit=20,
        )
        # The production builders, so the shapes cannot drift from what the rung is handed.
        turn = request()
        plan = query.build(turn.query, language="en")
        for provider in providers:
            (policy,) = [
                candidate
                for candidate in (*plans.PRIMARY, *plans.PARKED)
                if candidate.provider == provider.name
            ] or [plans.PRIMARY[0]]
            await source._fetch(provider, plan, policy, turn, budget=5.0)

        # arXiv answered too, and wrote nothing: filing spend for a free provider would put
        # money in §18.9's register that nobody was charged.
        assert [call.vendor for call in ledger.vendor_calls] == [Vendor.OPENALEX]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("openalex", Vendor.OPENALEX),
        ("deepseek", Vendor.DEEPSEEK),
        ("firecrawl", Vendor.FIRECRAWL),
        ("brave", Vendor.BRAVE),
        ("tavily", Vendor.TAVILY),
        ("arxiv", None),
        ("crossref", None),
        ("doaj", None),
        ("pubmed", None),
        ("springer", None),
    ],
)
def test_every_paced_provider_either_bills_or_is_free_and_the_stack_knows_which(
    name: str, expected: Vendor | None
) -> None:
    """The table that decides whether a call becomes a row.

    Listed exhaustively rather than derived, because deriving it from `Vendor` would make
    this test agree with the code by construction. Five of the ten paced providers cost
    money; the other five are public APIs Eulen is merely polite to, and filing spend for
    one of those would put money in the register that nobody was charged.
    """
    from eulen.accounts.pricing.vendors import billed_as
    from eulen.knowledge.external.pacing import POLICIES

    assert name in POLICIES
    assert billed_as(name) is expected
