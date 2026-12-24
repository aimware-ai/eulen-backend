"""The sliding window: a scanned book's pages are read by a pool kept full from a stream,
rather than a batch at a time (`pipeline.Pipeline._recognise_streamed`,
`azure_ocr.AzureDocumentIntelligenceEngine.recognise_stream`).

**Two defects, one cause.** `INGESTION_OCR_CONCURRENCY` accepts 1 to 15 and the pool was never
wider than eight, because the pipeline handed the engine eight pages at a time and the pool was
sized to the batch. And inside a batch every worker that finished waited for the slowest page of
the eight before the next eight were rendered, so the pool idled behind a barrier on every
batch. Both are properties of the real pipeline wired to the real pool, so these tests run that
pair — the real renderer, the real routing, the real worker pool — and replace only the one
thing that talks to the network, `_attempts`, with a double that blocks, fails or counts under
the test's control. Nothing here sleeps to *prove* a property: concurrency is shown by a barrier
that cannot open unless that many pages are in flight, and the absence of a barrier by a page
that is held open while later ones complete.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import pytest

from config import Environment, load_settings
from eulen.inference.client import CredentialReference
from eulen.knowledge.ingestion import apart
from eulen.knowledge.ingestion import render as render_module
from eulen.knowledge.ingestion.azure_ocr import AzureDocumentIntelligenceEngine, Unconfirmed
from eulen.knowledge.ingestion.checkpoint import PageOutcome, RecognitionHooks
from eulen.knowledge.ingestion.parsers import DocumentParseError, PageImage, ParsedPage
from eulen.knowledge.ingestion.pipeline import Extraction, ExtractionCancelledError, Pipeline
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.ingestion.runtime import build_ocr_engine
from tests.eulen.knowledge.external.reader_calls import sleep_then_echo
from tests.eulen.knowledge.ingestion.conftest import imageless_pdf, scanned_pdf
from tests.eulen.knowledge.ingestion.test_checkpoint import MemoryCheckpoint, _page
from tests.eulen.knowledge.ingestion.test_pipeline_closure import PDF, StubPaged

TIMEOUT = 30.0
"""How long a test waits for something that must happen. Generous, because it is only ever
spent by a failing test: a passing one proceeds the moment the thing it waits for happens."""


class Pool(AzureDocumentIntelligenceEngine):
    """The real worker pool, with the network call replaced by a double the test controls."""

    def __init__(
        self,
        read: Callable[[PageImage], None] | None = None,
        *,
        concurrency: int,
    ) -> None:
        super().__init__(
            endpoint="https://ocr.test",
            credential=CredentialReference(entry_point="INGESTION_OCR_API_KEY", read=lambda: "k"),
            concurrency=concurrency,
        )
        self._read = read
        self._lock = threading.Lock()
        self.started: list[int] = []
        self.finished: list[int] = []
        self.live = 0
        self.peak = 0

    def available(self) -> bool:
        return True

    def _attempts(
        self,
        image: PageImage,
        stop: threading.Event,
        hooks: RecognitionHooks | None,
        unconfirmed: Unconfirmed,
    ) -> tuple[ParsedPage, tuple[str, ...]] | None:
        if stop.is_set():
            return None
        with self._lock:
            self.started.append(image.number)
            self.live += 1
            self.peak = max(self.peak, self.live)
        try:
            if self._read is not None:
                self._read(image)
        finally:
            with self._lock:
                self.live -= 1
        page = _page(image.number)
        if hooks is not None:
            hooks.completed(image, PageOutcome(page))
        with self._lock:
            self.finished.append(image.number)
        return page, ()


def _pipeline(engine: Pool, *, batch: int) -> Pipeline:
    return Pipeline(
        parsers={IngestionRoute.PAGED: StubPaged(1)}, ocr_engine=engine, ocr_batch_pages=batch
    )


def _extract(engine: Pool, pages: int, *, batch: int, **keywords: Any) -> Extraction:
    return _pipeline(engine, batch=batch).extract(scanned_pdf(pages), declared_mime=PDF, **keywords)


# --------------------------------------------------------- the configured width is the width ---


def test_the_pool_is_as_wide_as_it_was_configured_and_not_as_wide_as_a_batch() -> None:
    """The setting accepts 1 to 15 and the pool was never wider than the batch of eight.

    Twelve pages are in flight at once only if the barrier opens, and it opens only if twelve
    workers are inside `_attempts` together — which a batch of four could never allow.
    """
    barrier = threading.Barrier(12, timeout=TIMEOUT)
    arrived = 0
    lock = threading.Lock()

    def read(image: PageImage) -> None:
        nonlocal arrived
        with lock:
            arrived += 1
            first = arrived <= 12
        if first:
            barrier.wait()

    engine = Pool(read, concurrency=12)

    extraction = _extract(engine, 36, batch=4)

    assert engine.peak == 12
    assert extraction.ocr_pages == tuple(range(1, 37))
    assert extraction.ocr_billed == 36


@pytest.mark.parametrize("width", [1, 4, 8, 9, 15])
def test_the_setting_is_the_width_at_every_value_it_accepts(
    width: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the production builder and the production pipeline defaults, not a test double of
    either: `INGESTION_OCR_CONCURRENCY` is `ge=1, le=15`, and 9 to 15 used to behave as 8."""
    barrier = threading.Barrier(width, timeout=TIMEOUT)
    arrived = 0
    peak = 0
    live = 0
    lock = threading.Lock()

    def attempts(
        self: AzureDocumentIntelligenceEngine,
        image: PageImage,
        stop: threading.Event,
        hooks: RecognitionHooks | None,
        unconfirmed: Unconfirmed,
    ) -> tuple[ParsedPage, tuple[str, ...]]:
        nonlocal arrived, peak, live
        with lock:
            arrived += 1
            first = arrived <= width
            live += 1
            peak = max(peak, live)
        if first:
            barrier.wait()
        with lock:
            live -= 1
        return _page(image.number), ()

    monkeypatch.setattr(AzureDocumentIntelligenceEngine, "_attempts", attempts)
    settings = load_settings(Environment.TEST).model_copy(
        update={
            "ingestion_ocr_engine": "azure-document-intelligence",
            "ingestion_ocr_endpoint": "https://ocr.test",
            "ingestion_ocr_api_key": "k" * 32,
            "ingestion_ocr_concurrency": width,
        }
    )
    engine = build_ocr_engine(settings)
    assert engine is not None
    pipeline = Pipeline(parsers={IngestionRoute.PAGED: StubPaged(1)}, ocr_engine=engine)

    extraction = pipeline.extract(scanned_pdf(3 * width), declared_mime=PDF)

    assert peak == width
    assert extraction.ocr_billed == 3 * width


