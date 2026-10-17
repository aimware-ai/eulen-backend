"""The pipeline behaviours the audit found missing or wrong, held against the real routing.

Each test names the defect it closes. The PAGED parser here is a stub (`StubPaged`) rather than
Docling: what is under test is which pages the *pipeline* sends where, how it stops, what it
reports when an engine fails and which bytes it hands on — not what a layout model reads, which
`test_structural.py` holds. That keeps these runnable without the model download.
"""

from __future__ import annotations

import io
import json
import threading
import warnings
import zipfile
from collections.abc import Mapping, Sequence
from types import SimpleNamespace

import pytest

from eulen.knowledge.geometry import Rect
from eulen.knowledge.ingestion import ocr as ocr_module
from eulen.knowledge.ingestion import pipeline as pipeline_module
from eulen.knowledge.ingestion.hardening import SanitisationError
from eulen.knowledge.ingestion.parsers import (
    DocumentParseError,
    PageImage,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
)
from eulen.knowledge.ingestion.pipeline import (
    ExtractionCancelledError,
    Pipeline,
)
from eulen.knowledge.ingestion.quality import QualityFlag
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.ingestion.runtime import build_parsers
from tests.eulen.knowledge.ingestion.conftest import (
    active_content_pdf,
    born_digital_pdf,
    docx,
    imageless_pdf,
    notebook,
)

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
NOTEBOOK = "application/x-ipynb+json"
CSV = "text/csv"

ENGLISH = [
    "The mitochondrion is the organelle responsible for cellular respiration in",
    "eukaryotic cells, producing most of the chemical energy the cell requires.",
    "Chloroplasts capture light and convert it into carbohydrate stored as starch.",
]


class StubPaged:
    """A PAGED parser that reads any PDF as one text page per page of the file."""

    def __init__(self, pages: int = 1) -> None:
        self._pages = pages

    @property
    def name(self) -> str:
        return "stub-paged"

    def available(self) -> bool:
        return True

    def parse(self, data: bytes, *, language: str | None = None) -> ParsedDocument:
        return ParsedDocument(
            pages=tuple(
                ParsedPage(
                    number=number,
                    blocks=(
                        ParsedBlock(
                            text=" ".join(ENGLISH),
                            page=number,
                            bbox=Rect(top=0.1, left=0.1, width=0.5, height=0.1),
                        ),
                    ),
                )
                for number in range(1, self._pages + 1)
            ),
            engine=self.name,
            page_count=self._pages,
        )


class Ocr:
    """A counting engine that can be told to fail, stop or lose a page."""

    name = "counting"

    def __init__(self, *, fail_on_call: int | None = None, billed_before_failure: int = 0) -> None:
        self.calls: list[tuple[int, ...]] = []
        self.cancel: threading.Event | None = None
        self.set_cancel_after_call: int | None = None
        self._fail_on_call = fail_on_call
        self._billed = billed_before_failure

    def available(self) -> bool:
        return True

    def handles_handwriting(self) -> bool:
        return False

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        self.calls.append(tuple(image.number for image in images))
        if self._fail_on_call == len(self.calls):
            raise DocumentParseError(self.name, "refused", billed_units=self._billed)
        if self.cancel is not None and self.set_cancel_after_call == len(self.calls):
            self.cancel.set()
        return ParsedDocument(
            pages=tuple(
                ParsedPage(
                    number=image.number,
                    blocks=(
                        ParsedBlock(
                            text=f"Recognised page {image.number}.",
                            page=image.number,
                            bbox=Rect(top=0.1, left=0.1, width=0.5, height=0.1),
                            confidence=0.9,
                        ),
                    ),
                    confidence=0.9,
                )
                for image in images
            ),
            engine=self.name,
            born_digital=False,
            page_count=len(images),
        )


def _pipeline(ocr: Ocr | None = None, *, batch: int = 8, pages: int = 1) -> Pipeline:
    return Pipeline(
        parsers={IngestionRoute.PAGED: StubPaged(pages)},
        ocr_engine=ocr,
        ocr_batch_pages=batch,
    )


# --------------------------------------------------------------- the language fix ---


def test_an_upload_declares_no_language_so_an_english_pdf_is_not_sent_to_ocr() -> None:
    """The audit's top finding. The interactive path used the account's interface language as
    the document's, so an Arabic-interface student's English PDF had script coverage 0.00 on
    every page and was routed, whole, to a billed OCR engine. An upload declares nothing."""
    ocr = Ocr()

    extraction = _pipeline(ocr).extract(born_digital_pdf(ENGLISH), declared_mime=PDF)

    assert extraction.ocr_pages == ()
    assert ocr.calls == []
    assert extraction.language == "en"
    assert all(
        QualityFlag.SCRIPT_MISMATCH not in piece.quality_flags for piece in extraction.chunks
    )


def test_a_declared_language_still_gates_a_book_whose_text_layer_is_the_wrong_script() -> None:
    """The book library declares a language in its manifest, and for it the claim is real: an
    Arabic page whose layer decodes to Latin is garbage a character count reads as content."""
    ocr = Ocr()

    extraction = _pipeline(ocr).extract(born_digital_pdf(ENGLISH), declared_mime=PDF, language="ar")

    assert extraction.ocr_pages == (1,)


