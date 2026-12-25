"""§32.12's structural parser, and the one line in it that decides the largest cost item.

**`do_ocr=False` is asserted by instrumentation.** Docling's PDF pipeline enables OCR by
default; a parser that quietly re-enabled it would spend the budget §10.3.2's branch exists to
save, and no test that read the configuration would notice. What is measured here is that a
born-digital parse produces a document that says it was born-digital and blocks that carry no
recognition confidence — the two things an OCR pass would change.

**The coordinate assertions are exact**, because the fixture's text layout is known: the first
line's baseline is at 720 points on a 792-point page, which puts its top near
`(792 - 730) / 792`. A transform that was wrong by the crop offset or by the vertical flip
would land somewhere plausible and wrong, which is the failure `geometry.py` exists to prevent.

These tests need the ingestion dependency group. They **skip** where it is absent rather than
fail, following the suite's posture for a real dependency (§29.3) — and the coverage floor is
what stops that passing silently in CI, which installs every group.
"""

from __future__ import annotations

import io
import logging
import sys
import zipfile
from collections.abc import Callable
from functools import partial
from typing import Any

import pytest

from eulen.knowledge.geometry import Rect
from eulen.knowledge.ingestion import structural
from eulen.knowledge.ingestion.parsers import BlockKind
from eulen.knowledge.ingestion.structural import ENGINE_NAME, DoclingParser
from tests.eulen.knowledge.ingestion.conftest import (
    FIRST_LINE_BASELINE,
    LEFT_MARGIN,
    PAGE_HEIGHT,
    PAGE_WIDTH,
    arabic_pdf,
    born_digital_pdf,
    docx,
    png,
    pptx,
    require_docling_models,
    xlsx,
    zip_container,
)

pytestmark = pytest.mark.skipif(
    not DoclingParser().available(),
    reason="The ingestion dependency group is not installed; the structural parser is absent.",
)

LINES = [
    "Cell Structure and Function",
    "The mitochondrion is the site of oxidative phosphorylation in eukaryotic",
    "cells. Chloroplasts capture light energy and convert it into chemical",
    "energy stored as carbohydrate, which the cell later respires.",
]


@pytest.fixture(scope="module")
def parser() -> DoclingParser:
    """One parser for the module.

    Docling loads a layout model on first construction; building one per test would reload it
    per test, which is also why production keeps one process for it (`apart.py`) — and those
    weights are what `require_docling_models` asks for before a test builds this one, since a
    machine without them fails inside the first PDF parse rather than here.
    """
    require_docling_models()
    return DoclingParser()