def test_the_width_is_never_more_than_the_pages_there_are() -> None:
    engine = Pool(concurrency=15)

    _extract(engine, 3, batch=8)

    assert engine.peak <= 3


# ---------------------------------------------------------------- no barrier between batches ---


def test_a_slow_page_holds_nothing_behind_it() -> None:
    """With a batch barrier no page of the second batch can start until the slowest page of the
    first has finished. Here page 1 is held open until page 12 — six batches of two later — has
    started: the test cannot pass unless later pages run while it is still being read."""
    release = threading.Event()

    def read(image: PageImage) -> None:
        if image.number == 1:
            assert release.wait(TIMEOUT), "page 12 never started while page 1 was still open"
        elif image.number == 12:
            release.set()

    engine = Pool(read, concurrency=3)

    extraction = _extract(engine, 12, batch=2)

    assert engine.finished.index(12) < engine.finished.index(1)
    assert [page.number for page in extraction.document.pages] == list(range(1, 13))


def test_results_are_in_page_order_however_they_finish() -> None:
    def read(image: PageImage) -> None:
        time.sleep((13 - image.number) * 0.004)

    engine = Pool(read, concurrency=6)

    extraction = _extract(engine, 12, batch=3)

    assert [page.number for page in extraction.document.pages] == list(range(1, 13))
    assert engine.finished != sorted(engine.finished)  # they did not finish in order