def test_a_declared_language_is_the_documents_language() -> None:
    extraction = _pipeline().extract(born_digital_pdf(ENGLISH), declared_mime=PDF, language="en")

    assert extraction.language == "en"


# --------------------------------------------- batches, cancellation, partial billing ---


def test_scanned_pages_are_read_a_batch_at_a_time() -> None:
    ocr = Ocr()

    extraction = _pipeline(ocr, batch=2).extract(imageless_pdf(5), declared_mime=PDF)

    assert ocr.calls == [(1, 2), (3, 4), (5,)]
    assert extraction.ocr_pages == (1, 2, 3, 4, 5)
    assert [page.number for page in extraction.document.pages] == [1, 2, 3, 4, 5]


def test_page_images_are_kept_only_when_asked() -> None:
    kept = _pipeline(Ocr(), batch=2).extract(imageless_pdf(3), declared_mime=PDF)
    dropped = _pipeline(Ocr(), batch=2).extract(
        imageless_pdf(3), declared_mime=PDF, keep_page_images=False
    )

    assert [image.number for image in kept.page_images] == [1, 2, 3]
    assert dropped.page_images == ()


def test_a_cancelled_extraction_stops_at_the_next_batch_and_reports_what_it_cost() -> None:
    """`asyncio.to_thread` cannot be interrupted from outside: the thread keeps reading pages
    — and a hosted engine keeps billing — until it looks at the event."""
    ocr = Ocr()
    cancel = threading.Event()
    ocr.cancel = cancel
    ocr.set_cancel_after_call = 1

    with pytest.raises(ExtractionCancelledError) as stopped:
        _pipeline(ocr, batch=2).extract(imageless_pdf(6), declared_mime=PDF, cancel=cancel)

    assert ocr.calls == [(1, 2)]
    assert stopped.value.billed_units == 2
    assert stopped.value.engine == "counting"


def test_an_extraction_cancelled_before_it_starts_reads_nothing() -> None:
    ocr = Ocr()
    cancel = threading.Event()
    cancel.set()

    with pytest.raises(ExtractionCancelledError):
        _pipeline(ocr).extract(imageless_pdf(2), declared_mime=PDF, cancel=cancel)

    assert ocr.calls == []


def test_a_failure_reports_every_page_the_vendor_had_already_billed() -> None:
    """A hosted service does not refund the pages it read before the one that failed. The
    first batch read two; the second billed one before refusing the third."""
    ocr = Ocr(fail_on_call=2, billed_before_failure=1)

    with pytest.raises(DocumentParseError) as failure:
        _pipeline(ocr, batch=2).extract(imageless_pdf(4), declared_mime=PDF)

    assert failure.value.billed_units == 3
    assert failure.value.engine == "counting"


