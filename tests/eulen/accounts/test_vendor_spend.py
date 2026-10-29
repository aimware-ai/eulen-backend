"""`CreditService.record_vendor_call` — vendor spend no student caused (§18.9, §25.2).

A textbook's OCR pages, an evaluation run's searches: real cost Aimware bears, streamed with
no student. A vendor call a student's action made is charged through that action's ledger
lines instead (`record_use`, `settle`), so **this path touches no bucket and no ledger row**
— the invariant the tests below hold it to.

The rest pin what a row means: only billed calls, the vendor's own figure where it gives one,
the catalogued rate otherwise, and a `None` cost that survives all the way to the aggregate
instead of being flattened into a zero.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import httpx2
import pytest

from config.base import AppSettings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.events.tinybird import CostEvent, CostLedgerStream, VendorMeasure
from eulen.accounts.ledger import Purpose
from eulen.accounts.pricing.vendors import Vendor
from eulen.data.redis import RedisConnection

AT = datetime(2026, 9, 21, 12, 0, tzinfo=UTC)


class CapturingStream(CostLedgerStream):
    """The real stream, intercepted at its one append so the row can be read back."""

    def __init__(self) -> None:
        super().__init__(httpx2.AsyncClient(), api_url=None, token=None, datasource="unused")
        self.rows: list[CostEvent] = []

    async def record(self, *events: CostEvent) -> bool:
        self.rows.extend(events)
        return True


def service(stream: CostLedgerStream, settings: AppSettings) -> CreditService:
    """A service whose bucket engine and database are deliberately unusable.

    `record_vendor_call` moves no bucket and writes no ledger row by definition, so handing
    it working ones would only give it something it must not touch — and would make these
    tests unable to tell "did not touch" from "touched something that happened to be empty".
    The broker is unconfigured rather than absent: the spend fuse counts every call and fails
    open without one (`eulen.accounts.fuse`), while a bucket would still refuse.
    """
    unconfigured = RedisConnection(settings.model_copy(update={"redis_url": None}))
    return CreditService(
        settings,
        BucketEngine(unconfigured),
        stream,
        database=None,  # type: ignore[arg-type]
        overage_purchasable=False,
    )


@pytest.fixture
def settings() -> AppSettings:
    return AppSettings()


class TestWhatIsRecorded:
    async def test_a_billed_call_reaches_the_stream_with_its_vendor_and_units(
        self, settings: AppSettings
    ) -> None:
        stream = CapturingStream()

        await service(stream, settings).record_vendor_call(
            vendor=Vendor.AZURE_DOCUMENT_INTELLIGENCE,
            units=1_204,
            purpose=Purpose.CHAT,
            at=AT,
        )

        (row,) = stream.rows
        assert isinstance(row.measure, VendorMeasure)
        assert row.measure.vendor is Vendor.AZURE_DOCUMENT_INTELLIGENCE
        assert row.measure.units == 1_204
        # 1,204 pages at the catalogued S0 rate, $10 per 1,000.
        assert row.real_cost_usd == Decimal("12.04")
        assert row.price_version is not None

    async def test_a_platform_borne_call_carries_no_student(self, settings: AppSettings) -> None:
        """A textbook enters the shared corpus for everyone, so §18.9 gives its OCR to
        Aimware rather than to whichever student reads it first."""
        stream = CapturingStream()

        await service(stream, settings).record_vendor_call(
            vendor=Vendor.AZURE_DOCUMENT_INTELLIGENCE, units=80, purpose=Purpose.CHAT, at=AT
        )

        (row,) = stream.rows
        assert (row.user_id, row.reservation_id, row.action) == (None, None, None)

    async def test_a_call_that_consumed_nothing_is_not_recorded(
        self, settings: AppSettings
    ) -> None:
        """A zero-unit row would inflate the call count with calls nobody was billed for,
        and the call count is the one measure in `VendorTotals` with no other correction."""
        stream = CapturingStream()

        await service(stream, settings).record_vendor_call(
            vendor=Vendor.BRAVE, units=0, purpose=Purpose.CHAT, at=AT
        )

        assert stream.rows == []


class TestPricing:
    async def test_an_uncatalogued_vendor_is_recorded_unpriced(self, settings: AppSettings) -> None:
        """The defect this whole shape exists to remove, at the point it would be
        reintroduced: the units are real and the cost is unknown, and flattening the second
        into a zero would report unmeasured spend as free spend."""
        stream = CapturingStream()

        await service(stream, settings).record_vendor_call(
            vendor=Vendor.FIRECRAWL, units=1_240, purpose=Purpose.CHAT, at=AT
        )

        (row,) = stream.rows
        assert row.real_cost_usd is None
        assert row.as_row()["unpriced_vendor_units"] == 1_240

    async def test_a_vendor_that_reports_its_own_charge_is_taken_at_its_word(
        self, settings: AppSettings
    ) -> None:
        """Exa returns `costDollars.total` on every response. That figure is the invoice; a
        configured rate is this deployment's belief about the invoice. Same rule the token
        half follows with a `usage` block — reported, not estimated.
        """
        stream = CapturingStream()

        await service(stream, settings).record_vendor_call(
            vendor=Vendor.EXA,
            units=1,
            purpose=Purpose.CHAT,
            at=AT,
            reported_cost_usd=Decimal("0.0050"),
        )

        (row,) = stream.rows
        assert row.real_cost_usd == Decimal("0.0050")
        assert row.as_row()["unpriced_vendor_units"] == 0

    async def test_a_reported_charge_overrides_a_configured_rate(
        self, settings: AppSettings
    ) -> None:
        """Both available is the case where the rule has to be stated: the vendor knows what
        it charged and the catalog is only this deployment's belief about it."""
        stream = CapturingStream()

        await service(stream, settings).record_vendor_call(
            vendor=Vendor.AZURE_DOCUMENT_INTELLIGENCE,
            units=1_000,
            purpose=Purpose.CHAT,
            at=AT,
            reported_cost_usd=Decimal("7.5000"),
        )

        (row,) = stream.rows
        assert row.real_cost_usd == Decimal("7.5000")  # not the $10.00 the rate would give


class TestItChangesNoBucket:
    async def test_recording_vendor_spend_moves_no_bucket_and_writes_no_row(
        self, settings: AppSettings
    ) -> None:
        """The service is built with no Redis connection and no database, so any bucket or
        ledger operation would raise. Completing without raising is the assertion."""
        stream = CapturingStream()

        await service(stream, settings).record_vendor_call(
            vendor=Vendor.TAVILY, units=1, purpose=Purpose.CHAT, at=AT
        )

        assert len(stream.rows) == 1
