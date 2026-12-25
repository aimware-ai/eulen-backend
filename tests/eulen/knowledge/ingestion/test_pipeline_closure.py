"""The pipeline behaviours the audit found missing or wrong, held against the real routing.

Each test names the defect it closes. The PAGED parser here is a stub (`StubPaged`) rather than
Docling: what is under test is which pages the *pipeline* sends where, how it stops, what it
reports when an engine fails and which bytes it hands on — not what a layout model reads, which
`test_structural.py` holds. That keeps these runnable without the model download.
"""

from __future__ import annotations

import io
import json
import logging
import re
import struct
import threading
import warnings
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from eulen.knowledge.external.reader import ReaderUnavailableError
from eulen.knowledge.geometry import Rect
from eulen.knowledge.ingestion import apart
from eulen.knowledge.ingestion import pipeline as pipeline_module
from eulen.knowledge.ingestion import render as render_module
from eulen.knowledge.ingestion.branch import Triage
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
    ExtractionInterruptedError,
    Pipeline,
    RouteUnavailableError,
)
from eulen.knowledge.ingestion.plain import TextParser
from eulen.knowledge.ingestion.quality import QualityFlag
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.ingestion.runtime import build_parsers
from tests.eulen.knowledge.external.reader_calls import sleep_then_echo
from tests.eulen.knowledge.ingestion import samples
from tests.eulen.knowledge.ingestion.conftest import (
    active_content_pdf,
    born_digital_pdf,
    docx,
    endless_drawing_pdf,
    identity_font_pdf,
    imageless_pdf,
    notebook,
    xlsx,
    zip_container,
)

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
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


class StubUnreadPaged(StubPaged):
    """A PAGED parser that fails on some pages and, like Docling's `PARTIAL_SUCCESS`, says so."""

    def __init__(self, pages: int, unread: tuple[int, ...]) -> None:
        super().__init__(pages)
        self._unread = unread

    def parse(self, data: bytes, *, language: str | None = None) -> ParsedDocument:
        parsed = super().parse(data, language=language)
        return replace(
            parsed,
            pages=tuple(page for page in parsed.pages if page.number not in self._unread),
            unread_pages=self._unread,
            warnings=tuple(f"backend_failure on page {number}" for number in self._unread),
        )


