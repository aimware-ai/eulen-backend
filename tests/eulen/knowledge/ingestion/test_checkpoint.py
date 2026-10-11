"""A scanned book resumes where it stopped and no page is bought twice (`checkpoint.py`,
§10.3.4, §18.9 Group C).

**The defect this closes.** A billed engine charges for every page it reads whether or not the
document survives, and nothing was kept between attempts: a book that failed on page 290 was
read again from page 1, and every page already read was bought a second time. What is held here
is the pipeline's side of the fix, against the real routing and the real renderer: the checkpoint
is asked before the engine, only the missing pages reach the engine, a retry bills only those,
identical pages are read once, and an engine configuration that would read differently never
reuses an earlier reading. The engine's own half (operation ids, recovery of an analysis the
service finished) is in `test_azure_ocr.py`, and the database half in `test_checkpoint_database.py`.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import UTC, datetime, timedelta

import pytest

from eulen.knowledge.geometry import Rect
from eulen.knowledge.ingestion.checkpoint import (
    RESUME_WINDOW,
    PageHooks,
    PageOutcome,
    RecognitionHooks,
    Saved,
    decode,
    encode,
    page_key,
    resumable,
)
from eulen.knowledge.ingestion.parsers import (
    BlockKind,
    DocumentParseError,
    PageImage,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
)
from eulen.knowledge.ingestion.pipeline import Pipeline
from eulen.knowledge.ingestion.registry import IngestionRoute
from tests.eulen.knowledge.ingestion.conftest import scanned_pdf
from tests.eulen.knowledge.ingestion.test_pipeline_closure import PDF, StubPaged

FINGERPRINT = "counting|model|2024|map1"


def _page(number: int, text: str | None = None) -> ParsedPage:
    return ParsedPage(
        number=number,
        blocks=(
            ParsedBlock(
                text=text or f"Recognised page {number}.",
                kind=BlockKind.HEADING,
                page=number,
                bbox=Rect(top=0.1, left=0.2, width=0.3, height=0.4),
                confidence=0.91,
            ),
            ParsedBlock(text="A block with no rectangle."),
        ),
        confidence=0.93,
        replacement_ratio=0.0,
    )


class MemoryCheckpoint:
    """The checkpoint protocol over a dict — the store, not the pipeline, so what is exercised
    is exactly the pipeline code that asks it and writes to it."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], Saved] = {}
        self.finished: list[tuple[str, frozenset[str]]] = []

    def load(self, fingerprint: str, keys: Collection[str]) -> dict[str, Saved]:
        return {
            key: self.rows[(fingerprint, key)] for key in keys if (fingerprint, key) in self.rows
        }

    def submitted(self, fingerprint: str, key: str, operation_id: str) -> None:
        held = self.rows.get((fingerprint, key))
        if held is None or held.outcome is None:
            self.rows[(fingerprint, key)] = Saved(
                operation_id=operation_id, submitted_at=datetime.now(UTC)
            )

    def completed(self, fingerprint: str, key: str, outcome: PageOutcome) -> None:
        self.rows[(fingerprint, key)] = Saved(outcome=outcome)

    def finish(self, fingerprint: str, keep: Collection[str]) -> None:
        self.finished.append((fingerprint, frozenset(keep)))
        for row in [row for row in self.rows if row[0] != fingerprint or row[1] not in keep]:
            del self.rows[row]


class ResumableOcr:
    """An engine that bills per page it is asked to read and checkpoints through its hooks —
    the contract `AzureDocumentIntelligenceEngine` implements, with the reading made up."""

    name = "counting"

    def __init__(self, *, fingerprint: str = FINGERPRINT, fail_after: int | None = None) -> None:
        self.checkpoint_fingerprint = fingerprint
        self.read: list[int] = []
        """Every page this engine was asked to read, in order, across calls."""
        self._fail_after = fail_after

    def available(self) -> bool:
        return True

    def handles_handwriting(self) -> bool:
        return False

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        raise AssertionError("a resumable engine is called through recognise_resumable")

    def recognise_resumable(
        self,
        images: Sequence[PageImage],
        *,
        language: str | None = None,
        hooks: RecognitionHooks,
    ) -> ParsedDocument:
        done: list[ParsedPage] = []
        for image in images:
            if self._fail_after is not None and len(self.read) >= self._fail_after:
                raise DocumentParseError(self.name, "refused", billed_units=len(done))
            self.read.append(image.number)
            page = _page(image.number)
            hooks.completed(image, PageOutcome(page))
            done.append(page)
        return ParsedDocument(
            pages=tuple(done),
            engine=self.name,
            born_digital=False,
            page_count=len(images),
        )


def _pipeline(ocr: ResumableOcr, *, batch: int = 2) -> Pipeline:
    return Pipeline(
        parsers={IngestionRoute.PAGED: StubPaged(1)}, ocr_engine=ocr, ocr_batch_pages=batch
    )


