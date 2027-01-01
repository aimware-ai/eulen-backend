"""`UploadMetering`'s fixed points: the file's bound, what is asked of the cost ceiling before
anything is billed, the names its costs are filed under, what a run that stops part-way leaves
on the ledger, and the startup refusal beside a billed engine the catalog cannot price (§18.3,
§18.5, §18.9).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import pytest

from config import Environment, load_settings
from eulen.accounts.credits import AudioUse, CallClearance, CreditService, Recorded, VendorUse
from eulen.accounts.ledger import ComputePurpose, ModelCall, Reservation
from eulen.accounts.metering import Action, Pool
from eulen.accounts.pricing.bounds import input_bound
from eulen.accounts.pricing.catalog import UnpricedVendorError, default_catalog
from eulen.accounts.pricing.meter import Meter
from eulen.accounts.pricing.units import charge_credits
from eulen.accounts.pricing.vendors import Vendor
from eulen.accounts.subscriptions import Subscription
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, StoragePrefix, sha256_digest
from eulen.inference.tokens import count_text
from eulen.knowledge.ingestion.azure_ocr import AZURE_DOCUMENT_INTELLIGENCE_ENGINE
from eulen.knowledge.ingestion.checkpoint import resumable
from eulen.knowledge.ingestion.deepseek_ocr import DEEPSEEK_OCR_ENGINE
from eulen.knowledge.ingestion.grobid import GrobidClient
from eulen.knowledge.ingestion.metering import UploadMetering
from eulen.knowledge.ingestion.parsers import DocumentParseError
from eulen.knowledge.ingestion.pipeline import BillingBound, Extraction, Pipeline
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.ingestion.runtime import BILLED_OCR_ENGINES, build_ocr_engine
from eulen.knowledge.ingestion.transcribe import TRANSCRIPTION_ENGINE
from eulen.knowledge.ingestion.upload import UploadIngestor, UploadStore, UploadSubject
from tests.eulen.knowledge.ingestion.conftest import imageless_pdf
from tests.eulen.knowledge.ingestion.test_pipeline import CountingOcr
from tests.eulen.knowledge.ingestion.test_pipeline_closure import StubPaged

NOW = datetime(2026, 10, 1, tzinfo=UTC)
EMBEDDER = "qwen/qwen3-embedding-4b"


class Fuse:
    """Whether an account has reached its daily ceiling: none has, unless a test says so."""

    def __init__(self) -> None:
        self.reached: set[str] = set()

    async def closed(self, account: str, at: datetime) -> bool:
        return account in self.reached


class Credits:
    """What the upload meter asks of the credit service, over the real catalog — or a catalog
    that prices no vendor at all — remembering what it was told to write and what it was asked
    to fit under the cost ceiling, where what it cleared counts until its cost is written and
    what nobody reported the end of stays counted as `unknown`."""

    settings = SimpleNamespace(inference_max_retries=1)

    def __init__(self, *, prices_vendors: bool = True, room: Decimal | None = None) -> None:
        self.calls: list[Recorded] = []
        self.vendor: list[VendorUse] = []
        self.audio: list[AudioUse] = []
        self.asked: list[Decimal] = []
        self.flying: dict[uuid.UUID, Decimal] = {}
        self.unknown = Decimal(0)
        self.spent = Decimal(0)
        self.fuse = Fuse()
        self._room = room
        self.meter = Meter(
            default_catalog(),
            provider="deepseek",
            service_tier="standard",
            providers={"openai/whisper-large-v3-turbo": "openrouter", EMBEDDER: "openrouter"},
        )
        self._prices = prices_vendors

    def prices_vendor(self, vendor: Vendor, at: datetime) -> bool:
        return self._prices and self.meter.prices_vendor(vendor, at)

    def vendor_credits(self, vendor: Vendor, units: int, at: datetime) -> Decimal:
        return self.meter.price_vendor(vendor, units, at).credits

    def model_account(self, model: str) -> str:
        return model

    async def open_call(
        self,
        subscription: Subscription,
        *,
        reservation_id: uuid.UUID,
        bound: Decimal,
        absorbed: bool,
        now: datetime,
        exposure: uuid.UUID,
    ) -> CallClearance:
        self.asked.append(bound)
        self._abandon((exposure,))
        committed = self.unknown + sum(self.flying.values())
        if self._room is not None and committed + bound > self._room:
            return CallClearance(allowed=False)
        self.flying[exposure] = bound
        return CallClearance(allowed=True, exposure=exposure)

    async def student_spend(self, session: object, reservation_id: uuid.UUID) -> Decimal:
        return self.spent

    async def record_work(
        self,
        reservation_id: uuid.UUID,
        *,
        calls: Sequence[Recorded] = (),
        vendor: Sequence[VendorUse] = (),
        audio: Sequence[AudioUse] = (),
        at: datetime,
        resolved: Sequence[uuid.UUID] = (),
        unresolved: Sequence[uuid.UUID] = (),
    ) -> None:
        self.calls.extend(calls)
        self.vendor.extend(vendor)
        self.audio.extend(audio)
        for exposure in resolved:
            self.flying.pop(exposure, None)
        self._abandon(unresolved)

    async def settle(
        self,
        session: object,
        subscription: Subscription,
        *,
        reservation: Reservation,
        at: datetime,
        unresolved: Sequence[uuid.UUID] = (),
    ) -> None:
        self._abandon(unresolved)

    release = settle

    def _abandon(self, exposures: Sequence[uuid.UUID]) -> None:
        for exposure in exposures:
            self.unknown += self.flying.pop(exposure, Decimal(0))


class Sessions:
    """A database nothing is read from: what a session is asked, the credit service answers."""

    @asynccontextmanager
    async def session(self) -> AsyncIterator[None]:
        yield None


def meter(
    ocr_engine: str | None, ledger: Credits | None = None, *, prices_vendors: bool = True
) -> UploadMetering:
    return UploadMetering(
        credits=cast("CreditService", ledger or Credits(prices_vendors=prices_vendors)),
        database=cast("Database", Sessions()),
        ocr_engine=ocr_engine,
        transcription_model="openai/whisper-large-v3-turbo",
    )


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
    return Reservation(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        action=Action.ATTACHMENT_PROCESSING,
        pool=Pool.GENERAL,
        from_overage=False,
    )


def _read(
    *,
    pages: int = 0,
    billed: int | None = None,
    seconds: int = 0,
    engine: str = AZURE_DOCUMENT_INTELLIGENCE_ENGINE,
) -> Extraction:
    """A file as it came back from its reader: so many pages of a scan, or a recording."""
    document = SimpleNamespace(
        billed_model="openai/whisper-large-v3-turbo" if seconds else None,
        billed_audio_seconds=seconds,
        estimated_audio_seconds=0,
        estimated_ocr_pages=0,
    )
    return Extraction(
        document=cast("Any", document),
        chunks=(cast("Any", SimpleNamespace(text="Chloroplasts capture light energy.")),),
        entry=cast("Any", None),
        source=b"",
        ocr_pages=tuple(range(1, pages + 1)),
        ocr_billed=pages if billed is None else billed,
        ocr_engine=engine if pages else "",
    )


async def test_a_failed_transcription_files_what_its_attempts_may_have_cost_as_an_estimate() -> (
    None
):
    """§32.110: whether a `5xx` is billed cannot be told, so its seconds are on the record."""
    ledger = Credits()

    await meter(None, ledger).record_failure(
        _reservation(), DocumentParseError(TRANSCRIPTION_ENGINE, "down", estimated_units=120)
    )

    [use] = ledger.audio
    assert (use.seconds, use.estimated, use.model) == (120, True, "openai/whisper-large-v3-turbo")


async def test_a_failed_scan_files_its_read_pages_and_its_unconfirmed_ones_apart() -> None:
    ledger = Credits()

    await meter(AZURE_DOCUMENT_INTELLIGENCE_ENGINE, ledger).record_failure(
        _reservation(),
        DocumentParseError(
            AZURE_DOCUMENT_INTELLIGENCE_ENGINE, "page 4", billed_units=3, estimated_units=1
        ),
    )

    assert [(use.units, use.estimated) for use in ledger.vendor] == [(3, False), (1, True)]


@pytest.mark.parametrize(
    "file", [_read(pages=4), _read(seconds=90)], ids=["every page of a scan", "a recording"]
)
async def test_a_whole_reading_is_filed_under_one_name_whichever_run_buys_it(
    file: Extraction,
) -> None:
    """The name is how the ledger tells a reading bought again from a second file: the student
    pays for the first, and `record_work` files the other as Eulen's."""
    ledger = Credits()
    reservation = _reservation()

    for _ in range(2):  # two workers, neither knowing what the other bought
        await meter(AZURE_DOCUMENT_INTELLIGENCE_ENGINE, ledger).record_extraction(reservation, file)

    names = [use.step_key for use in ledger.vendor] + [use.step_key for use in ledger.audio]
    assert len(names) == 2
    assert names[0] == names[1]


