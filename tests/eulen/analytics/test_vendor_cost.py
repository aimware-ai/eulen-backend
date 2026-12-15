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
from typing import Any, Final

import httpx2
import pytest

from eulen.accounts.events.activity import Activity, ActivityMisattributedError
from eulen.accounts.events.tinybird import (
    CostEvent,
    CostKind,
    CostLedgerStream,
    TokenMeasure,
    UnpricedModelCallError,
    VendorMeasure,
)
from eulen.accounts.pricing.catalog import UnpricedVendorError, default_catalog
from eulen.accounts.pricing.vendors import Vendor, VendorUnit, billed_as, unit_for
from eulen.knowledge.external.pacing import POLICIES

API_URL = "https://api.tinybird.example"

TURN_ACTIONS: Final = frozenset({"medium_reasoning_message"})
"""One message-dial action stands in for the turn actions: the report only asks whether a
reservation is a turn, and the build's real set is `MESSAGE_DIAL` itself."""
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
        assert shared == {"firecrawl", "openalex", "deepseek", "brave", "tavily"}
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

    def test_an_uncatalogued_vendor_is_unpriced_not_free(self) -> None:
        """Exa has no catalogued price, so its spend is recorded as units with no dollars —
        never as a zero that would read as free (§8.3 forbids the guess)."""
        catalog = default_catalog()
        now = datetime.now(UTC)

        assert not catalog.prices_vendor(Vendor.EXA, now)
        with pytest.raises(UnpricedVendorError):
            catalog.vendor_price(Vendor.EXA, now)

    def test_the_catalogued_azure_rate_prices_a_page_count_the_way_azure_does(self) -> None:
        """$10 per 1,000 pages for `prebuilt-layout` on S0 — the figure §18.9 Group C
        carries. Arithmetic a reader can check against an invoice."""
        price = default_catalog().vendor_price(
            Vendor.AZURE_DOCUMENT_INTELLIGENCE, datetime.now(UTC)
        )

        assert price.cost_usd(1_204) == Decimal("12.04")

    def test_the_catalog_prices_the_vendors_this_repository_can_source(self) -> None:
        """Every vendor the product calls is priced, each with its evidence
        (`eval/launch/price_catalog_evidence.json`) and in its own billing unit; only the
        evaluation-only Exa is not, and the product never calls it."""
        catalog = default_catalog()
        now = datetime.now(UTC)

        assert {vendor for vendor in Vendor if not catalog.prices_vendor(vendor, now)} == {
            Vendor.EXA
        }
        assert catalog.vendor_price(Vendor.OPENALEX, now).cost_usd(1_000) == Decimal(1)
        # Firecrawl's price follows the account's plan, so it is asserted on the two sides of the
        # entry that moved it rather than at `now`, which a later entry would silently change:
        # Hobby's $5 per 1,000 extra credits until 2026-10-08, the Standard plan's $2.50 from it.
        before = datetime(2026, 10, 7, tzinfo=UTC)
        after = datetime(2026, 10, 8, tzinfo=UTC)
        assert catalog.vendor_price(Vendor.FIRECRAWL, before).cost_usd(1_000) == Decimal(5)
        assert catalog.vendor_price(Vendor.FIRECRAWL, after).cost_usd(1_000) == Decimal("2.5")
        assert catalog.vendor_price(Vendor.TAVILY, now).cost_usd(1) == Decimal("0.008")
        assert catalog.vendor_price(Vendor.HOSTED_BROWSER, now).cost_usd(60) == Decimal("0.12")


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

        assert totals is not None
        (measured,) = totals.classified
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
        assert "countIf(cost_kind = 'transcription') AS transcription_calls" in query
        assert "sumIf(audio_seconds, cost_kind = 'transcription') AS audio_seconds" in query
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

        assert totals is not None, "the transport answered, so this read cannot be unmeasured"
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
        """`ledger_lines` holds every cost a student's action caused — model calls, vendor
        calls and transcription alike — and nothing without a student. So the stream's side
        is every user-attributed row, whatever its shape, and no platform row: anything else
        would guarantee a discrepancy on every run, which is how a reconciliation stops
        being read."""
        captured: dict[str, object] = {}

        def respond(request: httpx2.Request) -> httpx2.Response:
            captured["query"] = str(request.url.params.get("q"))
            return httpx2.Response(200, json={"data": []})

        await stream(httpx2.MockTransport(respond)).daily_totals(date(2026, 9, 21))

        assert "user_id IS NOT NULL" in str(captured["query"])
        assert "cost_kind" not in str(captured["query"])

    async def test_the_auxiliary_coefficient_is_measured_over_model_calls_only(self) -> None:
        """§32.57 names the five auxiliary purposes and every one is a model call. A web
        search the same turn caused is a different measure, and letting it into
        `primary_cost_usd` would drag the measured share down with spend it was never meant
        to describe."""
        captured: dict[str, object] = {}

        def respond(request: httpx2.Request) -> httpx2.Response:
            captured["query"] = str(request.url.params.get("q"))
            return httpx2.Response(200, json={"data": []})

        await stream(httpx2.MockTransport(respond)).auxiliary_share(
            since=date(2026, 9, 1),
            until=date(2026, 9, 21),
            auxiliary_purposes=frozenset({"router"}),
            turn_actions=TURN_ACTIONS,
        )

        assert "(cost_kind = 'model_call' OR cost_kind = '')" in str(captured["query"])

    async def test_the_three_buckets_are_one_partition(self) -> None:
        """A row is auxiliary by purpose first; what is left is post-turn work or the answer.

        The distinction is the architecture's, not this report's: `auxiliary` is the five
        purposes §9.4 rule 2 enumerates, and the memory embedding cannot join them — it is
        `embedding`, a ComputePurpose. So it is counted in its own bucket rather than
        relabelled, and the bucket is written once and interpolated into every aggregate,
        which is what makes a title row (an auxiliary purpose *and* charged post-turn) land in
        exactly one of the three sums."""
        captured: dict[str, object] = {}

        def respond(request: httpx2.Request) -> httpx2.Response:
            captured["query"] = str(request.url.params.get("q"))
            return httpx2.Response(200, json={"data": []})

        await stream(httpx2.MockTransport(respond)).auxiliary_share(
            since=date(2026, 9, 1),
            until=date(2026, 9, 21),
            auxiliary_purposes=frozenset({"router", "title"}),
            turn_actions=TURN_ACTIONS,
        )

        query = str(captured["query"])
        bucket = "multiIf(purpose IN ('router', 'title'), 1, coalesce(post_turn, 0) = 1, 2, 3)"
        assert f"{bucket} = 1) AS auxiliary_cost_usd" in query
        assert f"countIf({bucket} = 1) AS auxiliary_calls" in query
        assert f"{bucket} = 2) AS post_turn_cost_usd" in query
        assert f"countIf({bucket} = 2) AS post_turn_calls" in query
        assert f"{bucket} = 3) AS primary_cost_usd" in query

    async def test_absorbed_calls_are_not_part_of_the_students_charge(self) -> None:
        """A post-turn line on a released turn, and a discarded structured retry, both keep
        their `user_id` and `reservation_id` — so the turn-id filters alone would report
        Eulen's own failure as the student's overhead. `attribution` is what says who paid;
        rows written before it existed backfill empty and are kept, as `cost_kind`'s own
        predicate keeps its history."""
        captured: dict[str, object] = {}

        def respond(request: httpx2.Request) -> httpx2.Response:
            captured["query"] = str(request.url.params.get("q"))
            return httpx2.Response(200, json={"data": []})

        await stream(httpx2.MockTransport(respond)).auxiliary_share(
            since=date(2026, 9, 1),
            until=date(2026, 9, 21),
            auxiliary_purposes=frozenset({"title"}),
            turn_actions=TURN_ACTIONS,
        )

        assert "AND attribution != 'platform'" in str(captured["query"])

    async def test_a_share_with_no_purposes_counts_post_turn_work_alone(self) -> None:
        """The parameter is the purpose half of the classification, not the whole of it. An
        empty set therefore asks for post-turn work and nothing else, rather than building an
        `IN ()` that the store would reject."""
        captured: dict[str, object] = {}

        def respond(request: httpx2.Request) -> httpx2.Response:
            captured["query"] = str(request.url.params.get("q"))
            return httpx2.Response(200, json={"data": []})

        await stream(httpx2.MockTransport(respond)).auxiliary_share(
            since=date(2026, 9, 1),
            until=date(2026, 9, 21),
            auxiliary_purposes=frozenset(),
            turn_actions=TURN_ACTIONS,
        )

        query = str(captured["query"])
        assert "multiIf(coalesce(post_turn, 0) = 1, 2, 3)" in query
        assert "purpose IN ()" not in query

    async def test_the_share_is_over_turns_and_not_every_reservation(self) -> None:
        """`countDistinct(reservation_id)` over every student-attributed reservation counts a
        memory-panel embedding, a library indexing run and a writer draft as turns. None is
        one, and none is overhead *of* one — so `turns`, `auxiliary_calls_per_turn` and the
        share itself would all move as unrelated features were used.

        The filter is on `action`, which post-turn rows inherit from their turn
        (`_stream_lines(written, entry.action, …)`), so the judge, the title and both
        embeddings stay counted against the message that caused them."""
        captured: dict[str, object] = {}

        def respond(request: httpx2.Request) -> httpx2.Response:
            captured["query"] = str(request.url.params.get("q"))
            return httpx2.Response(200, json={"data": []})

        await stream(httpx2.MockTransport(respond)).auxiliary_share(
            since=date(2026, 9, 1),
            until=date(2026, 9, 21),
            auxiliary_purposes=frozenset({"title"}),
            turn_actions=TURN_ACTIONS,
        )

        assert "AND action IN ('medium_reasoning_message')" in str(captured["query"])

    async def test_a_share_without_turn_actions_is_refused(self) -> None:
        """An empty set names no reservation as a turn, so the query would return a share of
        nothing and the report would label it `turns` anyway. Refused at the call rather than
        answered with a figure that describes something else."""
        sink = stream(httpx2.MockTransport(lambda _request: httpx2.Response(200, json={})))

        with pytest.raises(ValueError, match="no turn actions were given"):
            await sink.auxiliary_share(
                since=date(2026, 9, 1),
                until=date(2026, 9, 21),
                auxiliary_purposes=frozenset({"title"}),
                turn_actions=frozenset(),
            )


