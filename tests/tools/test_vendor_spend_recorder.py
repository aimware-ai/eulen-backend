"""`DevelopmentSpend.record_vendor` — the offline half of §25.2's vendor shape (§18.9 Group D).

Three of the eight Group D activities buy vendor calls rather than tokens: §33.1 item 1's OCR
bake-off is billed per page, item 6's Exa and Firecrawl arms and item 7's Brave/Tavily
comparison per request. Every one of them used to report its spend in its own JSON and nothing
else, so `tools.ledger --report register` answered "what did the bake-off cost" with a zero.

What is pinned here is the arithmetic that makes the run report and the register agree, and the
one case where they honestly cannot: a run whose vendor nobody priced reports its units and
declines to total them, rather than printing a zero a reader would take for a cost.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import httpx2
import pytest

from eulen.accounts.events.activity import Activity, ActivityMisattributedError
from eulen.accounts.events.tinybird import CostEvent, CostLedgerStream, VendorMeasure
from eulen.accounts.pricing import catalog as catalog_module
from eulen.accounts.pricing.meter import Meter
from eulen.accounts.pricing.vendors import Vendor, VendorUnit
from tools.spend import DevelopmentSpend, Usage

CHAT_MODEL = "deepseek-ai/DeepSeek-V4-Flash-0731"

_CHAT_ENTRY = f"""
[[model]]
provider = "deepinfra"
model = "{CHAT_MODEL}"
service_tier = "standard"
kind = "chat"
effective_from = "2026-01-01T00:00:00Z"
input_per_million = "0.06"
cached_input_per_million = "0.015"
output_per_million = "0.18"
source = "test"
evidence = "test"
"""


def catalog(**per_thousand: str) -> Meter:
    """A catalog pricing the chat model and exactly the vendors named, per 1,000 units."""
    vendors = "".join(
        f"""
[[vendor]]
vendor = "{vendor}"
effective_from = "2026-01-01T00:00:00Z"
usd_per_1000 = "{rate}"
source = "test"
evidence = "test"
"""
        for vendor, rate in per_thousand.items()
    )
    parsed = catalog_module.parse("schema = 1\n" + _CHAT_ENTRY + vendors)
    return Meter(parsed, provider="deepinfra", service_tier="standard")


class CapturingStream(CostLedgerStream):
    def __init__(self) -> None:
        super().__init__(httpx2.AsyncClient(), api_url=None, token=None, datasource="unused")
        self.rows: list[CostEvent] = []

    async def record(self, *events: CostEvent) -> bool:
        self.rows.extend(events)
        return True


def recorder(
    stream: CostLedgerStream,
    *,
    activity: Activity = Activity.OCR_BAKEOFF,
    meter: Meter | None = None,
) -> DevelopmentSpend:
    return DevelopmentSpend(
        stream, meter if meter is not None else catalog(), activity=activity, model=CHAT_MODEL
    )


class TestRecordingAVendorCall:
    async def test_a_page_count_is_filed_against_the_activity(self) -> None:
        stream = CapturingStream()
        spend = recorder(
            stream,
            meter=catalog(azure_document_intelligence="10"),
        )

        await spend.record_vendor(Vendor.AZURE_DOCUMENT_INTELLIGENCE, 1_204)

        (row,) = stream.rows
        assert row.activity is Activity.OCR_BAKEOFF
        assert isinstance(row.measure, VendorMeasure)
        assert row.measure.unit is VendorUnit.PAGE
        assert row.real_cost_usd == Decimal("12.04")
        # No student, no reservation, no metered action — what a Group D row structurally is.
        assert (row.user_id, row.reservation_id, row.action) == (None, None, None)

    async def test_a_request_defaults_to_one_unit(self) -> None:
        """Most of these vendors bill per request, and a request is one of them."""
        stream = CapturingStream()

        await recorder(stream, activity=Activity.WEB_SEARCH_EVALUATION).record_vendor(Vendor.BRAVE)

        (row,) = stream.rows
        assert isinstance(row.measure, VendorMeasure)
        assert row.measure.units == 1

    async def test_a_call_that_consumed_nothing_is_not_recorded(self) -> None:
        stream = CapturingStream()

        assert await recorder(stream).record_vendor(Vendor.BRAVE, 0) is False
        assert stream.rows == []

    async def test_the_recorder_still_refuses_to_write_product(self) -> None:
        """§18.9's separation, unchanged by the second cost shape: a development recorder
        that could write `product` would let an experiment hide inside the product's cost."""
        with pytest.raises(ActivityMisattributedError):
            recorder(CapturingStream(), activity=Activity.PRODUCT)