async def test_the_pages_a_resumed_scan_still_had_to_buy_are_a_purchase_of_their_own() -> None:
    """The first run's pages were kept (`checkpoint`), so the second buys only the rest — and
    the student is charged for both parts, which together are the file once."""
    ledger = Credits()
    upload = meter(AZURE_DOCUMENT_INTELLIGENCE_ENGINE, ledger)
    reservation = _reservation()

    await upload.record_failure(
        reservation, DocumentParseError(AZURE_DOCUMENT_INTELLIGENCE_ENGINE, "x", billed_units=3)
    )
    await upload.record_extraction(reservation, _read(pages=5, billed=2))

    assert [use.units for use in ledger.vendor] == [3, 2]
    assert len({use.step_key for use in ledger.vendor}) == 2


async def test_a_scan_no_page_of_which_is_kept_is_paid_for_once() -> None:
    """Such an engine reads a stopped scan again from its first page. The pages the stop lost are
    Eulen's, and the whole of it is one purchase, though a page of it could not be drawn."""
    ledger = Credits()
    upload = meter(DEEPSEEK_OCR_ENGINE, ledger)
    reservation = _reservation()

    await upload.record_failure(
        reservation, DocumentParseError(DEEPSEEK_OCR_ENGINE, "stopped", billed_units=3)
    )
    for _ in range(2):
        await upload.record_extraction(
            reservation, _read(pages=5, billed=4, engine=DEEPSEEK_OCR_ENGINE)
        )

    stopped, first, again = ledger.vendor
    assert (stopped.units, stopped.lost) == (3, True)
    assert [(use.units, use.lost) for use in (first, again)] == [(4, False), (4, False)]
    assert first.step_key == again.step_key != stopped.step_key