# ------------------------------------------------------------------------- bounded memory ---


def test_the_pages_held_are_bounded_by_the_pool_and_two_batches_whatever_the_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rendering runs ahead of the pool, and what that costs in memory has a ceiling that does
    not grow with the book: the pool's width plus the batch being taken plus the batch being
    prepared.

    Both pool workers are held on the first pages until two batches have been rendered, so the
    ceiling is reached rather than merely respected; the other fifty-four pages then flow
    through it.
    """
    rendered = 0
    peak = 0
    lock = threading.Lock()
    two_batches = threading.Event()
    real = render_module.render_pages
    engine: Pool

    def counting(data: bytes, **keywords: object) -> tuple[PageImage, ...]:
        nonlocal rendered, peak
        images = real(data, **keywords)  # type: ignore[arg-type]
        with lock:
            rendered += len(images)
            peak = max(peak, rendered - len(engine.finished))
            if rendered >= 6:
                two_batches.set()
        return images

    def read(image: PageImage) -> None:
        if image.number <= 2:
            assert two_batches.wait(TIMEOUT), "the renderer did not run ahead of the pool"

    monkeypatch.setattr(apart, "render", counting)
    engine = Pool(read, concurrency=2)

    _extract(engine, 60, batch=3)

    assert len(engine.finished) == 60
    assert 6 <= peak <= 2 + 2 * 3


def test_rendering_runs_ahead_of_the_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """The second batch is rendered while the first is still being read, so a worker that
    finishes finds its next page waiting. Page 1 cannot finish until the second batch has been
    rendered, which a pipeline that rendered a batch only once the previous was read could not
    allow."""
    second_batch = threading.Event()
    calls = 0
    real = render_module.render_pages

    def counting(data: bytes, **keywords: object) -> tuple[PageImage, ...]:
        nonlocal calls
        calls += 1
        if calls == 2:
            second_batch.set()
        return real(data, **keywords)  # type: ignore[arg-type]

    monkeypatch.setattr(apart, "render", counting)

    def read(image: PageImage) -> None:
        if image.number == 1:
            assert second_batch.wait(TIMEOUT), "the next batch was not rendered ahead"

    _extract(Pool(read, concurrency=1), 6, batch=2)


# ------------------------------------------------------------------------------ failure ---


def test_a_failed_page_ends_the_stream_and_reports_every_page_already_read() -> None:
    """One worker fixes the order: four pages are read and billed, the fifth is refused, and
    nothing after it is started."""

    def read(image: PageImage) -> None:
        if image.number == 5:
            raise DocumentParseError("azure-document-intelligence", "refused")

    engine = Pool(read, concurrency=1)

    with pytest.raises(DocumentParseError) as failure:
        _extract(engine, 12, batch=3)

    assert failure.value.billed_units == 4
    assert engine.started == [1, 2, 3, 4, 5]


def test_a_failure_among_concurrent_pages_bills_exactly_the_pages_that_completed() -> None:

    def read(image: PageImage) -> None:
        time.sleep(0.002)
        if image.number == 4:
            raise DocumentParseError("azure-document-intelligence", "refused")

    engine = Pool(read, concurrency=4)

    with pytest.raises(DocumentParseError) as failure:
        _extract(engine, 40, batch=4)

    assert failure.value.billed_units == len(engine.finished)
    assert len(engine.started) < 40  # the document stopped taking pages


def test_an_unexpected_error_in_a_worker_stops_the_stream_too() -> None:
    """A bug is not a reason to keep buying pages. The pool used to stop only for a
    `DocumentParseError`, and around any other error it read, and billed, the rest of the
    batch before the error surfaced."""

    def read(image: PageImage) -> None:
        if image.number == 3:
            raise RuntimeError("a bug in the mapping")

    engine = Pool(read, concurrency=1)

    with pytest.raises(RuntimeError, match="a bug in the mapping"):
        _extract(engine, 12, batch=3)

    assert engine.started == [1, 2, 3]


def test_a_page_that_will_not_render_ends_the_stream_with_the_pages_already_billed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The render of a later batch fails after earlier pages were billed, and the error still
    says so: the error comes out of the stream, not out of a worker."""
    real = render_module.render_pages
    calls = 0

    def failing_third(data: bytes, **keywords: object) -> tuple[PageImage, ...]:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise render_module.PageRenderError("the document could not be opened")
        return real(data, **keywords)  # type: ignore[arg-type]

    monkeypatch.setattr(apart, "render", failing_third)
    engine = Pool(concurrency=1)

    with pytest.raises(DocumentParseError, match="could not be opened") as failure:
        _extract(engine, 12, batch=2)

    assert failure.value.billed_units == 4
    assert failure.value.engine == engine.name
    assert engine.finished == [1, 2, 3, 4]