class TestTheRunReport:
    async def test_both_cost_shapes_appear_in_one_report(self) -> None:
        """The OCR bake-off is the activity that spends in both, so its report has to hold
        both: pages against the hosted engine, tokens against the one on the inference route."""
        spend = recorder(
            CapturingStream(),
            meter=catalog(azure_document_intelligence="10"),
        )

        await spend.record_vendor(Vendor.AZURE_DOCUMENT_INTELLIGENCE, 86)
        await spend.record(Usage(input_tokens=1_000, output_tokens=200))

        report = spend.report()
        assert report["calls"] == 1 and report["vendor_calls"] == 1
        assert report["input_tokens"] == 1_000
        assert Decimal(report["vendor_cost_usd"]) == Decimal("0.86")
        (line,) = report["vendors"]
        line["real_cost_usd"] = str(Decimal(line["real_cost_usd"]).normalize())
        assert line == {
            "vendor": "azure_document_intelligence",
            "unit": "page",
            "units": 86,
            "calls": 1,
            "real_cost_usd": "0.86",
            "vendor_reported_usd": "0",
        }

    async def test_an_unpriced_vendor_reports_its_units_and_no_total(self) -> None:
        """**The honest refusal.** A total that silently omitted the unpriced half would be
        the same misleading zero one level up: a reader would take it for the run's cost."""
        spend = recorder(CapturingStream(), activity=Activity.WEB_SEARCH_EVALUATION)

        await spend.record_vendor(Vendor.BRAVE, 400)

        report = spend.report()
        assert report["vendor_cost_usd"] is None
        (line,) = report["vendors"]
        assert line["units"] == 400 and line["real_cost_usd"] is None

    async def test_a_vendor_that_prices_its_own_calls_needs_no_configured_rate(self) -> None:
        """Exa returns `costDollars.total` per response, so its line is complete on a
        deployment that has configured nothing — the invoice beats the belief about it."""
        spend = recorder(CapturingStream(), activity=Activity.PAPER_RETRIEVAL_COMPARISON)

        await spend.record_vendor(Vendor.EXA, reported_cost_usd=Decimal("0.0050"))
        await spend.record_vendor(Vendor.EXA, reported_cost_usd=Decimal("0.0030"))

        report = spend.report()
        assert report["vendor_cost_usd"] == "0.0080"
        (line,) = report["vendors"]
        assert line["vendor_reported_usd"] == "0.0080"

    async def test_a_vendor_that_prices_only_some_calls_is_totalled_correctly(self) -> None:
        """Unlikely and exactly the case one accumulator would get silently wrong: the
        reported dollars stand, and only the unreported units go through the rate."""
        spend = recorder(
            CapturingStream(),
            activity=Activity.PAPER_RETRIEVAL_COMPARISON,
            meter=catalog(exa="2"),
        )

        await spend.record_vendor(Vendor.EXA, 1, reported_cost_usd=Decimal("0.0050"))
        await spend.record_vendor(Vendor.EXA, 1)  # no figure from the vendor this time

        # $0.0050 reported + one request at $2.00 per 1,000 = $0.0070.
        assert Decimal(spend.report()["vendor_cost_usd"]) == Decimal("0.0070")

    async def test_a_mixed_run_with_one_unpriced_vendor_declines_the_total(self) -> None:
        spend = recorder(
            CapturingStream(),
            activity=Activity.PAPER_RETRIEVAL_COMPARISON,
            meter=catalog(exa="2"),
        )

        await spend.record_vendor(Vendor.EXA, 10)
        await spend.record_vendor(Vendor.FIRECRAWL, 10)

        report = spend.report()
        assert report["vendor_cost_usd"] is None
        # The priced line still carries its figure; only the total declines to exist, and
        # the lines are in `Vendor` declaration order so a reader gets a stable report.
        priced = {line["vendor"]: line["real_cost_usd"] for line in report["vendors"]}
        assert priced["firecrawl"] is None
        assert Decimal(priced["exa"]) == Decimal("0.02")
        assert [line["vendor"] for line in report["vendors"]] == [
            vendor.value for vendor in Vendor if vendor.value in priced
        ]

    async def test_a_report_is_emitted_whether_or_not_the_sink_was_configured(self) -> None:
        """§32.72's standing obligation: a run against an unconfigured Tinybird still has to
        be able to say what it spent."""
        unconfigured = CostLedgerStream(
            httpx2.AsyncClient(), api_url=None, token=None, datasource="unused"
        )
        spend = recorder(
            unconfigured,
            meter=catalog(azure_document_intelligence="10"),
        )

        await spend.record_vendor(Vendor.AZURE_DOCUMENT_INTELLIGENCE, 86)

        report: dict[str, Any] = spend.report()
        assert report["recorded_to_stream"] is False
        assert Decimal(report["vendor_cost_usd"]) == Decimal("0.86")
