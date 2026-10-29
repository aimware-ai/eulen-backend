"""The shared pipeline, and the two verification items that only it can hold.

**"Born-digital documents consume no OCR budget — asserted by instrumentation, not
inspection"** (plan §9, §10.3.2). `Extraction.ocr_pages` is that instrument: a test that read
the code would keep passing on a pipeline that had quietly started spending, and this one
counts.

**"Magic-byte mismatch is rejected before parsing"** (plan §9). The counting engine below
records every call it receives, so "before parsing" is an assertion about a number rather than
about an ordering somebody read.

The OCR engine here is a **counting double** rather than a real recognition model, and that is
the right instrument for this module's question: what is being measured is which pages the
pipeline *routes*, not what an engine reads. `test_ocr.py` scores the real engine.
"""

from __future__ import annotations

import io
from collections.abc import Sequence

import pytest

from eulen.knowledge.geometry import Rect
from eulen.knowledge.ingestion.parsers import (
    PageImage,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
)
from eulen.knowledge.ingestion.pipeline import (
    MIXED_ENGINE_SEPARATOR,
    Pipeline,
    RouteUnavailableError,
)
from eulen.knowledge.ingestion.plain import CitationParser, SpreadsheetParser, TextParser
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.ingestion.sniff import UnrecognisedUploadError
from eulen.knowledge.ingestion.structural import DoclingParser
from tests.eulen.knowledge.ingestion.conftest import (
    HIDDEN_TEXT_LINES,
    born_digital_pdf,
    docx,
    hidden_text_pdf,
    imageless_pdf,
    png,
    require_docling_models,
)

PDF = "application/pdf"
PNG = "image/png"
TEXT = "text/plain"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

DENSE = [
    "Cell Structure and Function",
    "The mitochondrion is the site of oxidative phosphorylation in eukaryotic",
    "cells. Chloroplasts capture light energy and convert it into chemical",
    "energy stored as carbohydrate, which the cell later respires.",
    "Ribosomes assemble polypeptides from messenger RNA templates.",
]


class CountingOcr:
    """An `OcrEngine` that records which pages it was asked to read.

    A double for the *engine*, not for the pipeline: what this module measures is the routing
    decision, and a real recognition model would answer the same routing question far more
    slowly and with a network download attached.
    """

    def __init__(self, *, available: bool = True, handwriting: bool = False) -> None:
        self.seen: list[int] = []
        self.calls = 0
        self._available = available
        self._handwriting = handwriting

    @property
    def name(self) -> str:
        return "counting"

    def available(self) -> bool:
        return self._available

    def handles_handwriting(self) -> bool:
        return self._handwriting

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        self.calls += 1
        self.seen.extend(image.number for image in images)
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
            engine="counting",
            born_digital=False,
            page_count=len(images),
        )


class CountingParser:
    """A `DocumentParser` that records every call, so "before parsing" is countable."""

    def __init__(self, *, available: bool = True) -> None:
        self.calls = 0
        self._available = available

    @property
    def name(self) -> str:
        return "counting-parser"

    def available(self) -> bool:
        return self._available

    def parse(self, data: bytes, *, language: str | None = None) -> ParsedDocument:
        self.calls += 1
        return ParsedDocument(blocks=(ParsedBlock(text="parsed"),), engine=self.name)


def _pipeline(ocr: CountingOcr | None = None, **parsers: object) -> Pipeline:
    # A PDF reaching these parsers is what makes Docling resolve its weights, so the asset is
    # asked for here: the module reads real PDFs through this pipeline in a dozen tests, and a
    # machine without the weights should be told so rather than shown a parse failure.
    require_docling_models()
    resolved = {
        IngestionRoute.PAGED: DoclingParser(),
        IngestionRoute.STRUCTURAL: DoclingParser(),
        IngestionRoute.SPREADSHEET: SpreadsheetParser(),
        IngestionRoute.TEXT: TextParser(),
        IngestionRoute.CITATION: CitationParser(),
    }
    if ocr is not None:
        resolved[IngestionRoute.IMAGE] = _OcrAdapter(ocr)
    resolved.update(parsers)  # type: ignore[arg-type]
    return Pipeline(parsers=resolved, ocr_engine=ocr)  # type: ignore[arg-type]