# ------------------------------------------------------------- historical compatibility ---


class TestHistoricalRows:
    @pytest.mark.parametrize(
        "reader",
        ["activity_totals", "auxiliary_share"],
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
        if reader == "activity_totals":
            await sink.activity_totals(since=date(2026, 9, 1), until=date(2026, 9, 21))
        else:
            await sink.auxiliary_share(
                since=date(2026, 9, 1),
                until=date(2026, 9, 21),
                auxiliary_purposes=frozenset({"router"}),
                turn_actions=TURN_ACTIONS,
            )

        assert "cost_kind = ''" in str(captured["query"])

    def test_an_actions_row_is_its_account_and_its_lines_are_the_detail(self) -> None:
        """An action's `credit_ledger` row states what it held and was charged; what each
        cost consumed — tokens, a vendor's units, seconds of audio — is on its
        `ledger_lines`, one per cost. A vendor column on the action's row would be a second,
        summarised copy of a fact its lines already hold exactly."""
        from eulen.accounts.metering import CreditLedgerEntry, LedgerLine

        action = set(CreditLedgerEntry.__table__.columns.keys())
        lines = set(LedgerLine.__table__.columns.keys())
        assert not {name for name in action if "vendor" in name or "kind" in name}
        assert {"kind", "vendor", "units", "audio_seconds", "price_version"} <= lines
