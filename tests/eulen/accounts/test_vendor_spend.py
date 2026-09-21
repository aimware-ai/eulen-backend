"""`CreditService.record_vendor_call` — the in-application half of §25.2's vendor shape.

**The invariant that matters most is the one about buckets.** §18.2 and §18.3 already decide
what a student pays for a web-search call: a fixed weight against a separate quota, settled at
that weight because there are no tokens to reconcile. Recording what the *vendor* charged
Aimware is a different fact, and the whole design rests on it changing nothing about the first.
A method that moved a bucket here would be repricing a `[DECIDED]` model under cover of
measuring it.

The rest pin what a row means: only billed calls, the vendor's own figure where it gives one,
and a `None` cost that survives all the way to the aggregate instead of being flattened into a
zero.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import httpx2
import pytest

from config.base import AppSettings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import Action
from eulen.analytics.activity import Activity, ActivityMisattributedError
from eulen.analytics.tinybird import CostEvent, CostLedgerStream, VendorMeasure
from eulen.analytics.vendors import Vendor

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
    """A service whose bucket engine is deliberately unusable.

    `record_vendor_call` moves no bucket by definition, so handing it a working engine would
    only give it something it must not touch — and would make this test unable to tell the
    difference between "did not move a bucket" and "moved one that happened to be empty".
    """
    return CreditService(
        settings,
        BucketEngine(None),  # type: ignore[arg-type]
        stream,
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
        # 1,204 pages at Azure S0's published $10 per 1,000 (`eval/ocr/README.md`).
        assert row.real_cost_usd == Decimal("12.0400000000")

    async def test_a_turns_call_carries_the_student_and_the_reservation_it_settled_under(
        self, settings: AppSettings
    ) -> None:
        """§18.9's attribution rule, made readable against the same reservation §18.3's
        weight settled under — without changing what that weight charged."""
        stream = CapturingStream()
        user, reservation = uuid.uuid4(), uuid.uuid4()

        await service(stream, settings).record_vendor_call(
            vendor=Vendor.BRAVE,
            units=1,
            purpose=Purpose.CHAT,
            at=AT,
            user_id=user,
            reservation_id=reservation,
            action=Action.WEB_SEARCH_CALL,
        )

        (row,) = stream.rows
        assert row.user_id == str(user)
        assert row.reservation_id == str(reservation)
        assert row.action == Action.WEB_SEARCH_CALL.value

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
    async def test_a_vendor_with_no_configured_rate_is_recorded_unpriced(
        self, settings: AppSettings
    ) -> None:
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
        it charged and the configuration only guesses."""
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
    async def test_recording_vendor_spend_moves_no_bucket(self, settings: AppSettings) -> None:
        """**The invariant the whole design rests on.**

        The service is built with `BucketEngine(None)`, so any bucket operation would raise
        on a `None` connection. Completing without raising is the assertion: measuring what a
        vendor charged Aimware cannot reprice what §18.2 and §18.3 charge a student.
        """
        stream = CapturingStream()

        await service(stream, settings).record_vendor_call(
            vendor=Vendor.TAVILY,
            units=1,
            purpose=Purpose.CHAT,
            at=AT,
            user_id=uuid.uuid4(),
            reservation_id=uuid.uuid4(),
            action=Action.WEB_SEARCH_CALL,
        )

        assert len(stream.rows) == 1

    async def test_a_student_attributed_vendor_row_cannot_claim_a_development_activity(
        self, settings: AppSettings
    ) -> None:
        """§32.72's invariant reaches the new shape through the same choke point, so the
        recording path did not have to remember it."""
        stream = CapturingStream()

        with pytest.raises(ActivityMisattributedError):
            await service(stream, settings).record_vendor_call(
                vendor=Vendor.BRAVE,
                units=1,
                purpose=Purpose.CHAT,
                at=AT,
                activity=Activity.WEB_SEARCH_EVALUATION,
                user_id=uuid.uuid4(),
            )