def test_asking_whether_docling_is_installed_does_not_load_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The API asks as it starts, and would hold the libraries for as long as it runs."""
    for name in [name for name in sys.modules if name.partition(".")[0] == "docling"]:
        monkeypatch.delitem(sys.modules, name)

    assert DoclingParser().available()
    assert "docling" not in sys.modules


# ------------------------------------------------------------------------ the PDF ---


def test_a_born_digital_pdf_is_read_without_ocr(parser: DoclingParser) -> None:
    """§10.3.2, at the engine rather than at the branch.

    `born_digital` is what the ingestion cost model turns on, and a block carrying a
    recognition confidence would be a block an OCR pass produced.
    """
    document = parser.parse(born_digital_pdf(LINES))

    assert document.engine == ENGINE_NAME
    assert document.born_digital
    assert all(block.confidence is None for block in document.all_blocks)


def test_the_text_layer_is_extracted_exactly(parser: DoclingParser) -> None:
    """ "Extracted directly and exactly" (§10.3.2) — not approximately."""
    body = parser.parse(born_digital_pdf(LINES)).text

    assert "mitochondrion" in body
    assert "Chloroplasts capture light energy" in body


def test_every_block_carries_a_page_and_a_rectangle(parser: DoclingParser) -> None:
    """§10.4's addressing primitive, which `EULEN_UX_BLUEPRINT.md` §6.2's promise depends
    on."""
    document = parser.parse(born_digital_pdf(LINES))

    assert document.pages
    for page in document.pages:
        assert page.blocks
        for block in page.blocks:
            assert block.page == page.number
            assert block.bbox is not None


def test_a_rectangle_lands_where_the_text_was_drawn(parser: DoclingParser) -> None:
    """The exact assertion `geometry.py` exists to make possible.

    The first line's baseline sits at 720 points on a 792-point page, so its top is a little
    above `(792 - 720 - 14) / 792`. A transform wrong by the crop offset or by the vertical
    flip would put it somewhere plausible and wrong.
    """
    document = parser.parse(born_digital_pdf(LINES))
    first = document.pages[0].blocks[0]

    assert first.bbox is not None
    expected_top = (PAGE_HEIGHT - FIRST_LINE_BASELINE - 14.0) / PAGE_HEIGHT

    assert first.bbox.top == pytest.approx(expected_top, abs=0.02)
    assert first.bbox.left == pytest.approx(LEFT_MARGIN / PAGE_WIDTH, abs=0.02)


def test_a_multi_page_pdf_reports_every_page(parser: DoclingParser) -> None:
    document = parser.parse(born_digital_pdf(LINES, pages=2))

    assert document.page_count == 2
    assert {page.number for page in document.pages} == {1, 2}


def _drawn_text(data: bytes) -> tuple[float, float, float, float]:
    """Where the page's text is, as a viewer draws it: `(left, top, right, bottom)` as
    fractions of the rendered page, measured from PDFium's own picture of it.

    The reference is independent of Docling and of `geometry.py` both, which is what lets it
    check either: it honours `/Rotate` and `CropBox` the way any viewer does."""
    import numpy
    import pypdfium2

    picture = pypdfium2.PdfDocument(data)[0].render(scale=1.0).to_numpy()
    rows, columns = numpy.where(picture[..., :3].min(axis=2) < 160)
    height, width = picture.shape[:2]
    return (
        columns.min() / width,
        rows.min() / height,
        (columns.max() + 1) / width,
        (rows.max() + 1) / height,
    )


@pytest.mark.parametrize("crop", [None, "36 36 576 756"])
@pytest.mark.parametrize("rotate", [0, 90, 180, 270])
def test_docling_reports_provenance_in_the_rotated_cropped_page_it_sizes(
    parser: DoclingParser, rotate: int, crop: str | None
) -> None:
    """`_page_geometry` hands `normalise` the size Docling reports and nothing else, on the
    premise that Docling has already turned and trimmed the page. That premise was
    asserted in a docstring and never measured; the older rotation test only held that boxes
    stay inside the unit square, which a box in the wrong quadrant also does.

    Measured here against where PDFium draws the same text, at all four rotations and with an
    inset `CropBox` whose origin is not the `MediaBox`'s: the union of the rectangles lands on
    the drawn text to within a hundredth of the page. A Docling that stopped doing this would
    put every highlight in the wrong place by a plausible amount."""
    import re

    data = born_digital_pdf(LINES, rotate=rotate)
    if crop is not None:
        data = re.sub(rb"/Rotate", b"/CropBox [" + crop.encode() + b"] /Rotate", data, count=1)

    rects = [block.bbox for block in parser.parse(data).all_blocks if block.bbox is not None]
    assert rects
    reported = (
        min(rect.left for rect in rects),
        min(rect.top for rect in rects),
        max(rect.left + rect.width for rect in rects),
        max(rect.top + rect.height for rect in rects),
    )

    assert reported == pytest.approx(_drawn_text(data), abs=0.01)


def test_a_rotated_page_is_still_addressed_within_the_page(parser: DoclingParser) -> None:
    """`/Rotate` is one of §10.4's three named caveats.

    A box that is correct in the file and drawn in the wrong place on screen is wrong by an
    amount that looks like a plausible layout rather than an obvious bug — so what is asserted
    is that every rectangle stays inside the rendered page.
    """
    document = parser.parse(born_digital_pdf(LINES, rotate=90))

    for block in document.all_blocks:
        if block.bbox is None:
            continue
        assert 0.0 <= block.bbox.top <= 1.0
        assert 0.0 <= block.bbox.left <= 1.0
        assert block.bbox.top + block.bbox.height <= 1.0 + 1e-6
        assert block.bbox.left + block.bbox.width <= 1.0 + 1e-6


def test_the_pdf_pipeline_bounds_what_it_holds_between_stages() -> None:
    """Read back from the converter the parser actually builds, not from the constant.

    Docling's default queue of 100 pages per stage ran out of memory 18 seconds into a
    383-page scanned manual; the bound is what lets a worker finish a scanned book at all. A
    refactor that rebuilt the pipeline options and dropped the line would pass every other test
    here — the fixtures are two pages — and fail only on the first real scan.
    """
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions

    from eulen.knowledge.ingestion.structural import PIPELINE_QUEUE_MAX_SIZE

    converter = DoclingParser()._build()
    options = converter.format_to_options[InputFormat.PDF].pipeline_options

    # `pipeline_options` is declared `PipelineOptions | None`, and the queue bound lives on
    # the PDF subclass — so this is the assertion that the PDF format is still configured
    # with PDF options at all, not a formality to satisfy the type checker.
    assert isinstance(options, PdfPipelineOptions)
    assert options.queue_max_size == PIPELINE_QUEUE_MAX_SIZE
    assert PIPELINE_QUEUE_MAX_SIZE < 4


def test_the_converter_is_built_to_refuse_every_format_the_registry_does_not_route_to_it() -> None:
    """Read back from the converter the parser actually builds. `format_options` configures a
    format and restricts nothing, so a converter built without `allowed_formats` enables all 31
    of Docling's input formats (§7.6, §21.6: no parser touches bytes that failed registry
    validation)."""
    from docling.datamodel.base_models import InputFormat

    converter = DoclingParser()._build()

    assert set(converter.allowed_formats) == {
        InputFormat.PDF,
        InputFormat.DOCX,
        InputFormat.PPTX,
    }
    assert len(list(InputFormat)) > len(converter.allowed_formats)


def test_a_container_that_passes_the_docx_sniff_but_reads_as_another_format_is_refused(
    parser: DoclingParser,
) -> None:
    """The registry's DOCX row checks member names only, so a workbook that also carries
    `word/document.xml` is a DOCX to the sniffer and a workbook to Docling's own guess.
    Unrestricted, it was read as one; now it ends as a refusal naming the status."""
    from eulen.knowledge.ingestion.parsers import DocumentParseError
    from eulen.knowledge.ingestion.sniff import sniff

    docx_mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    workbook = _members(xlsx("Marks", [["Student", "Mark"], ["Amal", 17]]))
    package = zip_container({**workbook, "word/document.xml": b"<w:document/>"})

    assert sniff(package, declared=docx_mime).mime == docx_mime
    with pytest.raises(DocumentParseError, match="skipped"):
        parser.parse(package)


# ------------------------------------------------------------------ Office formats ---


def test_a_docx_is_read_and_has_no_pages(parser: DoclingParser) -> None:
    """Pagination is a rendering property of a word processor, not of the file.

    Two containers rather than one on `ParsedDocument` is what makes "this has no pages" a
    different fact from "this parser forgot to record them".
    """
    document = parser.parse(docx(["Chloroplasts capture light energy."], heading="Cell Structure"))

    assert document.pages == ()
    assert document.blocks
    assert all(block.page is None and block.bbox is None for block in document.blocks)
    assert "Chloroplasts capture light energy." in document.text


def test_a_docx_heading_is_labelled_as_one(parser: DoclingParser) -> None:
    """The label is what §10.3.1's cleaning stage reads, so it has to survive the parse."""
    document = parser.parse(docx(["A paragraph."], heading="Cell Structure"))

    assert any(block.kind is BlockKind.HEADING for block in document.blocks)


def test_a_pptx_yields_real_text_rather_than_a_title_slide(parser: DoclingParser) -> None:
    """§7.6: lecture slides "need real text and diagram extraction, not a title-slide OCR"."""
    document = parser.parse(
        pptx(
            [
                ("Oxidative Phosphorylation", "The electron transport chain builds a gradient."),
                ("Carbon Fixation", "The Calvin cycle assembles triose phosphate."),
            ]
        )
    )

    body = document.text

    assert "electron transport chain" in body
    assert "Calvin cycle" in body


def test_a_slides_text_is_placed_where_it_is_on_the_slide(parser: DoclingParser) -> None:
    """A slide is measured from its top edge and a PDF page from its foot."""
    from pptx import Presentation
    from pptx.util import Inches

    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    for text, top in (("At the top", 0.3), ("At the foot", 6.6)):
        box = slide.shapes.add_textbox(Inches(1), Inches(top), Inches(4), Inches(0.6))
        box.text_frame.text = text
    buffer = io.BytesIO()
    presentation.save(buffer)

    placed = {block.text: block.bbox for block in parser.parse(buffer.getvalue()).all_blocks}

    assert {text: rect and round(rect.top, 2) for text, rect in placed.items()} == {
        "At the top": 0.04,
        "At the foot": 0.88,
    }


