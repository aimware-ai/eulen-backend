"""The half of §25.2's ledger that is not tokens (§18.9 Groups C, D, F, §32.72).

**What was broken.** The cost ledger was built around one shape: a model call, measured in a
`usage` block and priced by `TokenRates`. Every other paid thing Eulen does — a page read by
Azure Document Intelligence, a Firecrawl request, a Brave or Tavily search, an OpenAlex query
— bills per call or per page and produces no token count, so none of them could be recorded at
all. `activity_totals` therefore answered "what did the OCR bake-off cost" with `0`, and the
zero meant *never recorded* while reading as *free*. §18.9 Group C calls book-library OCR the
largest single item on the platform-cost register, so the understatement was largest exactly
where the number mattered most.

These tests pin the properties that make the fix a measurement rather than a second filing
system: one row shape for both kinds of cost, dollars that sum across them, measures that do
not, an unpriced vendor that is visibly unpriced rather than visibly free, and history that
keeps meaning what it meant.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx2
import pytest

from config.base import AppSettings
from eulen.accounts.ledger import VendorRates, vendor_rates_from
from eulen.analytics.activity import Activity, ActivityMisattributedError
from eulen.analytics.tinybird import (
    CostEvent,
    CostKind,
    CostLedgerStream,
    TokenMeasure,
    UnpricedModelCallError,
    VendorMeasure,
)
from eulen.analytics.vendors import Vendor, VendorUnit, billed_as, unit_for
from eulen.knowledge.external.pacing import POLICIES

API_URL = "https://api.tinybird.example"
TOKEN = "p.test-token"
DATASOURCE = "eulen_cost_ledger"
AT = datetime(2026, 9, 21, 12, 0, tzinfo=UTC)


def stream(transport: httpx2.MockTransport, *, configured: bool = True) -> CostLedgerStream:
    return CostLedgerStream(
        httpx2.AsyncClient(transport=transport),
        api_url=API_URL if configured else None,
        token=TOKEN if configured else None,
        datasource=DATASOURCE,
    )


def rows_transport(rows: list[dict[str, object]]) -> httpx2.MockTransport:
    return httpx2.MockTransport(lambda _request: httpx2.Response(200, json={"data": rows}))


def vendor_row(**overrides: Any) -> CostEvent:
    fields: dict[str, Any] = {
        "occurred_at": AT,
        "purpose": "chat",
        "measure": VendorMeasure(vendor=Vendor.AZURE_DOCUMENT_INTELLIGENCE, units=80),
        "real_cost_usd": Decimal("0.8000000000"),
        "activity": Activity.OCR_BAKEOFF,
    }
    fields.update(overrides)
    return CostEvent(**fields)


# ------------------------------------------------------------------ the vendor taxonomy ---


class TestVendorTaxonomy:
    def test_every_vendor_declares_what_it_bills_in(self) -> None:
        """`unit_for` is a `match`, so a seventh vendor with no case is a type error — but
        a type error is only checked where someone runs the checker, and this is the
        runtime half of the same claim."""
        for vendor in Vendor:
            assert unit_for(vendor) in set(VendorUnit)

    def test_pages_and_requests_are_not_interchangeable(self) -> None:
        """The distinction the unit exists for: 1,204 of one is $12.04 and of the other is
        not, and a reader of the datasource cannot tell without the column."""
        assert unit_for(Vendor.AZURE_DOCUMENT_INTELLIGENCE) is VendorUnit.PAGE
        assert unit_for(Vendor.BRAVE) is VendorUnit.REQUEST

    def test_the_wire_values_match_the_pacing_table_wherever_both_know_a_vendor(self) -> None:
        """One identity, so a join is possible.

        The two sets are deliberately unequal — pacing covers paced *content* APIs, so it
        has no row for an OCR service and none for an evaluation-only vendor — but a vendor
        that was `firecrawl` to the pacer and something else to the ledger would be two
        vendors to anybody summing spend per provider.
        """
        shared = {vendor.value for vendor in Vendor} & set(POLICIES)
        assert shared == {"firecrawl", "openalex", "brave", "tavily"}
        for name in shared:
            assert billed_as(name) is Vendor(name)

    def test_a_free_provider_bills_as_no_vendor(self) -> None:
        """`None` means "this provider is free", not "unknown". Most of the retrieval
        boundary is public APIs Eulen is merely polite to, and a recorder that raised on
        one of those names would refuse to run against the majority of the stack."""
        assert billed_as("arxiv") is None
        assert billed_as("crossref") is None


# --------------------------------------------------------------------- the row's shape ---


class TestRowShape:
    def test_a_vendor_row_carries_its_vendor_unit_and_count_and_no_tokens(self) -> None:
        row = vendor_row().as_row()

        assert row["cost_kind"] == CostKind.VENDOR_CALL.value
        assert (row["vendor"], row["vendor_unit"], row["vendor_units"]) == (
            "azure_document_intelligence",
            "page",
            80,
        )
        # Not null: a columnar store sums these across a mixed population, and a null would
        # need a `coalesce` in every aggregate or would drop the row from one.
        assert (row["input_tokens"], row["cached_input_tokens"], row["output_tokens"]) == (0, 0, 0)

    def test_a_model_row_carries_its_tokens_and_no_vendor(self) -> None:
        row = CostEvent(
            occurred_at=AT,
            purpose="chat",
            measure=TokenMeasure(input_tokens=800, cached_input_tokens=100, output_tokens=700),
            real_cost_usd=Decimal("0.00019"),
        ).as_row()

        assert row["cost_kind"] == CostKind.MODEL_CALL.value
        assert (row["vendor"], row["vendor_unit"], row["vendor_units"]) == ("", "", 0)
        assert row["input_tokens"] == 800

    def test_the_unit_is_the_vendors_and_no_caller_can_pass_a_different_one(self) -> None:
        """A page filed as a request would understate §18.9 Group C by whatever a page
        costs, and it is the kind of mistake a hurried call site makes exactly once."""
        measure = VendorMeasure(vendor=Vendor.AZURE_DOCUMENT_INTELLIGENCE, units=3)
        assert measure.unit is VendorUnit.PAGE
        assert "unit" not in set(VendorMeasure.__dataclass_fields__)

    def test_both_shapes_serialise_through_one_row_with_one_set_of_columns(self) -> None:
        """§32.72's property, extended to the second cost shape: a reader cannot tell which
        path wrote a row, and no aggregate has to union two sources."""
        assert set(vendor_row().as_row()) == set(
            CostEvent(
                occurred_at=AT,
                purpose="chat",
                measure=TokenMeasure(input_tokens=1),
                real_cost_usd=Decimal("0.0001"),
            ).as_row()
        )

    def test_a_negative_unit_count_is_refused(self) -> None:
        """A call that was never made is not recorded at all, which is a different fact."""
        with pytest.raises(ValueError, match="cannot consume"):
            VendorMeasure(vendor=Vendor.BRAVE, units=-1)

    def test_a_model_call_cannot_be_unpriced(self) -> None:
        """`TokenRates` prices every `usage` block, so a null cost on a model row is a
        defect reporting itself as missing configuration."""
        with pytest.raises(UnpricedModelCallError):
            CostEvent(
                occurred_at=AT,
                purpose="chat",
                measure=TokenMeasure(input_tokens=1),
                real_cost_usd=None,
            )

    def test_a_student_attributed_vendor_row_still_cannot_claim_a_development_activity(
        self,
    ) -> None:
        """§32.72's invariant holds for the new shape too — it is enforced on the envelope,
        which is why adding a measure could not route around it."""
        with pytest.raises(ActivityMisattributedError):
            vendor_row(user_id="11111111-1111-1111-1111-111111111111")


# --------------------------------------------------------- unpriced is not free ----------


class TestUnpricedIsNotFree:
    def test_an_unpriced_vendor_row_reports_its_units_as_unpriced(self) -> None:
        row = vendor_row(
            measure=VendorMeasure(vendor=Vendor.FIRECRAWL, units=1_240), real_cost_usd=None
        ).as_row()

        assert row["vendor_units"] == 1_240
        assert row["unpriced_vendor_units"] == 1_240
        # The dollar column still sums, and it is understated by exactly the units above.
        assert row["real_cost_usd"] == "0"

    def test_a_vendor_that_is_genuinely_free_reports_a_measured_zero(self) -> None:
        """Azure's F0 tier allows 500 pages a month and bills nothing, and
        `eval/ocr/README.md` publishes a zero against it that is *not* the production
        figure. A measured zero and an unknown must not look alike."""
        row = vendor_row(real_cost_usd=Decimal(0)).as_row()

        assert row["real_cost_usd"] == "0"
        assert row["unpriced_vendor_units"] == 0

    def test_rates_distinguish_an_unset_price_from_a_free_tier(self) -> None:
        rates = VendorRates(
            {Vendor.AZURE_DOCUMENT_INTELLIGENCE: Decimal(0), Vendor.FIRECRAWL: None}
        )

        assert rates.cost_usd(Vendor.AZURE_DOCUMENT_INTELLIGENCE, 500) == Decimal(0)
        assert rates.cost_usd(Vendor.FIRECRAWL, 500) is None
        assert rates.prices(Vendor.AZURE_DOCUMENT_INTELLIGENCE)
        assert not rates.prices(Vendor.FIRECRAWL)

    def test_the_published_azure_rate_prices_a_page_count_the_way_azure_does(self) -> None:
        """$10 per 1,000 pages for `prebuilt-layout` on S0 — `eval/ocr/README.md`, and the
        figure §18.9 Group C carries. Arithmetic a reader can check against an invoice."""
        rates = VendorRates({Vendor.AZURE_DOCUMENT_INTELLIGENCE: Decimal("10.0")})

        assert rates.cost_usd(Vendor.AZURE_DOCUMENT_INTELLIGENCE, 1_204) == Decimal("12.0400000000")

    def test_the_configured_defaults_price_the_two_vendors_this_repository_can_source(
        self,
    ) -> None:
        """Only two: §8.3 forbids guesswork, and a plausible invented price would sum.

        Azure's $10/1,000 pages and OpenAlex's $1/1,000 searches are both stated in this
        repository with their sources. The rest are unset, and their spend is reported as
        unpriced units rather than as zero.
        """
        rates = vendor_rates_from(AppSettings())

        assert rates.prices(Vendor.AZURE_DOCUMENT_INTELLIGENCE)
        assert rates.prices(Vendor.OPENALEX)
        assert rates.cost_usd(Vendor.OPENALEX, 1_000) == Decimal("1.0000000000")
        assert not rates.prices(Vendor.FIRECRAWL)

    def test_every_vendor_has_a_configuration_field_even_where_it_is_unset(
        self,
    ) -> None:
        """A vendor missing from `vendor_rates_from` would price at `None` forever and
        report its spend as unpriced, which nobody would be alerted by — the quiet failure,
        so the mapping is exhaustive and this says so at runtime."""
        rates = vendor_rates_from(AppSettings())

        assert set(rates.per_thousand_units) == set(Vendor)


# --------------------------------------------------------------------- the aggregates ---


class TestAggregation:
    async def test_dollars_sum_across_both_shapes_and_measures_do_not(self) -> None:
        """ "How much did activity X cost" has one answer; "how many tokens" and "how many
        pages" are two questions about two populations."""
        totals = await stream(
            rows_transport(
                [
                    {
                        "activity": "ocr_bakeoff",
                        "model_calls": 4,
                        "input_tokens": 1_000,
                        "cached_input_tokens": 0,
                        "output_tokens": 200,
                        "vendor_calls": 86,
                        "vendor_units": 1_204,
                        "unpriced_vendor_units": 0,
                        "real_cost_usd": "12.0494",
                    }
                ]
            )
        ).activity_totals(since=date(2026, 9, 1), until=date(2026, 9, 21))

        (measured,) = totals
        assert measured.calls == 90
        assert measured.model_calls == 4 and measured.vendor_calls == 86
        assert measured.input_tokens == 1_000 and measured.vendor_units == 1_204
        assert measured.real_cost_usd == Decimal("12.0494")

    async def test_the_activity_aggregate_counts_each_shape_over_its_own_rows(self) -> None:
        """A vendor row carries zero tokens, so a plain `sum` would be right by coincidence.
        The restriction makes the column's meaning independent of that coincidence — and is
        what stops `model_calls` from counting page reads."""
        captured: dict[str, object] = {}

        def respond(request: httpx2.Request) -> httpx2.Response:
            captured["query"] = str(request.url.params.get("q"))
            return httpx2.Response(200, json={"data": []})

        await stream(httpx2.MockTransport(respond)).activity_totals(
            since=date(2026, 9, 1), until=date(2026, 9, 21)
        )

        query = str(captured["query"])
        assert "sumIf(input_tokens, (cost_kind = 'model_call' OR cost_kind = ''))" in query
        assert "countIf(cost_kind = 'vendor_call') AS vendor_calls" in query

    async def test_vendor_totals_decompose_an_activity_by_who_charged_for_it(self) -> None:
        """A bare dollar total is a figure to trust; pages at a published price is a figure
        to check."""
        totals = await stream(
            rows_transport(
                [
                    {
                        "activity": "ocr_bakeoff",
                        "vendor": "azure_document_intelligence",
                        "vendor_unit": "page",
                        "calls": 86,
                        "units": 1_204,
                        "unpriced_units": 0,
                        "real_cost_usd": "12.0400",
                    }
                ]
            )
        ).vendor_totals(since=date(2026, 9, 1), until=date(2026, 9, 21))

        (line,) = totals
        assert line.vendor is Vendor.AZURE_DOCUMENT_INTELLIGENCE
        assert line.unit is VendorUnit.PAGE
        assert line.units == 1_204
        assert line.real_cost_usd / line.units * 1000 == Decimal("10.000000000000000000000000000")

    async def test_an_unrecognised_vendor_is_skipped_rather_than_folded_into_a_known_one(
        self,
    ) -> None:
        """Same rule as `activity_totals`: a row from a newer build is not a row to
        misattribute to whichever vendor happens to sort first."""
        totals = await stream(
            rows_totals := rows_transport(
                [
                    {
                        "activity": "ocr_bakeoff",
                        "vendor": "some_future_vendor",
                        "vendor_unit": "page",
                        "calls": 9,
                        "units": 9,
                        "real_cost_usd": "9.9",
                    }
                ]
            )
        ).vendor_totals(since=date(2026, 9, 1), until=date(2026, 9, 21))
        assert rows_totals is not None

        assert totals == ()

    async def test_reconciliation_compares_only_the_population_postgres_holds(self) -> None:
        """`credit_ledger.real_cost_usd` is settled from `usage` blocks and nothing else — a
        web-search action's row carries no dollars at all, because §18.3 prices it by weight.
        Letting vendor rows into this side would guarantee a discrepancy on every run, which
        is how a reconciliation stops being read."""
        captured: dict[str, object] = {}

        def respond(request: httpx2.Request) -> httpx2.Response:
            captured["query"] = str(request.url.params.get("q"))
            return httpx2.Response(200, json={"data": []})

        await stream(httpx2.MockTransport(respond)).daily_totals(date(2026, 9, 21))

        assert "(cost_kind = 'model_call' OR cost_kind = '')" in str(captured["query"])

    async def test_the_auxiliary_coefficient_is_measured_over_model_calls_only(self) -> None:
        """§32.57 names the five purposes `w_aux` covers and every one is a model call. A
        web search the same turn caused is priced by §18.2's own separate weight, and letting
        it into `primary_cost_usd` would drag the measured coefficient down with spend it was
        never meant to describe."""
        captured: dict[str, object] = {}

        def respond(request: httpx2.Request) -> httpx2.Response:
            captured["query"] = str(request.url.params.get("q"))
            return httpx2.Response(200, json={"data": []})

        await stream(httpx2.MockTransport(respond)).auxiliary_share(
            since=date(2026, 9, 1),
            until=date(2026, 9, 21),
            auxiliary_purposes=frozenset({"router"}),
        )

        assert "(cost_kind = 'model_call' OR cost_kind = '')" in str(captured["query"])