@pytest.mark.parametrize("engine", sorted(BILLED_OCR_ENGINES))
async def test_the_engines_whose_pages_are_kept_are_those_that_can_resume(engine: str) -> None:
    ledger = Credits()
    built = build_ocr_engine(
        load_settings(Environment.TEST).model_copy(
            update={"ingestion_ocr_engine": engine, "ingestion_ocr_handwriting_accepted": False}
        )
    )

    await meter(engine, ledger).record_failure(
        _reservation(), DocumentParseError(engine, "stopped", billed_units=1)
    )

    assert ledger.vendor[0].lost is (resumable(built) is None)


class _Bucket:
    """Holds one upload, and takes one page of it before it stops answering."""

    def __init__(self, upload: bytes) -> None:
        self._upload = upload
        self.offered: list[StoragePrefix] = []

    async def exists(self, key: str) -> bool:
        return True

    async def get(self, key: str) -> bytes:
        return self._upload

    def put_here(self, prefix: StoragePrefix, data: bytes, *, content_type: str) -> str:
        self.offered.append(prefix)
        if len(self.offered) > 1:
            raise ConnectionError("the bucket is away")
        return f"{prefix.value}{sha256_digest(data)}"


async def test_a_page_the_bucket_refuses_fails_the_run_that_has_filed_its_reading() -> None:
    """The run is tried again, so its pages are kept (`checkpoint`) and not bought twice — which
    makes this run the only one that can say what they cost."""

    class Billed(CountingOcr):
        @property
        def name(self) -> str:
            return AZURE_DOCUMENT_INTELLIGENCE_ENGINE

    scan = imageless_pdf(3)
    subject = UploadSubject(
        id=uuid.uuid4(),
        owner_user_id=uuid.uuid4(),
        title="notes.pdf",
        mime="application/pdf",
        bytes=len(scan),
        sha256=sha256_digest(scan),
        action=None,
    )

    async def claim(subject_id: uuid.UUID, action: uuid.UUID | None) -> UploadSubject:
        return subject

    bucket, ledger = _Bucket(scan), Credits()
    ingestor = UploadIngestor(
        database=cast("Database", None),
        storage=cast("ObjectStorage", bucket),
        pipeline=Pipeline(parsers={IngestionRoute.PAGED: StubPaged()}, ocr_engine=Billed()),
        grobid=cast("GrobidClient", None),
        metering=meter(AZURE_DOCUMENT_INTELLIGENCE_ENGINE, ledger),
        store=cast("UploadStore", SimpleNamespace(claim=claim)),
        english_configuration="english",
        arabic_configuration="arabic",
    )

    with pytest.raises(ConnectionError):
        await ingestor.run(subject.id, reservation=_reservation())

    assert bucket.offered == [StoragePrefix.PAGE_IMAGE] * 2
    assert [use.units for use in ledger.vendor] == [3]


