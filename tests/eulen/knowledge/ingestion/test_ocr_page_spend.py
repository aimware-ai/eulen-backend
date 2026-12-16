"""OCR pages as an invoice line (§18.9 Group C, §25.2).

**§18.9 Group C calls book-library OCR "the largest single item on the platform-cost
register", and the register reported it as zero.** Not because it was free — §10.3.4's
acceptance gate deliberately selected a hosted engine billed per page — but because the cost
ledger had no shape that could hold a page. `BatchReport.ocr_pages` counted them into a run
log, which no `GROUP BY` can reach, and `activity_totals` returned a zero that meant *never
recorded* and read as *free*.

What is pinned here is the three-way distinction the recording depends on: a hosted engine's
pages are money, a local engine's pages are CPU on hardware already paid for, and a born-digital
document's zero pages are neither. Getting the second wrong would invent spend; getting the
first wrong is what was happening.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, cast

import pytest

from eulen.accounts.credits import CreditService
from eulen.accounts.events.activity import Activity
from eulen.accounts.ledger import Purpose, Reservation
from eulen.accounts.metering import Action, Pool
from eulen.accounts.pricing.vendors import Vendor
from eulen.accounts.subscriptions import Subscription
from eulen.data.engine import Database
from eulen.knowledge.ingestion.azure_ocr import AZURE_DOCUMENT_INTELLIGENCE_ENGINE
from eulen.knowledge.ingestion.batch import BookLibraryIngestor
from eulen.knowledge.ingestion.deepseek_ocr import DEEPSEEK_OCR_ENGINE
from eulen.knowledge.ingestion.metering import UploadMetering
from eulen.knowledge.ingestion.parsers import DocumentParseError, ParsedDocument
from eulen.knowledge.ingestion.pipeline import Extraction
from eulen.knowledge.ingestion.registry import AcceptedType
from eulen.knowledge.ingestion.runtime import BILLED_OCR_ENGINES, OCR_ENGINES


@dataclass
class RecordingCredits:
    """Remembers the vendor calls filed against it. See the rung conftest for the rationale."""

    calls: list[tuple[Vendor, int]] = field(default_factory=list)
    fails: bool = False

    async def record_vendor_call(
        self,
        *,
        vendor: Vendor,
        units: int,
        purpose: Purpose,
        at: datetime,
        activity: Activity = Activity.PRODUCT,
        reported_cost_usd: object = None,
        user_id: uuid.UUID | None = None,
        reservation_id: uuid.UUID | None = None,
        action: Action | None = None,
    ) -> None:
        if self.fails:
            raise RuntimeError("the cost stream is unreachable")
        self.calls.append((vendor, units))

    def as_service(self) -> CreditService:
        return cast("CreditService", self)


def ingestor(ledger: RecordingCredits) -> BookLibraryIngestor:
    return BookLibraryIngestor(
        database=cast("object", None),  # type: ignore[arg-type]
        storage=cast("object", None),  # type: ignore[arg-type]
        pipeline=cast("object", None),  # type: ignore[arg-type]
        manifest_key="manifest.json",
        english_configuration="english",
        arabic_configuration="arabic",
        metering=ledger.as_service(),
    )


class TestWhichEnginesBill:
    def test_exactly_the_two_hosted_engines_of_the_five_bill(self) -> None:
        """The asymmetry the whole mapping exists for. Three run on hardware the ingestion
        image already pays for; carrying their pages as money would overstate the register
        in the one direction it is otherwise careful never to move."""
        assert set(BILLED_OCR_ENGINES) == {AZURE_DOCUMENT_INTELLIGENCE_ENGINE, DEEPSEEK_OCR_ENGINE}
        assert set(BILLED_OCR_ENGINES) < OCR_ENGINES

    def test_engine_names_and_vendor_wire_values_are_separate_identities(self) -> None:
        """Two namespaces on purpose: an engine is an adapter this build implements, a
        vendor is somebody who sends an invoice. They are disjoint even for the one pairing
        that exists — `azure-document-intelligence` against `azure_document_intelligence` —
        so a lookup that assumed they were the same string would resolve nothing, silently,
        and file no spend at all."""
        assert not OCR_ENGINES & {vendor.value for vendor in Vendor}
        assert BILLED_OCR_ENGINES[AZURE_DOCUMENT_INTELLIGENCE_ENGINE] is (
            Vendor.AZURE_DOCUMENT_INTELLIGENCE
        )
        assert BILLED_OCR_ENGINES[DEEPSEEK_OCR_ENGINE] is Vendor.DEEPSEEK_OCR


class TestTheBookLibrary:
    async def test_a_hosted_engines_pages_are_filed_as_vendor_units(self) -> None:
        ledger = RecordingCredits()

        await ingestor(ledger)._record_ocr_units(AZURE_DOCUMENT_INTELLIGENCE_ENGINE, 300)

        assert ledger.calls == [(Vendor.AZURE_DOCUMENT_INTELLIGENCE, 300)]

    async def test_a_local_engines_pages_are_filed_as_nothing(self) -> None:
        """Its marginal cost is CPU, which `eval/ocr/README.md` prices at a measured zero.
        Recording it would put money in the register nobody was charged."""
        ledger = RecordingCredits()

        await ingestor(ledger)._record_ocr_units("rapidocr", 3)

        assert ledger.calls == []

    async def test_a_born_digital_document_files_nothing(self) -> None:
        """§10.3.2's own assertion, now with money behind it: a document that consumed no
        OCR budget consumed none, and a zero-unit row would inflate the call count."""
        ledger = RecordingCredits()

        await ingestor(ledger)._record_ocr_units("", 0)

        assert ledger.calls == []

    async def test_a_failed_append_never_fails_the_ingestion(self) -> None:
        """§32.44: a batch run that has already parsed a textbook does not lose it to an
        analytics append."""
        await ingestor(RecordingCredits(fails=True))._record_ocr_units(
            AZURE_DOCUMENT_INTELLIGENCE_ENGINE, 2
        )

    async def test_a_run_with_no_recorder_records_nothing_and_does_not_raise(self) -> None:
        """`tools/pixel_retrieval.py` builds an ingestor with no metering on purpose. Its
        pages still reach `BatchReport`, which is what that harness reads."""
        unmetered = BookLibraryIngestor(
            database=cast("object", None),  # type: ignore[arg-type]
            storage=cast("object", None),  # type: ignore[arg-type]
            pipeline=cast("object", None),  # type: ignore[arg-type]
            manifest_key="manifest.json",
            english_configuration="english",
            arabic_configuration="arabic",
        )

        await unmetered._record_ocr_units(AZURE_DOCUMENT_INTELLIGENCE_ENGINE, 3)


class TestTheUploadPath:
    async def test_a_students_scanned_pages_are_charged_to_their_upload(self) -> None:
        """§18.9's attribution rule: the pages were read for one student's file, so they
        are charged to that upload's hold — and only the pages a billed engine read."""
        settled: dict[str, Any] = {}

        class Credits:
            def prices_vendor(self, vendor: Vendor, at: datetime) -> bool:
                return True

            async def settle(self, session: object, subscription: object, **kwargs: Any) -> None:
                settled.update(kwargs)

        class Sessions:
            @asynccontextmanager
            async def session(self) -> AsyncIterator[None]:
                yield None

        metering = UploadMetering(
            credits=cast("CreditService", Credits()),
            database=cast("Database", Sessions()),
            ocr_engine=AZURE_DOCUMENT_INTELLIGENCE_ENGINE,
            transcription_model=None,
        )
        reservation = Reservation(
            id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            action=Action.ATTACHMENT_PROCESSING,
            pool=Pool.GENERAL,
            credits=Decimal(1),
            from_overage=False,
        )

        metering.record_extraction(
            reservation, upload_extraction(AZURE_DOCUMENT_INTELLIGENCE_ENGINE, (1, 2, 3, 4))
        )
        metering.record_extraction(reservation, upload_extraction("rapidocr", (1, 2)))
        await metering.close(cast("Subscription", None), reservation, succeeded=True)

        [use] = settled["vendor"]
        assert (use.vendor, use.units) == (Vendor.AZURE_DOCUMENT_INTELLIGENCE, 4)
        assert settled["audio"] == []