def test_a_page_that_cannot_be_rendered_enters_the_document_empty_not_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flag rather than delete. A page the renderer refuses (an impossible declared size) used
    to vanish from the book; it is now an empty page the first quality gate flags
    `sparse_page`, which is a page that exists and says nothing."""
    real = ocr_module.render_pages

    def dropping_page_two(
        data: bytes, *, pages: Sequence[int] | None = None, dpi: int = 200
    ) -> tuple[PageImage, ...]:
        return tuple(image for image in real(data, pages=pages, dpi=dpi) if image.number != 2)

    monkeypatch.setattr(pipeline_module, "render_pages", dropping_page_two)

    extraction = _pipeline(Ocr()).extract(imageless_pdf(3), declared_mime=PDF)

    assert [page.number for page in extraction.document.pages] == [1, 2, 3]
    assert extraction.document.pages[1].blocks == ()
    assert any("page 2" in warning for warning in extraction.document.warnings)


# ---------------------------------------------------- what is handed to the readers ---


def test_the_extraction_carries_the_sanitised_pdf_not_the_upload() -> None:
    """What the reference service is handed. The sanitiser exists to keep the original away
    from every reader, and `Extraction.source` is the bytes they were given."""
    raw = active_content_pdf()
    assert b"/OpenAction" in raw

    extraction = _pipeline().extract(raw, declared_mime=PDF)

    assert b"/OpenAction" not in extraction.source
    assert extraction.source != raw


def test_a_pdf_is_not_sanitised_a_second_time_when_the_bound_already_did(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipeline = _pipeline()
    raw = born_digital_pdf(ENGLISH)
    bound = pipeline.billing_bound(raw, declared_mime=PDF)
    assert bound.hardened is not None

    def forbidden(data: bytes) -> bytes:
        raise AssertionError("the PDF was sanitised twice")

    monkeypatch.setattr(pipeline_module, "sanitise_pdf", forbidden)

    assert pipeline.extract(raw, declared_mime=PDF, hardened=bound.hardened).chunks


# ------------------------------------------------ the production parser table itself ---


def _production_pipeline() -> Pipeline:
    """The parsers `runtime.build_parsers` actually registers, minus the model-backed one."""
    settings = SimpleNamespace(
        inference_base_url=None,
        transcription_model=None,
        inference_api_key=None,
        inference_request_timeout_seconds=30.0,
    )
    parsers = build_parsers(settings, None)  # type: ignore[arg-type]
    return Pipeline(parsers=parsers)


def test_a_notebooks_stored_output_never_reaches_a_chunk_through_the_production_table() -> None:
    """Defect #2, closed where it lived. `TextParser(notebook=True)` was tested and never
    constructed: the production table gave the text route a parser that stripped nothing, so
    outputs, execution counts and attacker-authored HTML reached the model. This goes through
    `build_parsers`, which is the wiring, not through a parser built by the test."""
    data = notebook(
        [("markdown", "# Mitosis"), ("code", "plot(cells)")], output_marker="STORED_OUTPUT_MARKER"
    )
    assert b"STORED_OUTPUT_MARKER" in data

    extraction = _production_pipeline().extract(data, declared_mime=NOTEBOOK)

    text = "\n".join(piece.text for piece in extraction.chunks)
    assert "plot(cells)" in text
    assert "STORED_OUTPUT_MARKER" not in text
    assert "execution_count" not in text


def test_a_notebook_that_is_not_one_ends_as_unsanitisable_not_as_text() -> None:
    not_json = json.dumps(["a list"]).encode()

    with pytest.raises(SanitisationError):
        _production_pipeline().extract(not_json, declared_mime=NOTEBOOK)


def test_a_csv_whose_first_header_is_pk_is_ingested_through_the_production_table() -> None:
    extraction = _production_pipeline().extract(
        b"PK,name,score\n1,Ali,90\n2,Sara,95\n", declared_mime=CSV
    )

    assert "Sara" in "\n".join(piece.text for piece in extraction.chunks)


def test_a_container_built_to_hurt_its_reader_is_refused_before_a_parser_opens_it() -> None:
    """A DOCX that names one part twice: the sniffer saw one `word/document.xml`, the parser
    would read the other."""
    buffer = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # the duplicate name is the point
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("word/document.xml", b"<w/>")
            archive.writestr("word/document.xml", b"<x/>")

    with pytest.raises(SanitisationError):
        _production_pipeline().extract(buffer.getvalue(), declared_mime=DOCX)


# ------------------------------------------------ the pages a caller retains see once ---


class _Sink:
    """A `pipeline.RenderedPageSink` that records what it was offered."""

    def __init__(self) -> None:
        self.batches: list[tuple[tuple[int, ...], dict[int, str]]] = []

    def offer(self, pages: Sequence[PageImage], texts: Mapping[int, str]) -> None:
        self.batches.append((tuple(page.number for page in pages), dict(texts)))


def test_a_sink_is_offered_each_rendered_batch_with_that_batchs_own_readings() -> None:
    """The seam the batch path retains its pages through (`RenderedPageSink`).

    Pixels and readings arrive together — one offer per OCR batch, after that batch was
    recognised — which is what lets a page be stored and, embedded as the confirmed
    `visual_text` formulation, never rasterised a second time.

    `page_images` stays empty for the same run — `keep_page_images=False`, which is what the
    batch path passes — so taking the batches through the sink never also means holding a
    book's pages in memory.
    """
    sink = _Sink()

    extraction = _pipeline(Ocr(), batch=2).extract(
        imageless_pdf(5), declared_mime=PDF, page_sink=sink, keep_page_images=False
    )

    assert extraction.ocr_pages == (1, 2, 3, 4, 5)
    assert [numbers for numbers, _ in sink.batches] == [(1, 2), (3, 4), (5,)]
    assert [texts for _, texts in sink.batches] == [
        {1: "Recognised page 1.", 2: "Recognised page 2."},
        {3: "Recognised page 3.", 4: "Recognised page 4."},
        {5: "Recognised page 5."},
    ]
    assert extraction.page_images == ()


def test_a_sink_that_refuses_every_batch_never_fails_the_extraction() -> None:
    """The sink is an accelerator: a caller-supplied one that raises costs the run a second
    rasterisation of those pages at retention time, and never the document (the same
    degradation a page that fails to store already gets)."""

    class Refusing:
        def __init__(self) -> None:
            self.calls = 0

        def offer(self, pages: Sequence[PageImage], texts: Mapping[int, str]) -> None:
            self.calls += 1
            raise RuntimeError("no room for this batch")

    refusing = Refusing()

    extraction = _pipeline(Ocr(), batch=2).extract(
        imageless_pdf(4), declared_mime=PDF, page_sink=refusing
    )

    assert refusing.calls == 2
    assert extraction.ocr_pages == (1, 2, 3, 4)
    assert extraction.chunks


def test_an_ordinary_docx_still_passes_the_container_check() -> None:
    pipeline = Pipeline(parsers={IngestionRoute.STRUCTURAL: _Echo()})

    assert pipeline.extract(docx(["A paragraph."]), declared_mime=DOCX).chunks


class _Echo:
    name = "echo"

    def available(self) -> bool:
        return True

    def parse(self, data: bytes, *, language: str | None = None) -> ParsedDocument:
        return ParsedDocument(blocks=(ParsedBlock(text="A paragraph of enough length."),))