async def test_a_retried_embedding_is_filed_under_the_name_of_the_one_it_repeats() -> None:
    call = ModelCall(
        purpose=ComputePurpose.EMBEDDING, model_requested=EMBEDDER, occurred_at=NOW, input_tokens=10
    )
    ledger = Credits()
    reservation = _reservation()

    for _ in range(2):
        await meter(None, ledger).record_calls(reservation, (call, call))

    names = [recorded.call.step_key for recorded in ledger.calls]
    assert names[:2] == names[2:]
    assert len(set(names)) == 2


SUBSCRIPTION = cast("Subscription", SimpleNamespace())


async def test_a_reading_is_bought_only_when_it_fits_under_the_cost_ceiling() -> None:
    """Nothing is taken for a file before it is read (§18.5): what is asked is whether the most
    it can cost fits under the student's cost ceiling (§32.108), and work that does not is not
    bought."""
    ledger = Credits(room=Decimal(100))
    upload = meter(AZURE_DOCUMENT_INTELLIGENCE_ENGINE, ledger)
    reservation = _reservation()

    assert not await upload.fits(SUBSCRIPTION, reservation, Decimal(120))
    assert await upload.fits(SUBSCRIPTION, reservation, Decimal(100))
    assert ledger.asked == [Decimal(120), Decimal(100)]


async def test_work_that_was_cleared_counts_until_its_cost_is_written() -> None:
    """§32.108: a reading approved and not yet billed is spoken for, so another upload's does
    not fit beside it. Writing what it cost closes the clearance, and work that bills nothing
    asks nobody."""
    ledger = Credits(room=Decimal(100))
    upload = meter(AZURE_DOCUMENT_INTELLIGENCE_ENGINE, ledger)
    first, second = _reservation(), _reservation()

    assert await upload.fits(SUBSCRIPTION, first, Decimal(0))
    assert ledger.asked == []
    assert await upload.fits(SUBSCRIPTION, first, Decimal(100))
    assert not await upload.fits(SUBSCRIPTION, second, Decimal(1))

    await upload.record_extraction(first, _read(pages=4))

    assert ledger.flying == {}
    assert await upload.fits(SUBSCRIPTION, second, Decimal(100))


async def test_a_run_resumed_in_another_process_keeps_what_the_dead_one_could_have_cost() -> None:
    """A clearance is named by the upload and the work, not kept in the process that asked.
    The run that takes over asks under the same name, so the one that died is found: nobody
    will say what it bought, and its bound stays counted. The new run's write of what the
    reading cost closes its own."""
    ledger = Credits(room=Decimal(250))
    reservation = _reservation()
    assert await meter(AZURE_DOCUMENT_INTELLIGENCE_ENGINE, ledger).fits(
        SUBSCRIPTION, reservation, Decimal(100)
    )

    resumed = meter(AZURE_DOCUMENT_INTELLIGENCE_ENGINE, ledger)
    assert await resumed.fits(SUBSCRIPTION, reservation, Decimal(100))
    assert list(ledger.flying.values()) == [Decimal(100)]
    assert ledger.unknown == Decimal(100)

    await resumed.record_extraction(reservation, _read(pages=4))
    assert ledger.flying == {}
    assert ledger.unknown == Decimal(100)


@pytest.mark.parametrize("succeeded", [True, False])
async def test_work_still_cleared_when_an_upload_closes_is_kept_as_unknown(succeeded: bool) -> None:
    """A read stopped before it reported, an embedding that raised: the upload closes with a
    clearance nobody wrote the cost of. It may have been billed, so its bound is kept
    (§32.108), where a reading that was written leaves nothing behind."""
    ledger = Credits()
    upload = meter(AZURE_DOCUMENT_INTELLIGENCE_ENGINE, ledger)
    written, stopped = _reservation(), _reservation()
    assert await upload.fits(SUBSCRIPTION, written, Decimal(60))
    assert await upload.fits(SUBSCRIPTION, stopped, Decimal(40))
    await upload.record_extraction(written, _read(pages=4))

    await upload.close(SUBSCRIPTION, written, succeeded=succeeded)
    assert ledger.unknown == Decimal(0)

    await upload.close(SUBSCRIPTION, stopped, succeeded=succeeded)
    assert ledger.flying == {}
    assert ledger.unknown == Decimal(40)