class Ocr:
    """A counting engine that can be told to fail, stop or lose a page."""

    name = "counting"

    def __init__(
        self,
        *,
        fail_on_call: int | None = None,
        billed_before_failure: int = 0,
        reads_nothing: bool = False,
    ) -> None:
        self.calls: list[tuple[int, ...]] = []
        self._reads_nothing = reads_nothing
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
                    blocks=()
                    if self._reads_nothing
                    else (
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


def _pipeline(
    ocr: Ocr | None = None,
    *,
    batch: int = 8,
    pages: int = 1,
    unread: tuple[int, ...] = (),
) -> Pipeline:
    paged = StubUnreadPaged(pages, unread) if unread else StubPaged(pages)
    return Pipeline(
        parsers={IngestionRoute.PAGED: paged},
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


def test_each_page_is_stored_before_the_engine_reads_it() -> None:
    """Handed over a batch at a time rather than collected, so a long scan is never held whole."""
    ocr = Ocr()
    kept: list[tuple[int, int]] = []

    _pipeline(ocr, batch=2).extract(
        imageless_pdf(3),
        declared_mime=PDF,
        keep_page=lambda page: kept.append((page.number, len(ocr.calls))),
    )

    assert kept == [(1, 0), (2, 0), (3, 1)]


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


def test_pages_being_drawn_are_let_go_of_and_the_ones_before_them_still_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Eight pages may take four minutes to draw, and a job waits ten seconds for its reader."""
    ocr, cancel, draw = Ocr(), threading.Event(), apart.render

    def slow_second(data: bytes, **asked: Any) -> tuple[PageImage, ...]:
        if ocr.calls:
            cancel.set()
            apart._apart("json", sleep_then_echo, 60.0, size=0)
            raise AssertionError("they were drawn to the end")
        return draw(data, **asked)

    monkeypatch.setattr(apart, "render", slow_second)

    with pytest.raises(ExtractionCancelledError) as stopped:
        _pipeline(ocr, batch=2).extract(imageless_pdf(6), declared_mime=PDF, cancel=cancel)

    assert (stopped.value.engine, stopped.value.billed_units) == ("counting", 2)


def test_pages_billed_before_a_process_could_not_start_are_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ocr, draw = Ocr(), apart.render

    def no_second(data: bytes, **asked: Any) -> tuple[PageImage, ...]:
        if ocr.calls:
            raise ReaderUnavailableError("a reader process could not be started")
        return draw(data, **asked)

    monkeypatch.setattr(apart, "render", no_second)

    with pytest.raises(ExtractionInterruptedError) as stopped:
        _pipeline(ocr, batch=2).extract(imageless_pdf(4), declared_mime=PDF)

    assert (stopped.value.engine, stopped.value.billed_units) == ("counting", 2)


def test_an_extraction_cancelled_before_it_starts_reads_nothing() -> None:
    ocr = Ocr()
    cancel = threading.Event()
    cancel.set()

    with pytest.raises(ExtractionCancelledError):
        _pipeline(ocr).extract(imageless_pdf(2), declared_mime=PDF, cancel=cancel)

    assert ocr.calls == []


@pytest.mark.parametrize(
    ("route", "data", "mime"),
    [
        (IngestionRoute.PAGED, born_digital_pdf(ENGLISH), PDF),
        (IngestionRoute.STRUCTURAL, docx(ENGLISH), DOCX),
    ],
)
def test_a_parser_is_let_go_of_when_its_job_gives_up(
    route: IngestionRoute, data: bytes, mime: str
) -> None:
    """The job that waits for it cannot reach the thread, or the process, it reads on."""
    cancel = threading.Event()
    slow = apart.Apart(TextParser())

    class Slow(StubPaged):
        def parse(self, data: bytes, *, language: str | None = None) -> ParsedDocument:
            cancel.set()
            return slow._run(sleep_then_echo, 60.0)  # type: ignore[return-value]

    with pytest.raises(ReaderUnavailableError):
        Pipeline(parsers={route: Slow()}).extract(data, declared_mime=mime, cancel=cancel)


def test_so_is_what_sanitises_a_pdf_before_it_is_priced(monkeypatch: pytest.MonkeyPatch) -> None:
    cancel = threading.Event()

    def slow(data: bytes) -> object:
        cancel.set()
        return apart._apart("pypdf", sleep_then_echo, 60.0, size=0)

    monkeypatch.setattr(apart, "sanitise", slow)

    with pytest.raises(ReaderUnavailableError):
        _pipeline().billing_bound(born_digital_pdf(ENGLISH), declared_mime=PDF, cancel=cancel)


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
    """A page the renderer refuses (an impossible declared size) used to vanish from the book;
    it is now an empty page, so the document's page numbers stay whole, with a warning that the
    log carries and a page record flagged `sparse_page` (§32.92), which a chunk could not."""
    real = render_module.render_pages

    def dropping_page_two(
        data: bytes, *, pages: Sequence[int] | None = None, dpi: int = 200
    ) -> tuple[PageImage, ...]:
        return tuple(image for image in real(data, pages=pages, dpi=dpi) if image.number != 2)

    monkeypatch.setattr(apart, "render", dropping_page_two)

    extraction = _pipeline(Ocr()).extract(imageless_pdf(3), declared_mime=PDF)

    assert [page.number for page in extraction.document.pages] == [1, 2, 3]
    assert extraction.document.pages[1].blocks == ()
    assert any("page 2" in warning for warning in extraction.document.warnings)


def test_a_page_whose_font_maps_to_no_unicode_is_read_by_ocr_not_indexed_as_wrong_letters() -> None:
    """The text layer decodes without an error to `&HOO 6WUXFWXUH`, so nothing the older
    signals measured objected. It is routed like any page whose layer is present and worthless
    (§10.3.3 gate 1), and a deployment with no OCR refuses it rather than indexing it."""
    data = identity_font_pdf(ENGLISH, to_unicode=False)
    ocr = Ocr()

    extraction = _pipeline(ocr).extract(data, declared_mime=PDF)

    assert ocr.calls == [(1,)]
    assert extraction.ocr_pages == (1,)
    assert "Recognised page 1." in extraction.document.pages[0].text
    with pytest.raises(pipeline_module.RouteUnavailableError):
        _pipeline(None).extract(data, declared_mime=PDF)


# ------------------------------------------------ a page the parser failed on (§32.86) ---


def test_a_page_the_parser_failed_on_is_read_by_ocr_not_dropped() -> None:
    """Docling answers `PARTIAL_SUCCESS` and drops the failed pages, so the document used to
    arrive one page short with nothing to say which, and §10.3.3 forbids exactly that: never
    dropped silently at parse time. The page is read the way a scanned one is."""
    ocr = Ocr()

    extraction = _pipeline(ocr, pages=3, unread=(2,)).extract(
        born_digital_pdf(ENGLISH, pages=3), declared_mime=PDF
    )

    assert ocr.calls == [(2,)]
    assert extraction.ocr_pages == (2,)
    assert extraction.ocr_billed == 1
    assert [page.number for page in extraction.document.pages] == [1, 2, 3]
    assert "Recognised page 2." in extraction.document.pages[1].text
    assert extraction.document.unread_pages == ()
    assert not extraction.document.born_digital
    assert {chunk.page for chunk in extraction.chunks} == {1, 2, 3}


def test_a_failed_page_that_is_also_scanned_is_read_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The branch had already sent page 1 to OCR; the parser reporting it too must not read it
    twice, nor bill it twice."""
    ocr = Ocr()
    original = apart.probe

    def one_scanned_page(data: bytes, *, language: str | None = None) -> Triage:
        triage = original(data, language=language)
        pages = (replace(triage.pages[0], character_count=0), *triage.pages[1:])
        return replace(triage, pages=pages, born_digital=False)

    monkeypatch.setattr(apart, "probe", one_scanned_page)

    extraction = _pipeline(ocr, pages=3, unread=(1, 3)).extract(
        born_digital_pdf(ENGLISH, pages=3), declared_mime=PDF
    )

    assert ocr.calls == [(1, 3)]
    assert extraction.ocr_pages == (1, 3)
    assert extraction.ocr_billed == 2
    assert "Recognised page 1." in extraction.document.pages[0].text
    assert "Recognised page 3." in extraction.document.pages[2].text
    assert " ".join(ENGLISH) in extraction.document.pages[1].text


def test_a_failed_page_with_no_ocr_engine_is_a_refusal_that_names_the_pages() -> None:
    with pytest.raises(DocumentParseError) as refused:
        _pipeline(None, pages=3, unread=(2,)).extract(
            born_digital_pdf(ENGLISH, pages=3), declared_mime=PDF
        )

    assert "2" in refused.value.reason
    assert refused.value.billed_units == 0


def test_a_failed_page_ocr_cannot_read_either_is_a_refusal_and_the_page_is_still_billed() -> None:
    """Read twice and still nothing is not a page this file will give up, and a document
    missing it would index as complete. The engine that was paid is the one named, because
    `metering.record_failure` files the spend against it."""
    ocr = Ocr(reads_nothing=True)

    with pytest.raises(DocumentParseError) as refused:
        _pipeline(ocr, pages=3, unread=(2,)).extract(
            born_digital_pdf(ENGLISH, pages=3), declared_mime=PDF
        )

    assert refused.value.engine == "counting"
    assert refused.value.billed_units == 1
    assert "2" in refused.value.reason


def test_a_refusal_for_many_pages_names_a_few_and_counts_the_rest() -> None:
    """A document timeout leaves most of a book unread; the reason is a log line, not a
    manifest."""
    unread = tuple(range(1, 31))

    with pytest.raises(DocumentParseError) as refused:
        _pipeline(None, pages=30, unread=unread).extract(
            born_digital_pdf(ENGLISH, pages=30), declared_mime=PDF
        )

    assert refused.value.reason.startswith("pages 1, 2, 3")
    assert "20 and 10 more" in refused.value.reason
    assert "30" not in refused.value.reason


def test_what_a_parser_says_about_a_document_reaches_the_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`ParsedDocument.warnings` was written by every engine and read by nothing."""
    with caplog.at_level(logging.WARNING, logger=pipeline_module.__name__):
        _pipeline(Ocr(), pages=3, unread=(2,)).extract(
            born_digital_pdf(ENGLISH, pages=3), declared_mime=PDF
        )

    logged = [
        record
        for record in caplog.records
        if record.getMessage() == "An engine reported problems reading a document"
    ]
    assert len(logged) == 1
    assert logged[0].ingestion_warnings == ["backend_failure on page 2"]  # type: ignore[attr-defined]
    assert logged[0].ingestion_warning_count == 1  # type: ignore[attr-defined]


# ------------------------------------------------------ warming the parsers (§32.89) ---


def test_each_parser_is_warmed_once_however_many_routes_it_serves() -> None:
    """One structural parser serves PAGED and STRUCTURAL; a parser with nothing to warm is
    simply skipped."""
    warmed: list[str] = []

    class Warm(StubPaged):
        def warm_up(self) -> None:
            warmed.append("structural")

    shared = Warm()
    pipeline = Pipeline(
        parsers={
            IngestionRoute.PAGED: shared,
            IngestionRoute.STRUCTURAL: shared,
            IngestionRoute.TEXT: StubPaged(),
        }
    )

    pipeline.warm_up()

    assert warmed == ["structural"]


def test_a_batch_that_will_not_render_still_reports_the_pages_read_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The renderer failing on a later batch used to raise outside the place the billed count
    is added, so the pages the vendor had already read in earlier batches were lost to the
    ledger along with the document. The ledger finds the vendor by the engine the error names."""
    real = render_module.render_pages
    calls = 0

    def failing_second(
        data: bytes, *, pages: Sequence[int] | None = None, dpi: int = 200
    ) -> tuple[PageImage, ...]:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise render_module.PageRenderError("the document could not be opened")
        return real(data, pages=pages, dpi=dpi)

    monkeypatch.setattr(apart, "render", failing_second)

    with pytest.raises(DocumentParseError) as failure:
        _pipeline(Ocr(), batch=2).extract(imageless_pdf(6), declared_mime=PDF)

    assert failure.value.billed_units == 2
    assert failure.value.engine == "counting"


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

    def forbidden(data: bytes) -> tuple[bytes, int]:
        raise AssertionError("the PDF was sanitised twice")

    monkeypatch.setattr(apart, "sanitise", forbidden)

    assert pipeline.extract(raw, declared_mime=PDF, hardened=bound.hardened).chunks


# ------------------------------------------------ the production parser table itself ---


def _production_pipeline() -> Pipeline:
    """The parsers `runtime.build_parsers` actually registers, minus the model-backed one."""
    settings = SimpleNamespace(
        model_gateway_base_url=None,
        transcription_model=None,
        model_gateway_api_key=None,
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


def _marks(old: bytes = b"", new: bytes = b"") -> bytes:
    """A workbook of marks whose parts say `new` wherever they said `old`."""
    with zipfile.ZipFile(io.BytesIO(xlsx("Marks", [["Name", "Mark"], ["Sara", 95]]))) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    assert any(old in body for body in parts.values())
    return zip_container({name: body.replace(old, new) for name, body in parts.items()})


def _marks_packed_as(method: bytes) -> bytes:
    """The same workbook, its parts stored as they are and listed as compressed by `method`."""
    listed = re.compile(rb"(PK\x01\x02.{6})\x00\x00", re.DOTALL)
    return listed.sub(lambda entry: entry[1] + method, _marks())


@pytest.mark.parametrize(
    ("mime", "data"),
    [
        pytest.param(CSV, b'name,note\nSara,"' + b"open " * 30_000, id="a quotation left open"),
        pytest.param(
            NOTEBOOK, b'{"cells": [], "n": ' + b"4" * 5_000 + b"}", id="an endless number"
        ),
        pytest.param(XLSX, _marks(b"</workbook>"), id="a part cut short"),
        pytest.param(XLSX, _marks(b' sheetId="1"'), id="a sheet without its number"),
        pytest.param(
            XLSX,
            _marks(b't="inlineStr"><is><t>Name</t></is>', b't="s"><v>0</v>'),
            id="a text kept nowhere",
        ),
        pytest.param(XLSX, _marks_packed_as(b"\x08\x00"), id="a part that does not unpack"),
        pytest.param(XLSX, _marks_packed_as(b"\x63\x00"), id="a compression nobody reads"),
        pytest.param(
            PDF,
            born_digital_pdf(ENGLISH).replace(b"[3 0 R]", b"[<</Type/Page>>]"),
            id="a page that is not one",
        ),
        pytest.param(PDF, endless_drawing_pdf(), id="a drawing that contains itself"),
        pytest.param(
            "audio/ogg",
            samples.opus()[:26] + b"\x00" + samples.opus()[27:],
            id="a recording that opens with nothing",
        ),
        pytest.param(
            "audio/mp4",
            samples.m4a()[:-72] + struct.pack(">I4sQ", 1, b"mdat", 2**64 - 1),
            id="a recording longer than any file",
        ),
    ],
)
def test_a_damaged_file_is_refused_the_first_time_it_is_read(mime: str, data: bytes) -> None:
    """Whatever its reader raises over it, a damaged file is a file that cannot be read. Any
    other error is the job's to try again, and ends by blaming the service for the file."""
    pipeline = _production_pipeline()

    with pytest.raises(DocumentParseError) as refused:
        bound = pipeline.billing_bound(data, declared_mime=mime)
        pipeline.extract(data, declared_mime=mime, hardened=bound.hardened)

    assert not isinstance(refused.value, RouteUnavailableError)


def test_a_failure_that_is_not_the_files_reaches_the_job_as_it_is() -> None:
    class Unreachable(_Echo):
        def parse(self, data: bytes, *, language: str | None = None) -> ParsedDocument:
            raise ConnectionError("no answer")

    pipeline = Pipeline(parsers={IngestionRoute.STRUCTURAL: Unreachable()})

    with pytest.raises(ConnectionError):
        pipeline.extract(docx(["A paragraph."]), declared_mime=DOCX)


def test_a_reader_that_could_not_start_is_not_held_against_the_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_process(_data: bytes, *, language: str | None = None) -> Triage:
        raise ReaderUnavailableError("a reader process could not be started")

    monkeypatch.setattr(apart, "probe", no_process)

    with pytest.raises(ReaderUnavailableError):
        _pipeline(Ocr()).extract(born_digital_pdf(ENGLISH), declared_mime=PDF)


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
    """
    sink = _Sink()

    extraction = _pipeline(Ocr(), batch=2).extract(
        imageless_pdf(5), declared_mime=PDF, page_sink=sink
    )

    assert extraction.ocr_pages == (1, 2, 3, 4, 5)
    assert [numbers for numbers, _ in sink.batches] == [(1, 2), (3, 4), (5,)]
    assert [texts for _, texts in sink.batches] == [
        {1: "Recognised page 1.", 2: "Recognised page 2."},
        {3: "Recognised page 3.", 4: "Recognised page 4."},
        {5: "Recognised page 5."},
    ]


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


# ------------------------------------------ the repetition gate in a mixed document ---


class _RepeatingPaged(StubPaged):
    """A structural parser whose pages repeat themselves, as a textbook's worked examples do."""

    def parse(self, data: bytes, *, language: str | None = None) -> ParsedDocument:
        text = " ".join(["a worked example that a textbook repeats on purpose"] * 12)
        return ParsedDocument(
            pages=tuple(
                ParsedPage(
                    number=number,
                    blocks=(
                        ParsedBlock(
                            text=text,
                            page=number,
                            bbox=Rect(top=0.1, left=0.1, width=0.5, height=0.1),
                        ),
                    ),
                )
                for number in (1, 2)
            ),
            engine=self.name,
            page_count=2,
        )


class _RepeatingOcr(Ocr):
    """An engine whose reading of a page collapses into a loop."""

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        text = " ".join(["a decoder that has entered a repetition loop repeats itself"] * 12)
        return ParsedDocument(
            pages=tuple(
                ParsedPage(
                    number=image.number,
                    blocks=(
                        ParsedBlock(
                            text=text,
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


def test_a_mixed_document_gates_repetition_on_its_ocr_pages_only() -> None:
    """The defect: one photographed page made the whole document `born_digital=False`, and
    gate 2 — built for a decoder's collapse — then flagged every born-digital page whose text
    layer legitimately repeats itself. Page 1 is the text layer, page 2 the recognised one."""
    from tests.eulen.knowledge.ingestion.test_pipeline import _two_page_mixed_pdf

    extraction = Pipeline(
        parsers={IngestionRoute.PAGED: _RepeatingPaged(2)}, ocr_engine=_RepeatingOcr()
    ).extract(_two_page_mixed_pdf(), declared_mime=PDF, language="en")

    assert extraction.ocr_pages == (2,)
    by_page = {piece.page: piece.quality_flags for piece in extraction.chunks}
    assert QualityFlag.REPETITION_COLLAPSE not in by_page[1]
    assert QualityFlag.REPETITION_COLLAPSE in by_page[2]


def test_a_fully_scanned_document_still_gates_every_page() -> None:
    extraction = Pipeline(
        parsers={IngestionRoute.PAGED: StubPaged(2)}, ocr_engine=_RepeatingOcr()
    ).extract(imageless_pdf(2), declared_mime=PDF, language="en")

    assert extraction.ocr_pages == (1, 2)
    assert all(
        QualityFlag.REPETITION_COLLAPSE in piece.quality_flags for piece in extraction.chunks
    )
