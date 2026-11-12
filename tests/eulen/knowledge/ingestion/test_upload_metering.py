"""`UploadMetering`'s fixed points: the one-page hold, the file's bound, and the startup
refusal beside a billed engine the catalog cannot price (§18.3, §18.5).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import cast

import pytest

from eulen.accounts.credits import CreditService
from eulen.accounts.ledger import Reservation
from eulen.accounts.pricing.catalog import UnpricedVendorError, default_catalog
from eulen.accounts.pricing.meter import Meter
from eulen.accounts.pricing.units import charge_credits
from eulen.accounts.pricing.vendors import Vendor
from eulen.data.engine import Database
from eulen.knowledge.ingestion.azure_ocr import AZURE_DOCUMENT_INTELLIGENCE_ENGINE
from eulen.knowledge.ingestion.metering import UploadMetering, one_page_hold
from eulen.knowledge.ingestion.parsers import DocumentParseError
from eulen.knowledge.ingestion.pipeline import BillingBound
from eulen.knowledge.ingestion.transcribe import TRANSCRIPTION_ENGINE

NOW = datetime(2026, 10, 1, tzinfo=UTC)


class Credits:
    """The two reads the upload meter makes of the credit service, over the real catalog —
    or a catalog that prices no vendor at all."""

    def __init__(self, *, prices_vendors: bool = True) -> None:
        self.meter = Meter(
            default_catalog(),
            provider="deepseek",
            service_tier="standard",
            providers={"openai/whisper-large-v3-turbo": "openrouter"},
        )
        self._prices = prices_vendors

    def prices_vendor(self, vendor: Vendor, at: datetime) -> bool:
        return self._prices and self.meter.prices_vendor(vendor, at)

    def vendor_credits(self, vendor: Vendor, units: int, at: datetime) -> Decimal:
        return self.meter.price_vendor(vendor, units, at).credits


def meter(ocr_engine: str | None, *, prices_vendors: bool = True) -> UploadMetering:
    return UploadMetering(
        credits=cast("CreditService", Credits(prices_vendors=prices_vendors)),
        database=cast("Database", None),
        ocr_engine=ocr_engine,
        transcription_model="openai/whisper-large-v3-turbo",
    )


def test_an_upload_holds_one_billed_page_before_its_bytes_exist() -> None:
    service = cast("CreditService", Credits())
    assert one_page_hold(service, AZURE_DOCUMENT_INTELLIGENCE_ENGINE, NOW) == Decimal(10)
    # A local engine bills nothing per page; an upload still holds its embeddings' credit.
    assert one_page_hold(service, "rapidocr", NOW) == Decimal(1)
    assert one_page_hold(service, None, NOW) == Decimal(1)


def test_a_files_bound_prices_every_page_and_second_it_could_be_billed() -> None:
    upload = meter(AZURE_DOCUMENT_INTELLIGENCE_ENGINE)
    price = default_catalog().model_price(
        upload.credits.meter.key("openai/whisper-large-v3-turbo"), datetime.now(UTC)
    )

    assert upload.bound_credits(BillingBound(ocr_pages=12, audio_seconds=0)) == Decimal(120)
    assert upload.bound_credits(BillingBound(ocr_pages=0, audio_seconds=3_600)) == charge_credits(
        price.cost_usd_for_audio(3_600)
    )
    assert meter("rapidocr").bound_credits(BillingBound(ocr_pages=12, audio_seconds=0)) == 0


def test_a_process_refuses_to_run_a_billed_engine_it_cannot_price() -> None:
    """Every scan such an engine read would be either guessed at or given away (§18.3) —
    refused at startup, where both the API and the worker build the meter."""
    with pytest.raises(UnpricedVendorError):
        meter(AZURE_DOCUMENT_INTELLIGENCE_ENGINE, prices_vendors=False)
    meter("rapidocr", prices_vendors=False)  # a local engine bills nothing to price


def _reservation() -> Reservation:
    return cast("Reservation", SimpleNamespace(id=uuid.uuid4()))


def test_a_failed_transcription_files_what_its_attempts_may_have_cost_as_an_estimate() -> None:
    """§32.110: whether a `5xx` is billed cannot be told, so its seconds are on the record."""
    upload = meter(None)
    reservation = _reservation()

    upload.record_failure(
        reservation, DocumentParseError(TRANSCRIPTION_ENGINE, "down", estimated_units=120)
    )

    [use] = upload._billed[reservation.id].audio
    assert (use.seconds, use.estimated, use.model) == (120, True, "openai/whisper-large-v3-turbo")


def test_a_failed_scan_files_its_read_pages_and_its_unconfirmed_ones_apart() -> None:
    upload = meter(AZURE_DOCUMENT_INTELLIGENCE_ENGINE)
    reservation = _reservation()

    upload.record_failure(
        reservation,
        DocumentParseError(
            AZURE_DOCUMENT_INTELLIGENCE_ENGINE, "page 4", billed_units=3, estimated_units=1
        ),
    )

    uses = upload._billed[reservation.id].vendor
    assert [(use.units, use.estimated) for use in uses] == [(3, False), (1, True)]