# --------------------------------------------------------------------------- cancellation ---


def test_a_cancelled_extraction_stops_at_the_next_page_and_reports_what_it_billed() -> None:
    """The job gives up while pages are in flight: those finish and are counted, and not one
    further page is taken — a page handed to the engine is a page billed."""
    cancel = threading.Event()

    def read(image: PageImage) -> None:
        if image.number == 3:
            cancel.set()

    engine = Pool(read, concurrency=1)

    with pytest.raises(ExtractionCancelledError) as stopped:
        _extract(engine, 20, batch=4, cancel=cancel)

    assert stopped.value.billed_units == 3
    assert engine.started == [1, 2, 3]
    assert stopped.value.engine == "azure-document-intelligence"


def test_a_cancelled_extraction_lets_go_of_the_pages_being_drawn_ahead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """They would be drawn to the end for nobody, and the stream does not close before they are."""
    cancel, drawn_for_nobody = threading.Event(), threading.Event()

    def slow_third(data: bytes, **asked: Any) -> tuple[PageImage, ...]:
        if 5 in asked["pages"]:
            cancel.set()
            apart._apart("json", sleep_then_echo, 60.0, size=0)
            drawn_for_nobody.set()
        return render_module.render_pages(data, **asked)

    monkeypatch.setattr(apart, "render", slow_third)
    engine = Pool(concurrency=1)

    with pytest.raises(ExtractionCancelledError) as stopped:
        _extract(engine, 12, batch=2, cancel=cancel)

    assert not drawn_for_nobody.is_set()
    assert stopped.value.billed_units == len(engine.finished) > 0


# -------------------------------------------------------------- the checkpoint, streamed ---


def test_identical_pages_in_different_batches_are_still_read_once() -> None:
    """A blank leaf is one piece of work wherever it sits, including in a batch the first copy
    was not rendered with."""
    engine = Pool(concurrency=2)
    checkpoint = MemoryCheckpoint()

    extraction = _pipeline(engine, batch=2).extract(
        imageless_pdf(9), declared_mime=PDF, checkpoint=checkpoint
    )

    assert engine.started == [1]
    assert extraction.ocr_billed == 1
    assert [page.number for page in extraction.document.pages] == list(range(1, 10))


def test_a_book_is_resumed_across_batches_from_the_pages_the_checkpoint_holds() -> None:
    document = scanned_pdf(9)
    checkpoint = MemoryCheckpoint()
    first = Pool(lambda image: _refuse_from(image, 6), concurrency=1)

    with pytest.raises(DocumentParseError):
        _pipeline(first, batch=2).extract(document, declared_mime=PDF, checkpoint=checkpoint)

    second = Pool(concurrency=3)
    extraction = _pipeline(second, batch=2).extract(
        document, declared_mime=PDF, checkpoint=checkpoint
    )

    assert sorted(second.started) == [6, 7, 8, 9]
    assert extraction.ocr_pages == tuple(range(1, 10))
    assert [page.number for page in extraction.document.pages] == list(range(1, 10))