# ------------------------------------------------------------------ the stored reading ---


def test_a_reading_survives_the_round_trip_and_can_be_placed_on_any_page() -> None:
    outcome = PageOutcome(_page(7), warnings=("lowResolution",))

    stored = decode(encode(outcome), 7)

    assert stored == outcome
    moved = outcome.at(3)
    assert moved.page.number == 3
    assert [block.page for block in moved.page.blocks] == [3, None]
    assert decode(encode(outcome), 3) == moved


@pytest.mark.parametrize(
    "damaged",
    [
        {},
        {"v": 99, "blocks": [], "confidence": None, "replacement_ratio": 0.0, "warnings": []},
        {"v": 1, "blocks": [{"text": "x"}], "confidence": None, "replacement_ratio": 0.0},
        {"v": 1, "blocks": "no", "confidence": None, "replacement_ratio": 0.0, "warnings": []},
    ],
)
def test_a_reading_this_code_cannot_read_is_a_miss_not_an_error(damaged: dict[str, object]) -> None:
    assert decode(damaged, 1) is None


def test_the_key_is_the_pixels_not_the_page_number() -> None:
    one = PageImage(number=1, content=b"same pixels", width=1, height=1)
    two = PageImage(number=9, content=b"same pixels", width=1, height=1)
    other = PageImage(number=1, content=b"other pixels", width=1, height=1)

    assert page_key(one) == page_key(two)
    assert page_key(one) != page_key(other)


# ----------------------------------------------------------------------- the hooks ---


def test_an_analysis_is_resumed_only_while_the_vendor_still_holds_it() -> None:
    image = PageImage(number=1, content=b"p", width=1, height=1)
    key = page_key(image)
    now = datetime(2026, 10, 12, tzinfo=UTC)
    store = MemoryCheckpoint()

    def hooks(saved: Saved) -> PageHooks:
        return PageHooks(store, FINGERPRINT, {key: saved}, now=now)

    fresh = Saved(operation_id="op-1", submitted_at=now - timedelta(hours=1))
    stale = Saved(operation_id="op-1", submitted_at=now - RESUME_WINDOW - timedelta(minutes=1))
    done = Saved(outcome=PageOutcome(_page(1)), operation_id="op-1", submitted_at=now)

    assert hooks(fresh).resume(image) == "op-1"
    assert hooks(stale).resume(image) is None
    assert hooks(done).resume(image) is None
    assert hooks(Saved()).resume(image) is None
    assert PageHooks(store, FINGERPRINT, {}, now=now).resume(image) is None


def test_only_the_billed_engine_declares_a_checkpoint() -> None:
    from eulen.knowledge.ingestion.azure_ocr import AzureDocumentIntelligenceEngine
    from eulen.knowledge.ingestion.ocr import RapidOcrEngine

    assert resumable(RapidOcrEngine()) is None
    assert resumable(ResumableOcr()) is not None
    assert hasattr(AzureDocumentIntelligenceEngine, "recognise_resumable")
    assert hasattr(AzureDocumentIntelligenceEngine, "checkpoint_fingerprint")


# ------------------------------------------------------------- the pipeline, end to end ---


def test_a_scan_that_fails_part_way_resumes_without_buying_a_page_twice() -> None:
    """The defect: page 5 of 6 fails, and the retry used to start again at page 1."""
    document = scanned_pdf(6)
    checkpoint = MemoryCheckpoint()
    first_engine = ResumableOcr(fail_after=4)

    with pytest.raises(DocumentParseError) as failure:
        _pipeline(first_engine).extract(document, declared_mime=PDF, checkpoint=checkpoint)

    # Two batches of two were read in full and the third batch failed after its first page was
    # refused... the engine read four pages and every one of them is held.
    assert first_engine.read == [1, 2, 3, 4]
    assert failure.value.billed_units == 4
    assert len(checkpoint.rows) == 4

    second_engine = ResumableOcr()
    extraction = _pipeline(second_engine).extract(
        document, declared_mime=PDF, checkpoint=checkpoint
    )

    assert second_engine.read == [5, 6]
    assert extraction.ocr_billed == 2
    assert extraction.ocr_pages == (1, 2, 3, 4, 5, 6)
    assert [page.number for page in extraction.document.pages] == [1, 2, 3, 4, 5, 6]
    assert [page.blocks[0].page for page in extraction.document.pages] == [1, 2, 3, 4, 5, 6]
    # Every page was read exactly once across both attempts.
    assert sorted(first_engine.read + second_engine.read) == [1, 2, 3, 4, 5, 6]