async def test_an_embedding_that_reports_no_call_keeps_its_bound() -> None:
    """An embedding that was cleared and came back with no call to file says nothing about
    what it was billed. One that reports its calls is closed by them."""
    read = _read(pages=4)
    call = ModelCall(
        purpose=ComputePurpose.EMBEDDING, model_requested=EMBEDDER, occurred_at=NOW, input_tokens=10
    )
    silent, reported = Credits(), Credits()

    for ledger, calls in ((silent, ()), (reported, (call,))):
        upload, reservation = meter(None, ledger), _reservation()
        assert await upload.embeds(SUBSCRIPTION, reservation, read, EMBEDDER)
        await upload.record_calls(reservation, calls)
        assert ledger.flying == {}

    assert silent.unknown == silent.asked[0]
    assert reported.unknown == Decimal(0)


async def test_a_resumed_scan_asks_only_for_the_pages_it_has_yet_to_buy() -> None:
    """The pages an earlier run bought and kept are on the ledger, where the ceiling counts
    them already, and they are not read again. An engine that keeps no pages reads the file
    from its first page, a recording is transcribed whole, and both ask for all of it."""
    ledger = Credits()
    ledger.spent = Decimal(40)
    scan = BillingBound(ocr_pages=12, audio_seconds=0)
    recording = BillingBound(ocr_pages=0, audio_seconds=3_600)
    keeps, reservation = meter(AZURE_DOCUMENT_INTELLIGENCE_ENGINE, ledger), _reservation()

    assert await keeps.still_to_buy(reservation, scan) == Decimal(80)
    assert await keeps.still_to_buy(None, scan) == Decimal(120)
    assert await keeps.still_to_buy(reservation, recording) == keeps.bound_credits(recording)
    forgets = meter(DEEPSEEK_OCR_ENGINE, ledger)
    assert await forgets.still_to_buy(reservation, scan) == forgets.bound_credits(scan) > 0

    ledger.spent = Decimal(500)
    assert await keeps.still_to_buy(reservation, scan) == 0


async def test_a_reading_with_no_action_is_asked_of_nobody() -> None:
    """A test driving the pipeline alone bills nobody, so there is no ceiling to ask."""
    ledger = Credits(room=Decimal(0))
    upload = meter(AZURE_DOCUMENT_INTELLIGENCE_ENGINE, ledger)

    assert await upload.fits(None, _reservation(), Decimal(120))
    assert await upload.fits(SUBSCRIPTION, None, Decimal(120))
    assert await upload.embeds(None, None, _read(pages=4), EMBEDDER)
    assert ledger.asked == []


async def test_embedding_asks_the_ceiling_for_every_attempt_it_may_be_billed_for() -> None:
    """Every attempt may be recorded (§32.110), so the chunks' tokens are counted once for each
    attempt the client may make — and a file whose embeddings do not fit is indexed lexically."""
    read = _read(pages=4)
    tokens = input_bound(sum(count_text(chunk.text) for chunk in read.chunks))
    attempts = Credits.settings.inference_max_retries + 1
    price = default_catalog().model_price(Credits().meter.key(EMBEDDER), datetime.now(UTC))
    needed = charge_credits(price.cost_usd(input_tokens=tokens * attempts))

    fitting = Credits(room=needed)
    assert await meter(None, fitting).embeds(SUBSCRIPTION, _reservation(), read, EMBEDDER)
    assert fitting.asked == [needed]

    short = Credits(room=needed / 2)
    assert not await meter(None, short).embeds(SUBSCRIPTION, _reservation(), read, EMBEDDER)


async def test_embedding_is_not_bought_from_a_provider_past_its_daily_ceiling() -> None:
    """`eulen.accounts.fuse`: the upload is indexed lexically, and the cost ceiling is not asked
    about a call that will not be made."""
    ledger = Credits()
    ledger.fuse.reached.add(ledger.model_account(EMBEDDER))

    assert not await meter(None, ledger).embeds(
        SUBSCRIPTION, _reservation(), _read(pages=4), EMBEDDER
    )
    assert ledger.asked == []