class _OcrAdapter:
    """The image route's parser, over a counting engine."""

    def __init__(self, engine: CountingOcr) -> None:
        self._engine = engine

    @property
    def name(self) -> str:
        return self._engine.name

    def available(self) -> bool:
        return self._engine.available()

    def parse(self, data: bytes, *, language: str | None = None) -> ParsedDocument:
        from eulen.knowledge.ingestion.render import single_image

        return self._engine.recognise((single_image(data),), language=language)


# --------------------------------------- the branch, asserted by instrumentation ---


def test_a_born_digital_pdf_consumes_no_ocr_budget() -> None:
    """§10.3.2's verification item, and the largest cost lever in the pipeline.

    Counted rather than inspected: `ocr_pages` is empty and the engine was never called, so a
    pipeline that quietly started spending would fail this rather than keep passing.
    """
    ocr = CountingOcr()

    extraction = _pipeline(ocr).extract(born_digital_pdf(DENSE), declared_mime=PDF, language="en")

    assert extraction.ocr_pages == ()
    assert ocr.calls == 0
    assert ocr.seen == []
    assert extraction.document.born_digital
    assert extraction.page_images == ()


def test_a_scanned_pdf_routes_every_page_to_ocr() -> None:
    ocr = CountingOcr()

    extraction = _pipeline(ocr).extract(imageless_pdf(3), declared_mime=PDF)

    assert extraction.ocr_pages == (1, 2, 3)
    assert ocr.seen == [1, 2, 3]
    assert not extraction.document.born_digital


def test_the_branch_records_what_it_measured() -> None:
    """The triage travels with the extraction, so a run report can publish precision and
    recall rather than only a verdict (§10.3.3)."""
    extraction = _pipeline(CountingOcr()).extract(
        born_digital_pdf(DENSE, pages=2), declared_mime=PDF, language="en"
    )

    assert extraction.triage is not None
    assert extraction.triage.page_count == 2
    assert extraction.triage.scanned_pages == ()


def test_a_non_paginated_route_has_no_triage() -> None:
    """The born-digital question does not arise for a DOCX, and reporting one would be
    reporting a measurement nobody took."""
    extraction = _pipeline().extract(docx(["A paragraph."]), declared_mime=DOCX)

    assert extraction.triage is None
    assert extraction.ocr_pages == ()


def test_a_scan_with_no_ocr_engine_is_refused_rather_than_indexed_empty() -> None:
    """A page routed to OCR with no engine to read it is a route this deployment does not
    serve, which is a refusal — not a document with no content (§32.44)."""
    with pytest.raises(RouteUnavailableError):
        _pipeline(CountingOcr(available=False)).extract(imageless_pdf(1), declared_mime=PDF)


def test_a_mixed_document_records_both_engines() -> None:
    """A born-digital textbook with a photographed appendix is a real and common shape.

    Recording only the engine that read most of it would make §10.3.4's per-engine quality
    attribution wrong for exactly the documents where it matters most.
    """
    ocr = CountingOcr()
    # Page 1 carries text; page 2 does not — a two-page PDF built from one born-digital page
    # and one blank one is exactly the mixed case.
    mixed = _two_page_mixed_pdf()

    extraction = _pipeline(ocr).extract(mixed, declared_mime=PDF, language="en")

    assert extraction.ocr_pages == (2,)
    assert ocr.seen == [2]
    assert MIXED_ENGINE_SEPARATOR in extraction.document.engine
    assert not extraction.document.born_digital


def _two_page_mixed_pdf() -> bytes:
    """A PDF whose first page carries text and whose second does not."""
    from tests.eulen.knowledge.ingestion.conftest import _assemble, _content_stream

    content = _content_stream(DENSE)
    return _assemble(
        [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R 5 0 R] /Count 2 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 6 0 R >> >> /Contents 4 0 R >>",
            b"<< /Length "
            + str(len(content)).encode()
            + b" >>\nstream\n"
            + content
            + b"\nendstream",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        ]
    )


# --------------------------------------------------- the sniff runs before parsing ---


def test_a_type_mismatch_is_refused_before_any_parser_is_called() -> None:
    """Plan §9's verification item, counted rather than inspected."""
    parser = CountingParser()
    pipeline = _pipeline(**{IngestionRoute.TEXT: parser})  # type: ignore[arg-type]

    with pytest.raises(UnrecognisedUploadError):
        pipeline.extract(png(), declared_mime=TEXT)

    assert parser.calls == 0