def _saved(document: Any) -> bytes:
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _deck(*slides: tuple[str, str]) -> Any:
    """A deck of titled slides, each with the notes its lecturer wrote under it."""
    from pptx import Presentation

    presentation = Presentation()
    for title, notes in slides:
        slide = presentation.slides.add_slide(presentation.slide_layouts[5])
        slide.shapes.title.text = title
        if notes:
            slide.notes_slide.notes_text_frame.text = notes
    return presentation


def test_a_slides_notes_are_read_after_it_and_named_in_their_own_language(
    parser: DoclingParser,
) -> None:
    """They were left out, and a lecture is often in them. They are not on the slide, so what
    stands before them says where they are, and their place is all of it (§32.148)."""
    document = parser.parse(
        _saved(
            _deck(
                ("Mitosis", "Prophase takes longest.\nAsk who has seen it."),
                ("Meiosis", ""),
                ("الانقسام", "اسألهم عن المراحل."),
            )
        )
    )

    assert [[block.text for block in page.blocks] for page in document.pages] == [
        ["Mitosis", "Speaker notes: Prophase takes longest.\nAsk who has seen it."],
        ["Meiosis"],
        ["الانقسام", "ملاحظات المتحدث: اسألهم عن المراحل."],
    ]
    assert document.pages[0].blocks[1].bbox == Rect(top=0.0, left=0.0, width=1.0, height=1.0)
    assert document.blocks == ()


def _commented_report(paragraph: str) -> bytes:
    from docx import Document

    document = Document()
    commented = document.add_paragraph(paragraph)
    document.add_comment(commented.runs, text="Which test was it?", author="A. Reader")
    return _saved(document)


def _commented_deck(title: str, *, modern: bool = False) -> bytes:
    """A deck with one comment on its first slide, as PowerPoint wrote them until 2021 or since."""
    from pptx.opc.constants import RELATIONSHIP_TYPE
    from pptx.opc.package import Part
    from pptx.opc.packuri import PackURI

    presentation = _deck((title, ""))
    slide = presentation.slides[0].part
    if modern:
        name, kind = "modernComment_100_0", "application/vnd.ms-powerpoint.comments+xml"
        related = "http://schemas.microsoft.com/office/2018/10/relationships/comments"
        written = (
            b'<p188:cmLst xmlns:p188="http://schemas.microsoft.com/office/powerpoint/2018/8/main"'
            b' xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            b'<p188:cm id="{1}" authorId="{2}"><p188:txBody><a:p><a:r><a:t>Which test was it?'
            b"</a:t></a:r></a:p></p188:txBody></p188:cm></p188:cmLst>"
        )
    else:
        name, related = "comment1", RELATIONSHIP_TYPE.COMMENTS
        kind = "application/vnd.openxmlformats-officedocument.presentationml.comments+xml"
        written = (
            b'<p:cmLst xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
            b'<p:cm authorId="0" idx="1"><p:text>Which test was it?</p:text></p:cm></p:cmLst>'
        )
    uri = PackURI(f"/ppt/comments/{name}.xml")
    slide.relate_to(Part(uri, kind, slide.package, written), related)
    return _saved(presentation)


@pytest.mark.parametrize(
    ("file", "said"),
    [
        (partial(_commented_report, "The result is significant."), "en"),
        (partial(_commented_report, "النتيجة مهمة."), "ar"),
        (partial(_commented_deck, "The result is significant."), "en"),
        (partial(_commented_deck, "The result is significant.", modern=True), "en"),
    ],
    ids=["report", "arabic-report", "deck", "modern-deck"],
)
def test_comments_are_not_read_and_the_file_says_so(
    parser: DoclingParser, file: Callable[[], bytes], said: str
) -> None:
    """A comment is what somebody said of the file, under their name. A student who asks about
    them has to be told that Eulen has not seen them, not that there are none (§32.148)."""
    [own, line] = [block.text for block in parser.parse(file()).all_blocks]

    assert "test" not in own
    assert line == structural.COMMENTS_LEFT_OUT[said]


@pytest.mark.parametrize(
    "file",
    [partial(docx, ["Nobody said a thing of this."]), partial(_commented_deck, "")],
    ids=["none", "alone"],
)
def test_a_file_says_nothing_of_comments_it_has_none_of_or_has_alone(
    parser: DoclingParser, file: Callable[[], bytes]
) -> None:
    """A file without a word in it is still an empty one, whatever was said about it."""
    assert "comments" not in parser.parse(file()).text


def test_what_a_file_does_not_show_is_read_like_the_rest(parser: DoclingParser) -> None:
    """A PDF's hidden text is kept (§32.85). A hidden slide and a hidden paragraph were dropped,
    and whoever has the file can see both."""
    from docx import Document

    deck = _deck(("Shown", ""), ("Kept for questions", "Only if they ask."))
    deck.slides[1]._element.set("show", "0")
    report = Document()
    report.add_paragraph("Shown.")
    report.add_paragraph().add_run("The model answer.").font.hidden = True

    assert [block.text for block in parser.parse(_saved(deck)).pages[1].blocks] == [
        "Kept for questions",
        "Speaker notes: Only if they ask.",
    ]
    assert [block.text for block in parser.parse(_saved(report)).blocks] == [
        "Shown.",
        "The model answer.",
    ]


def _illustrated_report(picture: bytes) -> bytes:
    from docx import Document

    document = Document()
    paragraph = document.add_paragraph("The organelle ")
    paragraph.add_run().add_picture(io.BytesIO(picture))
    paragraph.add_run(" makes ATP.")
    document.add_picture(io.BytesIO(picture))
    document.add_paragraph("Figure 1. A cell.", style="Caption")
    cell = document.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0]
    cell.add_run("Beside it, ")
    cell.add_run().add_picture(io.BytesIO(picture))
    cell.add_run("a nucleus.")
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _illustrated_deck(picture: bytes) -> bytes:
    from pptx import Presentation

    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[8])
    title, frame, caption = slide.placeholders
    title.text = "The organelle"
    frame.insert_picture(io.BytesIO(picture))
    caption.text = "Figure 1. A cell."
    slide.shapes.add_group_shape().shapes.add_picture(io.BytesIO(picture), 0, 0)
    buffer = io.BytesIO()
    presentation.save(buffer)
    return buffer.getvalue()


