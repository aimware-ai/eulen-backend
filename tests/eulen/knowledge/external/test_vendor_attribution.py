"""Which retrieval rungs file vendor spend, and what they file (§18.9 Groups C and F).

§0.3 puts nothing in front of a provider except the credit service, and until §25.2 could hold
a vendor call that was only half true: the service metered the *student's* weight and the
vendor's own invoice reached nothing. Three rungs reach paid providers — web search, the paper
rung's Firecrawl index, and the academic stack's OpenAlex — and each now files what it bought.

The rules being pinned are the ones that decide whether the register is a measurement:

* a request the vendor answered is an invoice line, **including one that answered nothing**;
* a request the pacer refused never reached the vendor and is not one;
* a provider that bills nothing writes no row, so the register stays a list of costs;
* and a failed append never costs a student their rung.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from eulen.analytics.vendors import Vendor
from eulen.knowledge.external.websearch import SearchResult
from eulen.knowledge.models import CapabilityState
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

    @property
    def name(self) -> str:
        return "brave"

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
    """Brave and Tavily are billed per request, whichever §32.11 selected."""

    async def test_a_discovery_call_the_vendor_answered_is_recorded(self) -> None:
        from eulen.knowledge.external.websearch import WebSearchSource
        from tests.eulen.knowledge.external.test_websearch import request, unpaced

        ledger = RecordingCredits()
        source = WebSearchSource(
            provider=BillingSearch(),
            ladder=None,  # type: ignore[arg-type]
            cache=None,  # type: ignore[arg-type]
            database=None,  # type: ignore[arg-type]
            reranker=None,  # type: ignore[arg-type]
            metering=ledger.as_service(),
            pacer=unpaced(),
            english_configuration="english",
            arabic_configuration="arabic",
        )

        await source._consult(request(language="ar"), None)

        (call,) = ledger.vendor_calls
        assert call.vendor is Vendor.BRAVE
        assert call.units == 1

    async def test_an_empty_result_set_is_still_a_billed_request(self) -> None:
        """A search that matched nothing is billed exactly as one that matched ten, so the
        unit is the request. Short-circuiting before the row would understate the vendor by
        every fruitless query — which is the query a student is most likely to repeat."""
        from eulen.knowledge.external.websearch import WebSearchSource
        from tests.eulen.knowledge.external.test_websearch import request, unpaced

        ledger = RecordingCredits()
        empty = BillingSearch()
        source = WebSearchSource(
            provider=empty,
            ladder=None,  # type: ignore[arg-type]
            cache=None,  # type: ignore[arg-type]
            database=None,  # type: ignore[arg-type]
            reranker=None,  # type: ignore[arg-type]
            metering=ledger.as_service(),
            pacer=unpaced(),
            english_configuration="english",
            arabic_configuration="arabic",
        )

        passages = await source._consult(request(language="en"), None)

        assert passages == ()
        assert len(ledger.vendor_calls) == 1

    async def test_a_failed_append_never_costs_the_rung(self) -> None:
        """§32.44's posture: measuring the cost of work never gates the work. A dropped row
        is a gap in an aggregate; a raised exception would be an answer a student lost."""
        from eulen.knowledge.external.websearch import WebSearchSource
        from tests.eulen.knowledge.external.test_websearch import request, unpaced

        source = WebSearchSource(
            provider=BillingSearch(),
            ladder=None,  # type: ignore[arg-type]
            cache=None,  # type: ignore[arg-type]
            database=None,  # type: ignore[arg-type]
            reranker=None,  # type: ignore[arg-type]
            metering=RecordingCredits(fails=True).as_service(),
            pacer=unpaced(),
            english_configuration="english",
            arabic_configuration="arabic",
        )

        assert await source._consult(request(language="ar"), None) == ()


class TestThePaperRung:
    """Firecrawl bills per request, and this rung makes two kinds of them."""

    async def test_the_discovery_call_is_recorded(self) -> None:
        from tests.eulen.knowledge.external.test_papers import StubFirecrawl, request, rung

        ledger = RecordingCredits()
        source = rung(StubFirecrawl(hits=()), ledger=ledger)

        await source.search(request())

        assert [call.vendor for call in ledger.vendor_calls] == [Vendor.FIRECRAWL]

    async def test_a_pacing_refusal_reaches_the_vendor_and_records_nothing(self) -> None:
        """A call Eulen paced itself out of never left the harness, so it has no invoice
        line. Recording one would invent spend — the one direction §18.9's register cannot
        be corrected in, because the row is already in an append-only store."""
        from eulen.knowledge.external.language import LanguageVerifier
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
            verifier=LanguageVerifier(arabic_ratio=0.25),
            english_configuration="english",
            arabic_configuration="arabic",
            candidate_limit=20,
            relevance_floor=0.0,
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
        from eulen.knowledge.external.language import LanguageVerifier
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
            verifier=LanguageVerifier(arabic_ratio=0.25),
            english_configuration="english",
            arabic_configuration="arabic",
            candidate_limit=20,
            relevance_floor=0.0,
        )
        # The production builders, so the shapes cannot drift from what the rung is handed.
        turn = request()
        plan = query.build(turn.query, language="en")
        for provider in providers:
            (policy,) = [
                candidate
                for candidate in plans.plans_for("en")
                if candidate.provider == provider.name
            ] or [plans.plans_for("en")[0]]
            await source._fetch(provider, plan, policy, turn, budget=5.0)

        # arXiv answered too, and wrote nothing: filing spend for a free provider would put
        # money in §18.9's register that nobody was charged.
        assert [call.vendor for call in ledger.vendor_calls] == [Vendor.OPENALEX]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("openalex", Vendor.OPENALEX),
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
    this test agree with the code by construction. Four of the nine paced providers cost
    money; the other five are public APIs Eulen is merely polite to, and filing spend for
    one of those would put money in the register that nobody was charged.
    """
    from eulen.analytics.vendors import billed_as
    from eulen.knowledge.external.pacing import POLICIES

    assert name in POLICIES
    assert billed_as(name) is expected