def test_a_pdf_is_sanitised_before_it_is_parsed() -> None:
    """The order §21.6 fixes: active content is gone before any parser or OCR engine sees the
    bytes."""
    from tests.eulen.knowledge.ingestion.conftest import active_content_pdf

    extraction = _pipeline(CountingOcr()).extract(
        active_content_pdf(), declared_mime=PDF, language="en"
    )

    assert "Photosynthesis" in extraction.document.text


# ------------------------------------------------------------- routes and offers ---


def test_available_routes_reflect_what_the_engines_report() -> None:
    """What the accepted-type registry is filtered by (§7.6's first property, §32.44)."""
    with_ocr = _pipeline(CountingOcr()).available_routes()
    without_ocr = _pipeline().available_routes()

    assert IngestionRoute.IMAGE in with_ocr
    assert IngestionRoute.IMAGE not in without_ocr
    assert IngestionRoute.TEXT in without_ocr


def test_an_unserved_route_refuses_rather_than_crashing() -> None:
    """Reachable only by a client that ignored the capabilities endpoint, and it ends as an
    honest typed refusal."""
    pipeline = Pipeline(parsers={IngestionRoute.TEXT: TextParser()})

    with pytest.raises(RouteUnavailableError):
        pipeline.extract(png(), declared_mime=PNG)


_FUNCTIONS = "".join(
    f"def step_{index}(value):\n"
    f"    first = value + {index}  # the first half of the body\n"
    f"    second = first * {index}  # still the first half\n\n"
    f"    third = second - {index}  # the second half of the body\n"
    f"    return third\n\n\n"
    for index in range(12)
)
"""Functions that each hold a blank line, several to a chunk of `_TARGET`."""

_TARGET = 600


def _functions_read(filename: str | None, mime: str = "text/x-source") -> tuple[str, ...]:
    pipeline = Pipeline(parsers={IngestionRoute.TEXT: TextParser()}, chunk_characters=_TARGET)
    extraction = pipeline.extract(_FUNCTIONS.encode(), declared_mime=mime, filename=filename)
    return tuple(piece.text for piece in extraction.chunks)


def test_a_python_upload_is_chunked_along_its_definitions() -> None:
    """The name the file was uploaded under reaches the text route, and a `.py` file is cut
    between definitions, at the chunk target the pipeline packs to."""
    chunks = _functions_read("solver.py")

    for index in range(12):
        function = _FUNCTIONS.split("\n\n\n")[index]
        assert any(function in chunk for chunk in chunks), f"step_{index} was divided"


_GO = "".join(
    f"func step{index}(value int) int {{\n"
    + "".join(
        f"\tfirst{line} := value + {line} // the first half\n" for line in range(3 + index % 3)
    )
    + "\n"
    + "".join(
        f"\tsecond{line} := first{line} * 2 // the second half\n" for line in range(3 + index % 4)
    )
    + "\treturn value\n}\n\n"
    for index in range(16)
)
"""Go functions that each hold a blank line, of varied length, several to a chunk."""


def _go_read(filename: str | None) -> tuple[str, ...]:
    pipeline = Pipeline(parsers={IngestionRoute.TEXT: TextParser()}, chunk_characters=_TARGET)
    extraction = pipeline.extract(_GO.encode(), declared_mime="text/x-source", filename=filename)
    return tuple(piece.text for piece in extraction.chunks)


def test_a_go_upload_is_chunked_where_its_brackets_close() -> None:
    """A bracket language's name routes it to its family (§32.99), and each function lands
    whole in a chunk — which blank-line blocks, under a name the route does not know, do not
    manage."""
    functions = [function + "}" for function in _GO.split("}\n\n") if function.strip()]

    def whole(chunks: tuple[str, ...]) -> int:
        return sum(any(function in chunk for chunk in chunks) for function in functions)

    assert whole(_go_read("main.go")) == len(functions)
    assert whole(_go_read("main.unknown")) < len(functions)