def _members(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as parts:
        return {name: parts.read(name) for name in parts.namelist()}


def _disguised_report(picture: bytes) -> bytes:
    """A report whose picture is neither where Word keeps one nor named as one."""
    members = _members(_illustrated_report(picture))
    members["word/picture.xml"] = members.pop("word/media/image1.png")
    links = "word/_rels/document.xml.rels"
    members[links] = members[links].replace(b"media/image1.png", b"picture.xml")
    return zip_container(members)


def _charted_deck(picture: bytes) -> bytes:
    """A chart keeps its numbers in a workbook inside the deck, and again beside the drawing."""
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE

    presentation = Presentation(io.BytesIO(_illustrated_deck(picture)))
    numbers: Any = CategoryChartData()  # type: ignore[no-untyped-call]
    numbers.categories = ["Amman", "Irbid"]
    numbers.add_series("Yield", (17, 23))
    presentation.slides[0].shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED, 0, 0, 5_000_000, 3_000_000, numbers
    )
    buffer = io.BytesIO()
    presentation.save(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize(
    "illustrated", [_illustrated_report, _illustrated_deck, _disguised_report, _charted_deck]
)
def test_no_picture_is_decoded_and_every_word_is_read(
    parser: DoclingParser, monkeypatch: pytest.MonkeyPatch, illustrated: Callable[[bytes], bytes]
) -> None:
    """Docling decodes each and encodes it again to keep, which takes two seconds a photo."""
    from PIL import Image

    data = illustrated(png(400, 300, (10, 120, 200)))
    with monkeypatch.context() as pictures_and_all:
        pictures_and_all.setattr(structural, "_without_pictures", lambda data: data)
        whole = parser.parse(data)

    decoded: list[tuple[int, int]] = []
    open_image = Image.open

    def seen(*arguments: Any, **options: Any) -> Image.Image:
        image = open_image(*arguments, **options)
        decoded.append(image.size)
        return image

    monkeypatch.setattr(Image, "open", seen)

    assert parser.parse(data) == whole
    assert "Figure 1. A cell." in whole.text
    assert set(decoded) == {(8, 8)}


def test_a_report_is_read_though_a_picture_of_it_is_damaged(parser: DoclingParser) -> None:
    picture = png(40, 30)
    report = zip_container(_members(_illustrated_report(picture)))

    damaged = report.replace(picture, picture[:-1] + b"?")

    assert damaged != report
    assert "Figure 1. A cell." in parser.parse(damaged).text


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
def test_a_report_is_read_in_whatever_encoding_its_text_is(
    parser: DoclingParser, encoding: str
) -> None:
    members = _members(docx(["Chloroplasts capture light energy."]))
    text = members["word/document.xml"].decode("utf-8")
    declared = text.replace("UTF-8", encoding.removesuffix("-sig").upper(), 1)
    members["word/document.xml"] = declared.encode(encoding)

    assert "Chloroplasts" in parser.parse(zip_container(members)).text


def _word_blocks(
    parser: DoclingParser, write: Callable[[Any], object]
) -> list[tuple[BlockKind, str]]:
    """What the parser makes of a Word file whose body `write` fills in."""
    from docx import Document

    document = Document()
    write(document)
    buffer = io.BytesIO()
    document.save(buffer)
    return [(block.kind, block.text) for block in parser.parse(buffer.getvalue()).all_blocks]


def _formatted(paragraph: Any, *runs: str) -> None:
    """`runs` one after another, every second one bold."""
    for index, run in enumerate(runs):
        paragraph.add_run(run).bold = bool(index % 2)


def _write_paragraph(document: Any) -> None:
    _formatted(document.add_paragraph(), "The ", "mitochondrion", " makes ", "ATP", ".")


def _write_list(document: Any) -> None:
    document.add_paragraph("Define osmosis.", style="List Number")
    _formatted(document.add_paragraph(style="List Number"), "State ", "three", " functions.")
    document.add_paragraph("A bare bullet says nothing.", style="List Bullet")


def _write_equation(document: Any) -> None:
    from docx.oxml import parse_xml

    paragraph = document.add_paragraph("Energy is ")
    paragraph._p.append(
        parse_xml(
            '<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">'
            "<m:r><m:t>E=mc</m:t></m:r></m:oMath>"
        )
    )
    paragraph.add_run(", he wrote.")


def _write_code(document: Any) -> None:
    for line in ("def area(r):", "    return 3.14 * r ** 2"):
        document.add_paragraph().add_run(line).font.name = "Courier New"


def _write_header(document: Any) -> None:
    document.sections[0].header.paragraphs[0].text = "Department of Physics"
    document.add_paragraph("The body.")


def _write_table(document: Any) -> None:
    table = document.add_table(rows=2, cols=2)
    _formatted(table.cell(0, 0).paragraphs[0], "", "Organelle")
    _formatted(table.cell(0, 1).paragraphs[0], "", "Found ", "in")
    table.cell(1, 0).text = "Chloroplast"
    table.cell(1, 1).text = "Plants"
    table.cell(1, 1).add_paragraph("and algae")


def _write_nested_table(document: Any) -> None:
    outer = document.add_table(rows=1, cols=2)
    outer.cell(0, 0).text = "Outer"
    inner = outer.cell(0, 1).add_table(rows=1, cols=2)
    inner.cell(0, 0).text = "Kept"
    inner.cell(0, 1).text = "once"


@pytest.mark.parametrize(
    ("write", "blocks"),
    [
        (_write_paragraph, [(BlockKind.TEXT, "The mitochondrion makes ATP.")]),
        (
            _write_list,
            [
                (BlockKind.TEXT, "1. Define osmosis."),
                (BlockKind.TEXT, "2. State three functions."),
                (BlockKind.TEXT, "A bare bullet says nothing."),
            ],
        ),
        (_write_equation, [(BlockKind.TEXT, "Energy is E=mc, he wrote.")]),
        (
            _write_code,
            [(BlockKind.PREFORMATTED, "def area(r):\n    return 3.14 * r ** 2")],
        ),
        (
            _write_header,
            [(BlockKind.TEXT, "The body."), (BlockKind.FURNITURE, "Department of Physics")],
        ),
        (
            _write_table,
            [(BlockKind.TABLE, "Organelle | Found in\nChloroplast | Plants and algae")],
        ),
        (
            _write_nested_table,
            [(BlockKind.TABLE, "Outer | "), (BlockKind.TABLE, "Kept | once")],
        ),
    ],
    ids=["formatted-words", "list", "equation", "code", "running-head", "table", "nested-table"],
)
def test_a_word_file_reads_as_it_was_written(
    parser: DoclingParser, write: Callable[[Any], object], blocks: list[tuple[BlockKind, str]]
) -> None:
    """Docling breaks a paragraph at every change of formatting and lists a formatted table cell
    a second time beside its table. A sentence in pieces can be neither found nor quoted."""
    assert _word_blocks(parser, write) == blocks


def _write_what_docling_cannot_follow(document: Any) -> None:
    """A link typed with a space in it, and two names in formulas that are not functions."""
    from docx.opc.constants import RELATIONSHIP_TYPE
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls

    paragraph = document.add_paragraph()
    target = paragraph.part.relate_to(
        "http://my notes on Sara", RELATIONSHIP_TYPE.HYPERLINK, is_external=True
    )
    math = 'xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"'
    for part in (
        f'<w:hyperlink {nsdecls("w", "r")} r:id="{target}">'
        "<w:r><w:t>here</w:t></w:r></w:hyperlink>",
        f"<m:oMath {math}><m:func><m:fName><m:r><m:t>Sara</m:t></m:r></m:fName>"
        "<m:e><m:r><m:t>x</m:t></m:r></m:e></m:func></m:oMath>",
        f"<m:oMath {math}><m:limLow><m:e><m:r><m:t>Sara</m:t></m:r></m:e>"
        "<m:lim><m:r><m:t>n</m:t></m:r></m:lim></m:limLow></m:oMath>",
    ):
        paragraph._p.append(parse_xml(part))


def test_what_docling_could_not_follow_is_not_quoted_in_the_log(
    parser: DoclingParser, caplog: pytest.LogCaptureFixture
) -> None:
    """Its readers' warnings quote the file: a link's address, a name in a formula (§21.1)."""
    with caplog.at_level(logging.INFO):
        _word_blocks(parser, _write_what_docling_cannot_follow)

    assert "Finished converting document upload" in caplog.text
    assert "Sara" not in caplog.text


def test_an_unreadable_file_raises_rather_than_returning_nothing(
    parser: DoclingParser,
) -> None:
    """A parse that failed and a document with no content are different facts, and the
    pipeline reports them as different `error_reason` codes."""
    from eulen.knowledge.ingestion.parsers import DocumentParseError

    with pytest.raises(DocumentParseError):
        parser.parse(b"%PDF-1.4\nthis is not a pdf body at all")


# ------------------------------------------- what Docling reports, at its edges ---


def _document(pages: dict[int, float]) -> Any:
    """A document with no items yet and pages of the given widths (US Letter tall)."""
    from docling_core.types.doc.base import Size
    from docling_core.types.doc.document import DoclingDocument

    document = DoclingDocument(name="upload")
    for number, width in pages.items():
        document.add_page(page_no=number, size=Size(width=width, height=792.0))
    return document


def _prov(
    page_no: int, *, right: float = 300.0, foot: float = 690.0, start: int = 0, end: int = 0
) -> Any:
    """A place on a page: 72 points in, from 700 points up down to `foot`."""
    from docling_core.types.doc.base import BoundingBox, CoordOrigin
    from docling_core.types.doc.common.reference import ProvenanceItem

    return ProvenanceItem(
        page_no=page_no,
        charspan=(start, end),
        bbox=BoundingBox(l=72, t=700, r=right, b=foot, coord_origin=CoordOrigin.BOTTOMLEFT),
    )


# ---------------------------------------------------- a table is its cells (§32.91) ---


def test_a_table_item_has_no_text_so_its_rows_are_what_reaches_the_block() -> None:
    """A `TableItem` carries `data.grid`, not `text`, and the parser used to take only items with
    text: a paper's captions were indexed and not one cell of its tables (measured: 2 of the first
    30 cell strings of a BERT paper's first table). A merged cell is one object repeated through
    the grid and is written once."""
    from docling_core.types.doc.items.table.table_data import TableCell, TableData

    from eulen.knowledge.ingestion import structural

    def cell(text: str, row: int, column: int, columns: int = 1) -> TableCell:
        return TableCell(
            text=text,
            start_row_offset_idx=row,
            end_row_offset_idx=row + 1,
            start_col_offset_idx=column,
            end_col_offset_idx=column + columns,
            col_span=columns,
        )

    cells = [cell("System", 0, 0), cell("Score", 0, 1, 2)]
    cells += [cell("BERT", 1, 0), cell("84.6", 1, 1), cell("83.4", 1, 2), cell("", 2, 0)]
    document = _document({1: 612.0})
    document.add_table(TableData(table_cells=cells, num_rows=3, num_cols=3), prov=_prov(1))

    ((number, block),) = list(structural._blocks(document))

    assert number == 1
    assert block.kind is BlockKind.TABLE
    assert block.text == "System | Score | \nBERT | 84.6 | 83.4"
    assert block.bbox is not None


def test_a_docx_table_reaches_the_document_as_its_cells(parser: DoclingParser) -> None:
    """Through the real Office backend: the cells of a table in a Word file are in the parse."""
    import docx as word

    document = word.Document()
    document.add_paragraph("Results are in the table below.")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Organelle"
    table.cell(0, 1).text = "Function"
    table.cell(1, 0).text = "Mitochondrion"
    table.cell(1, 1).text = "Respiration"
    buffer = io.BytesIO()
    document.save(buffer)

    parsed = parser.parse(buffer.getvalue())

    assert any(block.kind is BlockKind.TABLE for block in parsed.all_blocks)
    assert "Mitochondrion | Respiration" in parsed.text


# ------------------------------------- the text layer is the guarantee (§32.91) ---


def test_a_line_is_looked_for_by_what_it_is_made_of_not_by_how_it_was_broken() -> None:
    """Docling rejoins hyphenated words and re-flows lines, so a layer line that was wrapped,
    hyphenated or re-spaced is still in the parse."""
    from eulen.knowledge.ingestion.structural import _comparable, _Line, _missing

    parsed = _comparable("The mitochondrion is the site of oxidative phosphorylation in cells.")
    lines = [
        _Line("The mitochon-", None),
        _Line("drion is the site of oxidative", None),
        _Line("phosphorylation  in cells.", None),
    ]

    assert _missing(lines, parsed) == []


def test_consecutive_absent_lines_are_one_run_and_a_present_line_ends_it() -> None:
    from eulen.knowledge.ingestion.structural import _comparable, _Line, _missing

    parsed = _comparable("This middle line is present in the parse.")
    lines = [
        _Line("The first line is missing from the parse entirely", None),
        _Line("and so is the second line of the same paragraph", None),
        _Line("This middle line is present in the parse.", None),
        _Line("A last line that the parse does not hold either", None),
    ]

    runs = _missing(lines, parsed)

    assert [[line.text[:10] for line in run] for run in runs] == [
        ["The first ", "and so is "],
        ["A last lin"],
    ]


def test_a_fragment_is_neither_judged_nor_carried_out_of_a_run() -> None:
    """Under twelve letters or digits a line is a tick label or a superscript: its absence says
    nothing, and it does not start a run. Inside one it is kept, so the text reads as the layer
    does."""
    from eulen.knowledge.ingestion.structural import _comparable, _Line, _missing

    parsed = _comparable("nothing relevant")
    lines = [
        _Line("x2", None),
        _Line("The only substantial line that is missing here", None),
        _Line("tion", None),
        _Line("", None),
    ]

    (run,) = _missing(lines, parsed)

    assert [line.text for line in run] == ["The only substantial line that is missing here", "tion"]


def _lost_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    """A layout stage that kept nothing: what a picture-classified page looks like downstream."""
    from eulen.knowledge.ingestion import structural

    monkeypatch.setattr(structural, "_blocks", lambda _document: iter(()))
    monkeypatch.setattr(structural, "_parsed_text", lambda _document: {})


@pytest.mark.parametrize("rotate", [0, 90, 180, 270])
def test_text_the_layout_stage_dropped_is_put_back_where_it_was_drawn(
    parser: DoclingParser, monkeypatch: pytest.MonkeyPatch, rotate: int
) -> None:
    """The recovery, made deterministic: the parse keeps nothing, so every line must come from
    the text layer - addressed by a rectangle that lands on the drawn text, at every rotation,
    because the layer is read separately from the parse and must agree with it about the page."""
    from tests.eulen.knowledge.ingestion.conftest import PARAGRAPH_LINES, boxed_paragraph_pdf

    _lost_everything(monkeypatch)
    data = boxed_paragraph_pdf()
    if rotate:
        import re

        data = re.sub(rb"/MediaBox", b"/Rotate %d /MediaBox" % rotate, data, count=1)

    parsed = parser.parse(data)

    assert parsed.text.split() == " ".join(PARAGRAPH_LINES).split()
    (page,) = parsed.pages
    assert page.recovered_characters == len(parsed.text)
    rects = [block.bbox for block in parsed.all_blocks if block.bbox is not None]
    assert rects
    reported = (
        min(rect.left for rect in rects),
        min(rect.top for rect in rects),
        max(rect.left + rect.width for rect in rects),
        max(rect.top + rect.height for rect in rects),
    )
    assert reported == pytest.approx(_drawn_text(data), abs=0.02)


def test_a_page_docling_failed_on_is_left_to_ocr_not_recovered() -> None:
    """§32.86 sends an unread page to OCR; recovering its layer here would index the very text
    that policy asked a second engine to read."""
    from eulen.knowledge.ingestion import structural
    from tests.eulen.knowledge.ingestion.conftest import boxed_paragraph_pdf

    recovered, notes = structural._recover(
        boxed_paragraph_pdf(), _document({1: 612.0}), skip=frozenset({1})
    )

    assert recovered == {}
    assert notes == []


@pytest.mark.parametrize(
    ("box", "behind"),
    [
        ("q 0.9 g 66 618 470 76 re f Q", True),
        ("q 0.5 g 66 618 470 76 re f Q", False),
        ("q 0 g 66 600 470 108 re f Q", False),
        ("q 0 g 66 666 470 14 re f Q", False),
    ],
)
def test_a_filled_box_never_costs_a_page_its_text(
    parser: DoclingParser, box: str, behind: bool
) -> None:
    """With the real layout model. Whether it calls the box a picture is its decision and
    differs between machines; that the page's six lines are in the parse is Eulen's, and does
    not."""
    from tests.eulen.knowledge.ingestion.conftest import PARAGRAPH_LINES, boxed_paragraph_pdf

    parsed = parser.parse(boxed_paragraph_pdf(box, behind=behind))

    from eulen.knowledge.ingestion.structural import _comparable

    kept = _comparable(parsed.text)
    assert [line for line in PARAGRAPH_LINES if _comparable(line) not in kept] == []


def test_a_layer_that_cannot_be_read_is_named_not_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from eulen.knowledge.ingestion import structural

    def unreadable(_data: bytes, _numbers: object) -> object:
        raise RuntimeError("the backend gave up")

    monkeypatch.setattr(structural, "_layer_lines", unreadable)

    recovered, notes = structural._recover(b"%PDF-1.4", _document({1: 612.0}), skip=frozenset())

    assert recovered == {}
    assert notes == ["text layer not reconciled: RuntimeError"]


def test_every_item_keeps_its_text_and_loses_only_what_cannot_be_addressed() -> None:
    """The parser output a highlight cannot resolve — no provenance, no page, a page with no
    size, a box with no area — keeps its text and travels unpaginated, never dropped and
    never carrying a page number nothing can highlight (§10.4)."""
    from docling_core.types.doc.labels import DocItemLabel

    from eulen.knowledge.ingestion import structural

    document = _document({1: 612.0, 3: 0.0})
    document.add_text(DocItemLabel.TEXT, "   ")
    document.add_title("Chapter One")
    document.add_text(DocItemLabel.CAPTION, "Figure 1: a cell", prov=_prov(2))
    document.add_text(DocItemLabel.TEXT, "Zero-width page", prov=_prov(3))
    document.add_text(DocItemLabel.TEXT, "A flat box", prov=_prov(1, right=72.0))
    document.add_text(DocItemLabel.TEXT, "Addressed text", prov=_prov(1))

    blocks = [(number, block.kind, block.text) for number, block in structural._blocks(document)]

    assert blocks == [
        (None, BlockKind.HEADING, "Chapter One"),
        (None, BlockKind.CAPTION, "Figure 1: a cell"),
        (None, BlockKind.TEXT, "Zero-width page"),
        (None, BlockKind.TEXT, "A flat box"),
        (1, BlockKind.TEXT, "Addressed text"),
    ]
    # And every one of them is known to be in the parse, so the text layer does not add it again.
    assert structural._parsed_text(document)[1] == "aflatboxaddressedtext"


def test_a_list_keeps_its_numbers_and_a_formula_its_words() -> None:
    """What Docling holds outside an item's `text`: the number of a question or a reference, a
    tick in a checklist, and the whole of a PDF's formula."""
    from docling_core.types.doc.labels import DocItemLabel

    from eulen.knowledge.ingestion import structural

    document = _document({1: 612.0})
    questions = document.add_list_group()
    for marker, text in (("[12]", "Devlin et al."), ("✓", "Has DNA"), ("•", "A point")):
        document.add_list_item(text, marker=marker, parent=questions, prov=_prov(1))
    document.add_text(DocItemLabel.FORMULA, "", orig="F = ma", prov=_prov(1))

    assert [block.text for _, block in structural._blocks(document)] == [
        "[12] Devlin et al.",
        "✓ Has DNA",
        "A point",
        "F = ma",
    ]


def test_a_paragraph_that_continues_overleaf_is_cited_to_the_page_it_is_on() -> None:
    """The sentence that crosses stays whole, on the page it begins on, so that a quotation of it
    matches one chunk; "et al. (2003)" does not end one."""
    from docling_core.types.doc.labels import DocItemLabel

    from eulen.knowledge.ingestion import structural

    first = "A stone falls. Its motion, as shown by"
    second = "Okafor et al. (2003), becomes heat. The next section uses this."
    document = _document({1: 612.0, 2: 612.0})
    paragraph = document.add_text(
        DocItemLabel.TEXT, f"{first} {second}", prov=_prov(1, end=len(first))
    )
    paragraph.prov.append(_prov(2, foot=600.0, start=len(first) + 1, end=len(first) + 64))

    one, two = structural._blocks(document)

    assert (one[0], one[1].text) == (1, f"{first} Okafor et al. (2003), becomes heat.")
    assert (two[0], two[1].text) == (2, "The next section uses this.")
    assert one[1].bbox != two[1].bbox


def test_a_page_of_numbered_questions_is_read_once(parser: DoclingParser) -> None:
    """With the real layout model: whatever it calls these lines, each is in the parse with its
    number, and the text layer finds nothing missing to add."""
    questions = [
        "1. Define osmosis and give one example from a plant cell.",
        "2. Name two organelles that contain their own DNA.",
        "3. Explain why the inner membrane of a mitochondrion is folded.",
    ]
    spaced = [line for question in questions for line in (question, "")]

    document = parser.parse(born_digital_pdf(["Midterm Examination: Cell Biology", "", *spaced]))

    assert [document.text.count(question) for question in questions] == [1, 1, 1]
    assert [page.recovered_characters for page in document.pages] == [0]


def test_the_text_layer_gives_arabic_as_it_is_written() -> None:
    """A number runs left to right inside a line that runs right to left, and a font may hold
    letters as joined shapes. Read otherwise, 1948 is indexed as 8491, and every line twice."""
    from eulen.knowledge.ingestion import structural

    dated = "عام ١٩٤٨ وعام 1665، ثم"

    ((_, lines),) = structural._layer_lines(arabic_pdf([dated, "ﻋﺎﻡ ﺍﻟﻤﺪﻳﻨﺔ"]), [1])

    assert [line.text for line in lines] == [dated, "عام المدينة"]


def test_pages_docling_fails_on_are_reported_not_dropped(
    parser: DoclingParser, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real pipeline with one stage made to raise, rather than a hand-built document.

    A stage that raises fails the pages it was given, Docling answers `PARTIAL_SUCCESS` and
    drops them — re-adding each to `document.pages` as an empty, zero-sized entry, so a page
    that failed and a page that was blank look alike there. They used to leave no `ParsedPage`,
    no chunk and no flag; they are named in `unread_pages` now, and what the engine said about
    them is a category and a page, never the text of the exception it raised.
    """
    from docling.datamodel.base_models import InputFormat

    pipeline: Any = parser._converter_for_process()._get_pipeline(InputFormat.PDF)
    layout = pipeline.layout_model
    original = type(layout).__call__

    def fails_on_the_second_page(self: Any, conv_res: Any, pages: Any) -> Any:
        batch = list(pages)
        if any(page.page_no == 2 for page in batch):
            raise RuntimeError("secret text of the exception")
        return original(self, conv_res, batch)

    monkeypatch.setattr(type(layout), "__call__", fails_on_the_second_page)

    document = parser.parse(born_digital_pdf(LINES, pages=3))

    # A stage fails the pages it was handed together, so pages batched with page 2 are lost
    # with it; which ones depends on scheduling. What must hold is that no page of the file is
    # neither read nor named.
    read = {page.number for page in document.pages}
    assert 2 in document.unread_pages
    assert list(document.unread_pages) == sorted(document.unread_pages)
    assert read.isdisjoint(document.unread_pages)
    assert read | set(document.unread_pages) == {1, 2, 3}
    assert document.page_count == 3
    assert document.warnings
    assert all("secret" not in warning for warning in document.warnings)
    assert any("page 2" in warning for warning in document.warnings)


def test_a_timeout_names_no_page_so_the_pages_that_never_completed_are_the_unread_ones() -> None:
    from types import SimpleNamespace

    from docling.datamodel.base_models import (
        ConversionStatus,
        DoclingComponentType,
        ErrorItem,
        FailureCategory,
        InputFormat,
    )

    from eulen.knowledge.ingestion.structural import _unread_pages

    timeout = ErrorItem(
        component_type=DoclingComponentType.PIPELINE,
        module_name="StandardPdfPipeline",
        error_message="Pipeline stage timeout: processed 1/4 pages successfully",
        category=FailureCategory.TIMEOUT,
    )
    result = SimpleNamespace(
        status=ConversionStatus.PARTIAL_SUCCESS,
        errors=[timeout],
        pages=[SimpleNamespace(page_no=1)],
        input=SimpleNamespace(format=InputFormat.PDF, page_count=4),
    )

    assert _unread_pages(result) == (2, 3, 4)


def test_only_a_partial_success_has_unread_pages() -> None:
    """A clean run, and a run that recorded an error no page owns (an enrichment step, say),
    lost nothing: reading either as a failed page would send a good page to a billed engine."""
    from types import SimpleNamespace

    from docling.datamodel.base_models import (
        ConversionStatus,
        DoclingComponentType,
        ErrorItem,
        InputFormat,
    )

    from eulen.knowledge.ingestion.structural import _unread_pages

    pages = [SimpleNamespace(page_no=number) for number in (1, 2, 3)]
    pdf = SimpleNamespace(format=InputFormat.PDF, page_count=3)
    stray = ErrorItem(
        component_type=DoclingComponentType.MODEL,
        module_name="picture_classifier",
        error_message="x",
    )

    clean = SimpleNamespace(status=ConversionStatus.SUCCESS, errors=[], pages=pages, input=pdf)
    stray_error = SimpleNamespace(
        status=ConversionStatus.PARTIAL_SUCCESS, errors=[stray], pages=pages, input=pdf
    )
    office = SimpleNamespace(
        status=ConversionStatus.PARTIAL_SUCCESS,
        errors=[stray],
        pages=[],
        input=SimpleNamespace(format=InputFormat.DOCX, page_count=0),
    )

    assert _unread_pages(clean) == ()
    assert _unread_pages(stray_error) == ()
    assert _unread_pages(office) == ()


def test_a_head_that_runs_through_the_pages_is_furniture_and_any_other_line_is_content() -> None:
    """§32.87. A running head or foot is what §10.3.1's cleaning stage discards, whatever its page
    number. A footnote carries what a student asks about (a derivation, a figure's hardware, a
    source), and so does a line the layout model puts in the margin of one page alone: an exam's
    date, a chart's source."""
    from docling_core.types.doc.common.content_layer import ContentLayer
    from docling_core.types.doc.labels import DocItemLabel

    from eulen.knowledge.ingestion import structural

    document = _document({1: 612.0, 2: 612.0})
    for page, label, text in (
        (1, DocItemLabel.PAGE_HEADER, "Final exam, 12 June 2026"),
        (1, DocItemLabel.PAGE_FOOTER, "University Physics 214"),
        (1, DocItemLabel.PAGE_FOOTER, "7"),
        (2, DocItemLabel.FOOTNOTE, "Measured on eight graphics cards"),
        (2, DocItemLabel.PAGE_FOOTER, "University Physics 215"),
    ):
        layer = ContentLayer.BODY if label is DocItemLabel.FOOTNOTE else ContentLayer.FURNITURE
        document.add_text(label, text, prov=_prov(page), content_layer=layer)

    assert [(block.text, block.kind) for _, block in structural._blocks(document)] == [
        ("Final exam, 12 June 2026", BlockKind.TEXT),
        ("University Physics 214", BlockKind.FURNITURE),
        ("7", BlockKind.FURNITURE),
        ("Measured on eight graphics cards", BlockKind.TEXT),
        ("University Physics 215", BlockKind.FURNITURE),
    ]


def _converter_held(parser: DoclingParser) -> Any:
    """What the parser has built so far, read without letting a type checker narrow it."""
    return parser._converter


def test_warming_up_builds_the_pdf_pipeline_before_any_document(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """§32.89. Docling builds the pipeline, and with it the layout and table models, on first
    use; measured, that is 4.5 s of the first parse's 5.8 s with the models on disk. The log
    says where the models came from, which is what an operator reads to learn whether the
    build-time prefetch took."""
    fresh = DoclingParser()
    assert _converter_held(fresh) is None

    with caplog.at_level("INFO", logger="eulen.knowledge.ingestion.structural"):
        fresh.warm_up()

    assert _converter_held(fresh).initialized_pipelines
    (loaded,) = [r for r in caplog.records if "models are loaded" in r.getMessage()]
    assert isinstance(loaded.models_prefetched, bool)  # type: ignore[attr-defined]
    assert loaded.models_from  # type: ignore[attr-defined]


def test_prefetch_downloads_the_two_models_the_pipeline_loads_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    """§32.89. `_build` turns OCR off and Docling's enrichments are off by default, so the
    picture classifier, the code and formula model and the OCR models the downloader fetches
    unless told otherwise are weight in an image that never loads them."""
    from pathlib import Path

    from docling.utils import model_downloader

    from eulen.knowledge.ingestion.structural import prefetch_models

    seen: dict[str, object] = {}
    monkeypatch.setattr(model_downloader, "download_models", lambda **kwargs: seen.update(kwargs))

    prefetch_models(Path(str(tmp_path)))

    assert seen == {
        "output_dir": Path(str(tmp_path)),
        "with_layout": True,
        "with_tableformer": True,
        "with_code_formula": False,
        "with_picture_classifier": False,
        "with_rapidocr": False,
    }


def test_the_build_step_downloads_into_the_directory_docling_reads_from(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    from pathlib import Path

    from docling.datamodel.settings import settings

    from eulen.knowledge.ingestion import structural

    fetched: list[Path] = []
    monkeypatch.setattr(structural, "prefetch_models", fetched.append)
    monkeypatch.setattr(settings, "artifacts_path", Path(str(tmp_path)))

    assert structural.main() == 0
    assert fetched == [Path(str(tmp_path))]


def test_the_build_step_refuses_where_it_would_fill_the_wrong_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unset, the models would land in the Hugging Face cache, which the running process is
    not told to read from: an image that holds them and cannot find them."""
    from docling.datamodel.settings import settings

    from eulen.knowledge.ingestion import structural

    monkeypatch.setattr(settings, "artifacts_path", None)
    monkeypatch.setattr(
        structural, "prefetch_models", lambda _directory: pytest.fail("downloaded anyway")
    )

    assert structural.main() == 2


def test_a_converter_that_raises_is_a_parse_error_naming_the_engine(
    parser: DoclingParser, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Docling raises a wide family from its backends; each is one typed refusal here."""
    from types import SimpleNamespace

    from eulen.knowledge.ingestion.parsers import DocumentParseError

    def explode(*_args: object, **_kwargs: object) -> object:
        raise MemoryError("the backend gave up")

    monkeypatch.setattr(parser, "_converter", SimpleNamespace(convert=explode))

    assert parser.name == ENGINE_NAME
    with pytest.raises(DocumentParseError, match="MemoryError"):
        parser.parse(b"%PDF-1.4")