def test_a_finished_book_read_again_costs_nothing_and_is_the_same_book() -> None:
    """The re-read a pipeline-version bump asks for must not re-buy what was already bought."""
    document = scanned_pdf(5)
    checkpoint = MemoryCheckpoint()
    engine = ResumableOcr()
    first = _pipeline(engine).extract(document, declared_mime=PDF, checkpoint=checkpoint)

    again_engine = ResumableOcr()
    again = _pipeline(again_engine).extract(document, declared_mime=PDF, checkpoint=checkpoint)

    assert first.ocr_billed == 5
    assert again.ocr_billed == 0
    assert again_engine.read == []
    assert again.document.pages == first.document.pages
    assert [chunk.text for chunk in again.chunks] == [chunk.text for chunk in first.chunks]
    assert again.ocr_engine == "counting"  # still an OCR-read document, billed for nothing


def test_identical_pages_are_read_once() -> None:
    """A blank leaf or a repeated plate is one piece of work, whatever page it sits on."""
    from tests.eulen.knowledge.ingestion.conftest import imageless_pdf

    engine = ResumableOcr()
    extraction = _pipeline(engine, batch=8).extract(
        imageless_pdf(5), declared_mime=PDF, checkpoint=MemoryCheckpoint()
    )

    assert engine.read == [1]
    assert extraction.ocr_billed == 1
    assert [page.number for page in extraction.document.pages] == [1, 2, 3, 4, 5]
    assert [page.blocks[0].page for page in extraction.document.pages] == [1, 2, 3, 4, 5]
    assert extraction.document.pages[3].blocks[0].text == "Recognised page 1."


def test_a_changed_engine_configuration_never_reuses_an_earlier_reading() -> None:
    document = scanned_pdf(3)
    checkpoint = MemoryCheckpoint()
    _pipeline(ResumableOcr(fingerprint="counting|model-a|2024|map1")).extract(
        document, declared_mime=PDF, checkpoint=checkpoint
    )

    changed = ResumableOcr(fingerprint="counting|model-b|2024|map1")
    extraction = _pipeline(changed).extract(document, declared_mime=PDF, checkpoint=checkpoint)

    assert changed.read == [1, 2, 3]
    assert extraction.ocr_billed == 3
    # And the old fingerprint's rows are gone once the new reading is complete.
    assert {fingerprint for fingerprint, _ in checkpoint.rows} == {"counting|model-b|2024|map1"}


def test_finishing_a_document_prunes_pages_it_no_longer_has() -> None:
    checkpoint = MemoryCheckpoint()
    _pipeline(ResumableOcr()).extract(scanned_pdf(4), declared_mime=PDF, checkpoint=checkpoint)
    assert len(checkpoint.rows) == 4

    _pipeline(ResumableOcr()).extract(scanned_pdf(2), declared_mime=PDF, checkpoint=checkpoint)

    assert len(checkpoint.rows) == 2


def test_without_a_checkpoint_every_page_is_read_as_before() -> None:
    engine = ResumableOcr()
    # A resumable engine is only reachable through a checkpoint: without one the pipeline must
    # use the plain call, which this double refuses — so the test is that it does not break a
    # caller who passes none.
    plain = _PlainCounting()
    extraction = Pipeline(
        parsers={IngestionRoute.PAGED: StubPaged(1)}, ocr_engine=plain, ocr_batch_pages=2
    ).extract(scanned_pdf(3), declared_mime=PDF)

    assert plain.read == [1, 2, 3]
    assert extraction.ocr_billed == 3
    assert engine.read == []


class _PlainCounting(ResumableOcr):
    """A resumable engine called without a checkpoint falls back to its plain `recognise`."""

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        self.read.extend(image.number for image in images)
        return ParsedDocument(
            pages=tuple(_page(image.number) for image in images),
            engine=self.name,
            born_digital=False,
            page_count=len(images),
        )


def test_a_cancelled_scan_keeps_what_it_read() -> None:
    """Stop is the other way a book is interrupted, and it must leave the same resumable state."""
    import threading

    document = scanned_pdf(6)
    checkpoint = MemoryCheckpoint()
    cancel = threading.Event()

    class StopsAfterFirstBatch(ResumableOcr):
        def recognise_resumable(
            self,
            images: Sequence[PageImage],
            *,
            language: str | None = None,
            hooks: RecognitionHooks,
        ) -> ParsedDocument:
            document = super().recognise_resumable(images, language=language, hooks=hooks)
            cancel.set()
            return document

    with pytest.raises(DocumentParseError):
        _pipeline(StopsAfterFirstBatch()).extract(
            document, declared_mime=PDF, checkpoint=checkpoint, cancel=cancel
        )

    resumed = ResumableOcr()
    extraction = _pipeline(resumed).extract(document, declared_mime=PDF, checkpoint=checkpoint)

    assert resumed.read == [3, 4, 5, 6]
    assert extraction.ocr_billed == 4