def test_a_source_upload_keeps_its_indentation_whatever_its_name() -> None:
    for filename in ("solver.go", None):
        chunks = _functions_read(filename)

        lines = set(_FUNCTIONS.splitlines())
        assert all(line in lines for chunk in chunks for line in chunk.splitlines())


def test_a_plain_text_upload_is_still_read_as_prose() -> None:
    """Only the verified type decides the structure: a `.py` name on plain text is prose."""
    chunks = _functions_read("solver.py", mime=TEXT)

    assert chunks
    assert all(not chunk.startswith(" ") for chunk in chunks)


# ----------------------------------------------------------------- what comes out ---


def test_the_extraction_carries_citable_chunks() -> None:
    extraction = _pipeline().extract(born_digital_pdf(DENSE), declared_mime=PDF, language="en")

    assert extraction.chunks
    assert all(piece.page == 1 for piece in extraction.chunks)
    assert all(piece.bbox is not None for piece in extraction.chunks)


def test_parse_confidence_is_absent_where_nothing_measured_one() -> None:
    """A structural parser measures none, and averaging an absent number into `1.0` would put
    a fabricated figure into the column §10.3.3's ranking reads."""
    extraction = _pipeline().extract(born_digital_pdf(DENSE), declared_mime=PDF, language="en")

    assert extraction.parse_confidence is None


def test_parse_confidence_is_the_mean_where_an_engine_reported_one() -> None:
    ocr = CountingOcr()

    extraction = _pipeline(ocr).extract(imageless_pdf(2), declared_mime=PDF)

    assert extraction.parse_confidence == pytest.approx(0.9)


def test_a_born_digital_upload_renders_nothing() -> None:
    """A student's own upload *is* served back to them, so only the pages OCR already
    rendered are ever kept (§4.3). The batch path renders a book's every page itself, a batch
    at a time (`batch.BookLibraryIngestor._retain_pages`), so the pipeline renders none."""
    extraction = _pipeline(CountingOcr()).extract(
        born_digital_pdf(DENSE, pages=2), declared_mime=PDF, language="en"
    )

    assert extraction.page_images == ()
    assert extraction.ocr_pages == ()


# ------------------------------------------ nothing is discarded as hidden (§32.85) ---


def test_text_a_pdf_hides_from_a_reader_stays_in_the_layer_eulen_hands_the_parser() -> None:
    """§32.85, pinned where Eulen's own code decides. An uploaded PDF is the student's own file
    and ambiguity biases toward retention (§32.81): white text, invisible text (render mode 3,
    which is how a scanner's OCR layer is written), a one-point font, a layer the document
    switches off and text under a rectangle are all in the text layer of the sanitised file the
    parser is given, and nothing between the upload and the parser removes them. Measured on
    contrast filtering, the one rule that finds the first of these: 285 characters flagged across
    11 real PDFs, none of them hidden.

    If this fails, a filter has been added to the upload path: that is a decision to reopen
    §32.85 for, not a bug to fix here."""
    from docling_parse.pdf_parser import DoclingPdfParser

    from eulen.knowledge.ingestion.hardening import sanitise_pdf

    page = (
        DoclingPdfParser().load(io.BytesIO(sanitise_pdf(hidden_text_pdf())), lazy=True).get_page(1)
    )
    layer = " ".join(cell.text for cell in page.textline_cells)

    assert [kind for kind, line in HIDDEN_TEXT_LINES.items() if line not in layer] == []


@pytest.mark.skipif(
    not DoclingParser().available(),
    reason="The ingestion dependency group is not installed; the structural parser is absent.",
)
def test_hidden_text_is_indexed_whatever_the_layout_model_makes_of_it() -> None:
    """The same file through the whole pipeline. The line under the black rectangle reached the
    chunks on one machine and not on another (CI run 38984504359): the layout model's reading
    of a filled shape differs with the hardware. The parser now puts back any line of the text
    layer the model dropped (§32.91), so all five kinds are indexed wherever this runs."""
    pipeline = Pipeline(parsers={IngestionRoute.PAGED: DoclingParser()})

    extraction = pipeline.extract(hidden_text_pdf(), declared_mime=PDF)

    indexed = " ".join(" ".join(chunk.text.split()) for chunk in extraction.chunks)
    assert extraction.document.born_digital
    assert [kind for kind, line in HIDDEN_TEXT_LINES.items() if line not in indexed] == []