def _refuse_from(image: PageImage, number: int) -> None:
    if image.number >= number:
        raise DocumentParseError("azure-document-intelligence", "refused")


def test_the_stream_takes_pages_in_order() -> None:
    engine = Pool(concurrency=1)

    _extract(engine, 11, batch=4)

    assert engine.started == list(range(1, 12))


# ------------------------------------------ a retaining caller, streamed (`_SinkHooks`) ---


class _Sink:
    """A `pipeline.RenderedPageSink` that records what it was offered, and on which thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.offered: list[int] = []
        self.texts: dict[int, str] = {}
        self.threads: set[str] = set()

    def offer(self, pages: Sequence[PageImage], texts: Mapping[int, str]) -> None:
        with self._lock:
            self.offered.extend(page.number for page in pages)
            self.texts.update(texts)
            self.threads.add(threading.current_thread().name)


def test_a_retaining_caller_is_handed_every_page_a_stream_reads_with_its_own_reading() -> None:
    """The book-library path rasterises a scanned page once only if the stream hands it over:
    the hosted engine is the one a deployment reads scans with, so a sink only the batched path
    fed would leave every scanned book rendered twice. Each page arrives once, with the reading
    of that page, and never from a worker the vendor is billing — the hand-over waits on the
    renderer, which is ahead of the pool, not on the pool."""
    engine = Pool(concurrency=3)
    sink = _Sink()

    extraction = _extract(engine, 7, batch=2, page_sink=sink)

    assert extraction.ocr_pages == tuple(range(1, 8))
    assert sorted(sink.offered) == list(range(1, 8))
    assert sink.texts == {number: _page(number).text for number in range(1, 8)}
    assert not any(name.startswith("ocr-page") for name in sink.threads)


def test_a_page_the_checkpoint_held_is_handed_over_without_being_read_again() -> None:
    document = scanned_pdf(9)
    checkpoint = MemoryCheckpoint()
    first = Pool(lambda image: _refuse_from(image, 6), concurrency=1)
    with pytest.raises(DocumentParseError):
        _pipeline(first, batch=2).extract(document, declared_mime=PDF, checkpoint=checkpoint)
    second = Pool(concurrency=3)
    sink = _Sink()

    _pipeline(second, batch=2).extract(
        document, declared_mime=PDF, checkpoint=checkpoint, page_sink=sink
    )

    assert sorted(second.started) == [6, 7, 8, 9]
    assert sorted(sink.offered) == list(range(1, 10))
    assert sink.texts[3] == _page(3).text


def test_a_copy_within_one_batch_is_left_to_the_retention_pass() -> None:
    """A page identical to one in its own batch is placed from that page's reading without a
    call, so the stream never holds its pixels and a reading of its own together; the caller
    renders it, as it renders anything a sink was not handed. A copy in a later batch is the
    checkpoint's by then, and is handed over like every page the checkpoint held."""
    engine = Pool(concurrency=2)
    sink = _Sink()

    _pipeline(engine, batch=2).extract(
        imageless_pdf(5), declared_mime=PDF, checkpoint=MemoryCheckpoint(), page_sink=sink
    )

    assert engine.started == [1]
    assert sorted(sink.offered) == [1, 3, 4, 5]


def test_a_page_the_engine_is_never_shown_is_still_stored() -> None:
    """Five identical pages are read once, and a highlight may be drawn over any of them."""
    engine = Pool(concurrency=2)
    kept: list[int] = []

    _pipeline(engine, batch=2).extract(
        imageless_pdf(5),
        declared_mime=PDF,
        checkpoint=MemoryCheckpoint(),
        keep_page=lambda page: kept.append(page.number),
    )

    assert engine.started == [1]
    assert kept == [1, 2, 3, 4, 5]
