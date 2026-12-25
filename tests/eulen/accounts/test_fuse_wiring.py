"""The spend fuse, wired: every priced line feeds it, and every billed call site asks it.

`test_fuse.py` holds the fuse's own arithmetic. This holds the two halves of its wiring —
the one place spend is counted (`CreditService._publish`, through which every ledger line
and every platform call passes) and the places that ask before spending: the retrieval
pacer, the search meter, the metered inference path, the upload meter and the batch run.

Counters live in shared Redis, so counting is exercised on a far-future day, and the
refusals use a fuse that is simply closed — neither writes a counter today's traffic reads.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast

import pytest

from eulen.accounts.credits import CreditService
from eulen.accounts.fuse import SpendFuse
from eulen.accounts.ledger import Purpose, Reservation
from eulen.accounts.pricing.vendors import Vendor
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection
from eulen.inference.metered import MeteredInference, ProviderPausedError
from eulen.inference.structured import StructuredOutput
from eulen.knowledge.external.pacing import PacingRefusal, ProviderPacer
from eulen.knowledge.ingestion.pipeline import BillingBound
from tests.eulen.accounts.test_credits import metering, metering_settings, student

__all__ = ["metering", "metering_settings", "student"]  # fixtures this module requests

pytestmark = pytest.mark.usefixtures("database", "redis")

FAR_DAY = datetime(2099, 1, 1, 12, 0, tzinfo=UTC)
"""A UTC day no real traffic will ever count against."""


@dataclass
class ClosedFuse:
    """A fuse every account of which has reached its ceiling."""

    closed_accounts: frozenset[str]

    async def closed(self, account: str, at: datetime) -> bool:
        return account in self.closed_accounts

    async def spend(self, account: str, usd: Decimal, at: datetime) -> None:
        return None


def _close(metering: CreditService, *accounts: str) -> None:
    metering._fuse = cast("SpendFuse", ClosedFuse(frozenset(accounts)))


async def test_every_priced_call_is_counted_against_its_account(
    metering: CreditService,
) -> None:
    """A vendor call counts under its vendor, and a model call under the account that bills
    that model — the two shapes every line in the ledger takes."""
    from eulen.accounts.ledger import ModelCall

    before_brave = await _spent(metering, "brave")
    before_model = await _spent(
        metering, metering.model_account(metering.settings.inference_model or "")
    )

    await metering.record_vendor_call(
        vendor=Vendor.BRAVE, units=200, purpose=Purpose.CHAT, at=FAR_DAY
    )
    await metering.record_platform_call(
        purpose=Purpose.CHAT,
        call=ModelCall(
            purpose=Purpose.CHAT,
            model_requested=metering.settings.inference_model or "",
            model_served=metering.settings.inference_model,
            occurred_at=FAR_DAY,
            input_tokens=1_000_000,
        ),
        at=FAR_DAY,
    )

    assert await _spent(metering, "brave") - before_brave == Decimal(1)  # 200 x $0.005
    model_price = metering.model_price(FAR_DAY)
    assert await _spent(
        metering, metering.model_account(metering.settings.inference_model or "")
    ) - before_model == (model_price.cost_usd(input_tokens=1_000_000))


async def _spent(metering: CreditService, account: str) -> Decimal:
    raw = await metering.fuse._connection.client.get(metering.fuse._key(account, FAR_DAY))
    return Decimal(int(raw or 0)) / Decimal(1_000_000)


async def test_the_pacer_refuses_a_vendor_whose_account_is_closed(
    redis: RedisConnection,
) -> None:
    """Refused as `DAILY_BUDGET` before the rate is consulted — a vendor that is not billed
    (`crossref`) is never asked about."""
    pacer = ProviderPacer(redis, fuse=cast("SpendFuse", ClosedFuse(frozenset({"brave"}))))

    async with pacer.reserve("brave", timeout_seconds=1.0) as refused:
        assert not refused.allowed
        assert refused.refusal is PacingRefusal.DAILY_BUDGET
    async with pacer.reserve("crossref", timeout_seconds=1.0) as free:
        assert free.allowed


async def test_the_inference_path_refuses_while_the_providers_account_is_closed(
    metering: CreditService, database: Database, redis: RedisConnection
) -> None:
    """A `ProviderError` subclass, so every caller that fails honestly on an outage does
    here too — and raised before admission, so the circuit breaker never counts it."""
    from tests.eulen.inference.conftest import build_client
    from tests.eulen.inference.test_admission import controller

    _close(metering, metering.model_account(metering.settings.inference_model or ""))
    client = build_client()
    service = MeteredInference(
        database=database,
        metering=metering,
        admission=controller(redis, capacity=4),
        client=client,
        structured=StructuredOutput(client),
    )

    with pytest.raises(ProviderPausedError):
        async with service.platform():
            pass


async def test_no_vector_is_computed_while_the_account_it_bills_is_closed(
    metering: CreditService, student: uuid.UUID
) -> None:
    model = "qwen/qwen3-embedding-4b"
    _close(metering, metering.model_account(model))

    clearance = await metering.open_compute_call(
        user_id=student,
        reservation_id=uuid.uuid4(),
        model=model,
        estimated_input_tokens=100,
        now=datetime.now(UTC),
    )

    assert not clearance.allowed


async def test_an_upload_needing_a_closed_engine_is_paused(metering: CreditService) -> None:
    """Scanned pages need the OCR vendor and audio the inference provider; a file needing
    neither is never paused, whatever is closed."""
    from eulen.knowledge.ingestion.azure_ocr import AZURE_DOCUMENT_INTELLIGENCE_ENGINE
    from eulen.knowledge.ingestion.metering import UploadMetering

    upload = UploadMetering(
        credits=metering,
        database=cast("Database", None),
        ocr_engine=AZURE_DOCUMENT_INTELLIGENCE_ENGINE,
        transcription_model="openai/whisper-large-v3-turbo",
    )
    held = cast("Reservation", object())
    _close(metering, Vendor.AZURE_DOCUMENT_INTELLIGENCE.value)

    assert await upload.paused(held, BillingBound(ocr_pages=3, audio_seconds=0))
    assert not await upload.paused(held, BillingBound(ocr_pages=0, audio_seconds=60))
    assert not await upload.paused(held, BillingBound(ocr_pages=0, audio_seconds=0))
    assert not await upload.paused(None, BillingBound(ocr_pages=3, audio_seconds=0))

    _close(metering, metering.model_account("openai/whisper-large-v3-turbo"))
    assert await upload.paused(held, BillingBound(ocr_pages=0, audio_seconds=60))


async def test_a_search_never_holds_or_reaches_a_billed_read_whose_account_is_closed(
    metering: CreditService, student: uuid.UUID
) -> None:
    from eulen.knowledge.external.websearch import SearchMeter
    from tests.eulen.knowledge.external.test_websearch import request

    _close(metering, Vendor.FIRECRAWL.value)
    meter = SearchMeter(
        credits=metering,
        database=cast("Database", None),
        request=request(user_id=student),
        reservation=cast("object", None),  # type: ignore[arg-type]
    )

    assert not await meter.approve(Vendor.FIRECRAWL, 5)


async def test_a_book_library_run_stops_at_the_fuse_and_says_so(
    metering: CreditService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run is incremental by content hash, so stopping loses nothing: the next run
    ingests the rest."""
    from eulen.knowledge.ingestion.batch import BookLibraryIngestor

    _close(metering, metering.model_account("qwen/qwen3-embedding-4b"))

    ingestor = BookLibraryIngestor(
        database=cast("Database", None),
        storage=cast("object", None),  # type: ignore[arg-type]
        pipeline=cast("object", _Pipeline()),  # type: ignore[arg-type]
        manifest_key="ingest/manifest.jsonl",
        english_configuration="english",
        arabic_configuration="arabic",
        metering=metering,
        embedding_model="qwen/qwen3-embedding-4b",
    )

    async def one_entry(self: BookLibraryIngestor) -> tuple[object, ...]:
        return (type("Entry", (), {"document_id": uuid.uuid4()})(),)

    monkeypatch.setattr(BookLibraryIngestor, "_manifest", one_entry)

    report = await ingestor.run()

    assert report.paused
    assert report.as_log_fields()["ingest_paused"] == 1
    assert report.outcomes == []


class _Pipeline:
    ocr_engine_name = "rapidocr"