def upload_extraction(engine: str, pages: tuple[int, ...]) -> Extraction:
    """An upload's `Extraction`, with a document that billed no audio."""
    document = type(
        "Document",
        (),
        {
            "billed_model": None,
            "billed_audio_seconds": 0,
            "estimated_audio_seconds": 0,
            "estimated_ocr_pages": 0,
        },
    )()
    return Extraction(
        document=cast("ParsedDocument", document),
        chunks=(),
        entry=cast("AcceptedType", None),
        source=b"",
        ocr_pages=pages,
        ocr_billed=len(pages),
        ocr_engine=engine,
    )


@pytest.mark.parametrize("engine", sorted(OCR_ENGINES))
def test_every_implemented_engine_has_a_decided_billing_disposition(engine: str) -> None:
    """Either it bills as a named vendor or it does not bill. There is no third state, and
    an engine added without deciding would file nothing — silently, because unrecorded spend
    looks exactly like no spend."""
    disposition = BILLED_OCR_ENGINES.get(engine)
    assert disposition is None or isinstance(disposition, Vendor)


class TestAFailedRun:
    """The pages a hosted engine read before the one that failed were billed, and the failed run
    is released in full to the student — so they are Eulen's cost, and the only record of it."""

    async def test_a_failed_documents_pages_are_filed_in_the_book_library(self) -> None:
        ledger = RecordingCredits()

        await ingestor(ledger)._record_ocr_units(AZURE_DOCUMENT_INTELLIGENCE_ENGINE, 41)

        assert ledger.calls == [(Vendor.AZURE_DOCUMENT_INTELLIGENCE, 41)]

    async def test_a_failed_uploads_pages_are_recorded_for_the_release(self) -> None:
        released: dict[str, Any] = {}

        class Credits:
            def prices_vendor(self, vendor: Vendor, at: datetime) -> bool:
                return True

            async def release(self, session: object, subscription: object, **kwargs: Any) -> None:
                released.update(kwargs)

        class Sessions:
            @asynccontextmanager
            async def session(self) -> AsyncIterator[None]:
                yield None

        metering = UploadMetering(
            credits=cast("CreditService", Credits()),
            database=cast("Database", Sessions()),
            ocr_engine=AZURE_DOCUMENT_INTELLIGENCE_ENGINE,
            transcription_model=None,
        )
        reservation = Reservation(
            id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            action=Action.ATTACHMENT_PROCESSING,
            pool=Pool.GENERAL,
            credits=Decimal(1),
            from_overage=False,
        )

        metering.record_failure(
            reservation,
            DocumentParseError(AZURE_DOCUMENT_INTELLIGENCE_ENGINE, "refused", billed_units=7),
        )
        await metering.close(cast("Subscription", None), reservation, succeeded=False)

        [use] = released["vendor"]
        assert (use.vendor, use.units) == (Vendor.AZURE_DOCUMENT_INTELLIGENCE, 7)

    def test_a_local_engines_failure_records_nothing(self) -> None:
        class Credits:
            def prices_vendor(self, vendor: Vendor, at: datetime) -> bool:
                return True

        metering = UploadMetering(
            credits=cast("CreditService", Credits()),
            database=cast("Database", None),
            ocr_engine="rapidocr",
            transcription_model=None,
        )
        reservation = Reservation(
            id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            action=Action.ATTACHMENT_PROCESSING,
            pool=Pool.GENERAL,
            credits=Decimal(1),
            from_overage=False,
        )

        metering.record_failure(reservation, DocumentParseError("rapidocr", "x", billed_units=3))

        assert metering._billed == {}