# ------------------------------------------------------------- historical compatibility ---


class TestHistoricalRows:
    @pytest.mark.parametrize(
        "reader",
        ["activity_totals", "daily_totals", "auxiliary_share"],
    )
    async def test_every_model_call_reader_accepts_a_row_written_before_cost_kind_existed(
        self, reader: str
    ) -> None:
        """Tinybird backfills a new String column with the empty string, so every row the
        ledger wrote before this shipped has `cost_kind = ''` — and every one of them was a
        model call, because that was the only shape the ledger could hold.

        A predicate that accepted only `'model_call'` would turn a schema addition into a
        hole in the history it was meant to extend, and the hole would be invisible: the
        aggregates would simply return smaller numbers.
        """
        captured: dict[str, object] = {}

        def respond(request: httpx2.Request) -> httpx2.Response:
            captured["query"] = str(request.url.params.get("q"))
            return httpx2.Response(200, json={"data": []})

        sink = stream(httpx2.MockTransport(respond))
        if reader == "daily_totals":
            await sink.daily_totals(date(2026, 9, 21))
        elif reader == "activity_totals":
            await sink.activity_totals(since=date(2026, 9, 1), until=date(2026, 9, 21))
        else:
            await sink.auxiliary_share(
                since=date(2026, 9, 1),
                until=date(2026, 9, 21),
                auxiliary_purposes=frozenset({"router"}),
            )

        assert "cost_kind = ''" in str(captured["query"])

    def test_no_database_migration_is_needed_for_any_of_this(self) -> None:
        """§32.72 predicted this property and it still holds for the second cost shape.

        Vendor spend has no student, no metered action and no bucket, so it never reaches
        `credit_ledger`; `cost_kind`, `vendor`, `vendor_unit`, `vendor_units` and
        `unpriced_vendor_units` live only on the Tinybird stream, whose schema the Events
        API evolves on ingest. The assertion is that the Postgres ledger row still carries
        exactly the token columns it always did — if a vendor column had leaked into it,
        this would be a migration and the claim would be false.
        """
        from eulen.accounts.metering import CreditLedgerEntry

        columns = set(CreditLedgerEntry.__table__.columns.keys())
        assert {
            "usage_input_tokens",
            "usage_cached_input_tokens",
            "usage_output_tokens",
        } <= columns
        assert not {name for name in columns if "vendor" in name or "cost_kind" in name}
