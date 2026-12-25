"""The structural parser: Docling behind `DocumentParser`, and the coordinate translation
that makes its output citable (§7.7, §10.3.4, §10.4, §32.12, §32.38).

## Model Experience

**Model-visible text:** two labels of its own, each in the language of the words beside it:
`SPEAKER_NOTES` before the notes of a slide, and `COMMENTS_LEFT_OUT` as the last line of a Word
file or a deck that has comments. Everything else is the file's.

**Token effect:** 4 tokens (7 in Arabic) for each slide that has notes, beside the notes
themselves, and 13 (17) once for the comments. Both are packed by `ingestion/chunking.py` within
its own bounds.

**KV cache effect:** none directly. A passage enters region B after the stable prefix (§32.29),
and an inlined attachment is rendered identically on every turn of its thread.

---

**Docling is the presumptive primary and it is not the only one that can be here.** §32.12
chose it on evidence — `opendataloader-pdf`'s own published benchmark rates it higher
overall (0.882 vs 0.831) and dramatically on tables (0.887 vs 0.489), and that challenger's
best score is achieved *by calling Docling* — and §10.3.4 gates the final choice on the
Arabic acceptance bake-off. Everything specific to Docling lives in this module and nothing
outside it names the library, so a different winner is a second module and a settings value.

**`do_ocr=False`, and it is the single most consequential line in this file** (§10.3.2).
Docling's PDF pipeline enables OCR by default and would happily run a recognition model over
a page that already carries its text — which is the exact waste §32.37 exists to prevent,
and the largest item on §18.9's platform-cost register. The born-digital branch is decided
in `branch.py` before this runs; this parser is what the branch means by "extracted directly
and exactly", so it must not quietly re-add the spend the branch just saved.
`tests/eulen/knowledge/ingestion/test_structural.py` asserts it by instrumentation rather
than by inspection, because §10.3.4's verification asks for exactly that.

**Coordinates are translated once, here, into the one space everything downstream reads.**
Docling reports provenance in PDF points with a bottom-left origin, on the page already turned
and trimmed (`_page_geometry`); `corpus_chunks.bbox` stores fractions of that page with a
top-left origin. `geometry.normalise` makes one from the other, and it is called from here so
that no consumer of a chunk has to know which parser produced it.

**A converter is built once and reused.** Docling loads a layout model and a table model on
first construction; building one per document would reload them per document, and the batch
pipeline runs this across a whole corpus.
"""

from __future__ import annotations

import io
import logging
import re
import sys
import zipfile
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from eulen.knowledge.geometry import Box, DegenerateBoxError, Page, Rect, normalise
from eulen.knowledge.ingestion.parsers import (
    BlockKind,
    DocumentParseError,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
)
from eulen.knowledge.text import query_language

if TYPE_CHECKING:  # pragma: no cover - import-time typing only
    from docling.document_converter import DocumentConverter

logger = logging.getLogger(__name__)

PIPELINE_QUEUE_MAX_SIZE: Final = 2
"""How many pages each stage of Docling's threaded PDF pipeline may hold waiting for the next.

**Docling's default of 100 runs a worker out of memory on a scanned book.** The pipeline is six
threaded stages joined by bounded queues, fed by a decoder far faster than the CPU layout model
it feeds — so upstream stages race ahead and park decoded pages in every queue, and a page is
released only once it has been assembled. With 100 slots per queue that is effectively the
whole document held at once. Measured on `TO_36-1-191` (383 pages of 600-dpi scans, 1,769 MP of
embedded image): the default exceeded 9.5 GB committed **18 seconds** into the parse, a queue of
8 and a queue of 4 exceeded it too, and a queue of **2** completes the document on a plateau of
about 4 GB. Born-digital books never came near the limit, which is why this only surfaced on a
scanned manual.

What it is not, each measured on the same document: the table model (parsing with it off still
exceeded the limit), the table batch size, and how often docling-parse releases native memory
(every 128, 8 and 1 pages gave the same peak). The bound is a scheduling limit only — every page
still passes through every stage — so it changes when work happens, not what is produced.

**Both of those were measured rather than assumed.** Re-extracted through the full pipeline,
`TO_1-1-700` (284 pages, 2,034 images) is byte-identical to its extraction under the default —
638 of 638 chunks — and a 373-page born-digital book parses in 381 seconds either way, so the
bound costs nothing on the documents that never needed it.
"""

ENGINE_NAME: Final = "docling"
"""What `corpus_documents.parse_engine` records for a document this parser read.

The bare engine name rather than a version string: the column answers "which engine", and a
version belongs in the deployment's own record. A re-parse under a new version writes the
same value, which is correct — it is still Docling that read it.
"""

SPEAKER_NOTES: Final = {"en": "Speaker notes: ", "ar": "ملاحظات المتحدث: "}
"""What a slide's notes begin with. They are not on the slide, so whoever looks a quotation of them
up there is told where it is."""

COMMENTS_LEFT_OUT: Final = {
    "en": "This file also has comments. Eulen does not read them.",
    "ar": "في هذا الملف تعليقات أيضًا، ولا يقرؤها Eulen.",
}
"""The last line of a file with comments, so that a question about them is not answered as if there
were none (§32.148)."""

_WHOLE_SLIDE: Final = Rect(top=0.0, left=0.0, width=1.0, height=1.0)
"""Where a slide's notes are: they are about all of it."""

_HEADING_LABELS: Final = frozenset({"section_header", "title"})
_TABLE_LABELS: Final = frozenset({"table", "document_index"})


def _kind(label: str) -> BlockKind:
    """What a Docling label is here, for a line that is not a running head (`_items`).

    **A footnote is text** (§32.87). §10.3.1 names "page furniture" and says to retain "core
    academic content", and a footnote is the second: a derivation, the hardware a figure was
    measured on, a hyperparameter, a source. Four arXiv papers read through Docling labelled 24
    footnotes, most of them quotable facts, and a discarded one can be neither retrieved nor
    cited (§10.12).
    """
    if label in _HEADING_LABELS:
        return BlockKind.HEADING
    if label in _TABLE_LABELS:
        return BlockKind.TABLE
    if label == "caption":
        return BlockKind.CAPTION
    if label == "code":
        return BlockKind.PREFORMATTED
    return BlockKind.TEXT


class DoclingParser:
    """§32.12's structural parser, behind §10.3.4's protocol.

    Serves two of §7.7's routes — `PAGED` for a born-digital PDF and `STRUCTURAL` for DOCX
    and PPTX — because they are one capability in one library and splitting them would be two
    adapters over one converter. Spreadsheets are `openpyxl`'s (`plain.SpreadsheetParser`), and
    the converter is built to refuse every other format (`_build`).

    For one thread at a time: Docling's converter holds model state and is not documented as
    thread-safe. Jobs reach it through `apart.Apart`, which gives it one file at a time.
    """

    def __init__(self, *, ocr: bool = False, table_structure: bool = True) -> None:
        self._ocr = ocr
        self._table_structure = table_structure
        self._converter: DocumentConverter | None = None

    @property
    def name(self) -> str:
        return ENGINE_NAME

    def available(self) -> bool:
        """Whether the ingestion dependency group is installed (§32.44).

        Asked of the image rather than of a setting, because an image without the group cannot
        process a type whatever a setting claims. Asked without importing it, which takes 300 MB
        and several seconds that a process publishing the accepted types has no use for.
        """
        return find_spec("docling") is not None

    def _build(self) -> DocumentConverter:
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions
        from docling.document_converter import DocumentConverter, PdfFormatOption

        # What its readers could not follow they quote in a warning: a link's address, a name in a
        # formula. That is the document, in a log (§21.1; see `_warning`).
        logging.getLogger("docling.backend").setLevel(logging.ERROR)
        options = PdfPipelineOptions()
        # See this module's docstring. The branch already decided this document carries its
        # text; re-enabling OCR here would spend the budget the branch exists to save.
        options.do_ocr = self._ocr
        options.do_table_structure = self._table_structure
        # Page images are rendered by `render.render_pages` where they are needed, once, and
        # reused for the `page/` objects §4.3 retains. Having Docling render its own as well
        # would double the most expensive non-model step in the pipeline.
        options.generate_page_images = False
        options.generate_picture_images = False
        # See `PIPELINE_QUEUE_MAX_SIZE`: the default holds a scanned book in memory whole.
        options.queue_max_size = PIPELINE_QUEUE_MAX_SIZE

        return DocumentConverter(
            # `format_options` configures a format and restricts none: left alone, the converter
            # enables every one of Docling's 31 input formats and picks a backend from the
            # bytes' own content, whatever the registry said they were. §7.6 refuses a parser
            # touching bytes that failed registry validation, and a workbook that also carries
            # `word/document.xml` passes the DOCX row's member-name check while Docling reads it
            # as the workbook it is.
            allowed_formats=[InputFormat.PDF, InputFormat.DOCX, InputFormat.PPTX],
            format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)},
        )

    def _converter_for_process(self) -> DocumentConverter:
        if self._converter is None:
            self._converter = self._build()
        return self._converter

    def warm_up(self) -> None:
        """Load the PDF pipeline's models now, so the first document does not wait for them
        (§32.89).

        Docling builds the pipeline, and with it the layout and table models, on first use.
        Measured with the models already on disk: the first parse in a process takes 5.8 s and
        every later one 1.4 s; with an empty cache the first takes 59.9 s and downloads 506 MB
        from huggingface.co — on a fresh container, at the moment a student's upload arrives.
        """
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.settings import settings

        self._converter_for_process().initialize_pipeline(InputFormat.PDF)
        logger.info(
            "The structural parser's models are loaded",
            extra={
                "models_from": str(settings.artifacts_path or "the Hugging Face cache"),
                "models_prefetched": settings.artifacts_path is not None,
            },
        )

    def parse(self, data: bytes, *, language: str | None = None) -> ParsedDocument:
        """Read `data` through Docling into §10.4's schema.

        `language` is accepted and unused: a structural parser reads what the file encodes
        and has no recognition model to select. It is on the protocol because an OCR engine
        needs it, and a parameter present on one implementation and absent on another is a
        protocol that cannot be substituted — which is the whole point of §10.3.4's
        engine-agnostic pipeline.
        """
        from docling.datamodel.base_models import ConversionStatus, InputFormat
        from docling_core.types.io import DocumentStream

        readable = _without_pictures(data)
        try:
            result = self._converter_for_process().convert(
                DocumentStream(name="upload", stream=io.BytesIO(readable)), raises_on_error=False
            )
        except Exception as error:  # Docling raises a wide family from its backends.
            raise DocumentParseError(ENGINE_NAME, type(error).__name__) from error

        if result.status not in (ConversionStatus.SUCCESS, ConversionStatus.PARTIAL_SUCCESS):
            raise DocumentParseError(ENGINE_NAME, f"conversion status {result.status.value}")

        unread = _unread_pages(result)
        recovered: dict[int, list[ParsedBlock]] = {}
        notes: list[str] = []
        if result.input.format is InputFormat.PDF:
            recovered, notes = _recover(data, result.document, skip=frozenset(unread))
        document = _translate(
            result.document,
            engine=ENGINE_NAME,
            warnings=tuple(dict.fromkeys([*(_warning(e) for e in result.errors), *notes])),
            unread_pages=unread,
            recovered=recovered,
        )
        if document.text and _has_comments(readable):
            line = ParsedBlock(text=_worded(COMMENTS_LEFT_OUT, document.text))
            document = replace(document, blocks=(*document.blocks, line))
        return document


_BEFORE_XML: Final = b"\xef\xbb\xbf\xff\xfe\0 \t\r\n"
"""What a part that is XML may begin with before its first `<`: the marks and the zeros of an
encoding, and blanks."""


def _without_pictures(data: bytes) -> bytes:
    """A Word file or a deck with a dot in place of every part that is not XML, and a PDF as it is.

    Docling reads two kinds of part, XML and pictures. Nothing is read off a picture here, and it
    decodes each one and encodes it again to keep: two seconds a photo, where the words of the whole
    file take a tenth of one (measured 2026-12-24). It reads the same text either way. Which part is
    a picture is asked of the part, never of its name, which is the file's to choose.
    """
    if not data.startswith(b"PK"):
        return data
    from PIL import Image

    dot, lighter = io.BytesIO(), io.BytesIO()
    Image.new("L", (8, 8)).save(dot, "PNG")
    with zipfile.ZipFile(io.BytesIO(data)) as parts, zipfile.ZipFile(lighter, "w") as kept:
        for part in parts.infolist():
            try:
                body = parts.read(part)
            except Exception:  # As many kinds as there are ways to pack a part.
                body = b""
            is_xml = body.lstrip(_BEFORE_XML).startswith(b"<")
            kept.writestr(part.filename, body if is_xml else dot.getvalue())
    return lighter.getvalue()


_COMMENT: Final = re.compile(rb"<(?:\w+:)?(?:comment|cm)[\s>]")
"""One comment, as Word and both of PowerPoint's forms write it."""


def _has_comments(data: bytes) -> bool:
    """Whether anyone commented on a Word file or a deck.

    Asked of the file: Docling does not read the comments PowerPoint writes today.
    """
    if not data.startswith(b"PK"):
        return False
    with zipfile.ZipFile(io.BytesIO(data)) as parts:
        return any(
            "comments" in name and _COMMENT.search(parts.read(name)) for name in parts.namelist()
        )


def _worded(words: Mapping[str, str], beside: str) -> str:
    """`words` in the language of the text they stand beside."""
    return words[query_language(beside, fallback="en")]


def _warning(error: Any) -> str:
    """One Docling `ErrorItem` as a line for the ingestion log.

    The failure's category and page, never its message: the message is the text of whatever
    exception a stage raised, and a library's exception text is where a path or a fragment of
    the document ends up in a log (§21.1).
    """
    where = f" on page {error.page_no}" if error.page_no is not None else ""
    return f"{error.category.value}{where}"


def _unread_pages(result: Any) -> tuple[int, ...]:
    """The pages of a PDF that Docling did not finish, from its own account of the run.

    **`PARTIAL_SUCCESS` drops the failed pages from the document and keeps going** — a stage
    that raised, a page the backend could not parse, a document timeout — and re-adds each to
    `document.pages` as an empty entry, so a page that failed and a page that was blank look
    the same there. Two records say which it was: an `ErrorItem` that carries the page, and
    `result.pages`, which holds only the pages that completed every stage. A timeout names no
    page at all, which is why the second is read: whatever was expected and did not complete
    is unread, however the failure was reported.
    """
    from docling.datamodel.base_models import ConversionStatus, InputFormat

    if result.status is not ConversionStatus.PARTIAL_SUCCESS:
        return ()
    unread = {error.page_no for error in result.errors if error.page_no is not None}
    if result.input.format is InputFormat.PDF:
        completed = {page.page_no for page in result.pages}
        unread |= set(range(1, result.input.page_count + 1)) - completed
    return tuple(sorted(number for number in unread if number > 0))


def _page_geometry(page: Any) -> Page | None:
    """The `Page` a rectangle on this Docling page must be normalised against.

    Docling reports provenance on the page as it renders it, already turned and trimmed, and
    gives that page's size in the same units, so nothing is left to undo.

    Measured rather than assumed: at all four rotations, and with an inset `CropBox` whose
    origin is not the `MediaBox`'s, the rectangles land on PDFium's own rendering of the text
    within 0.002 of the page, and applying the rotation again moves them by tens of times that
    (`test_docling_reports_provenance_in_the_rotated_cropped_page_it_sizes`).
    """
    size = getattr(page, "size", None)
    if size is None:
        return None
    width = float(getattr(size, "width", 0.0))
    height = float(getattr(size, "height", 0.0))
    if width <= 0 or height <= 0:
        return None
    return Page(width=width, height=height)


def _rect(provenance: Any, page: Page) -> Rect | None:
    """One Docling `BoundingBox` as `corpus_chunks.bbox` stores it.

    `None` where the box has no area or falls outside the page. Both are parser output that
    cannot address a passage, and returning `None` drops the *rectangle* while keeping the
    text — which then becomes an unpaginated block rather than a lost one.
    """
    box = getattr(provenance, "bbox", None)
    if box is None:
        return None
    try:
        # A slide's shapes are measured from its top, a PDF's text from the foot of the page.
        box = box.to_bottom_left_origin(page_height=page.height)
        return normalise(
            Box(x0=float(box.l), y0=float(box.b), x1=float(box.r), y1=float(box.t)), page
        )
    except (DegenerateBoxError, TypeError, ValueError):
        return None


def _label(item: Any) -> str:
    return str(getattr(getattr(item, "label", ""), "value", getattr(item, "label", "")))


def _table_text(item: Any) -> str:
    """A Docling table as the rows it is: cells joined by ` | `, one row to a line.

    **A `TableItem` has no `.text`**, so a parser that took only items with text - which this
    one did - indexed a paper's captions and not one cell of its tables. Measured on a BERT
    paper with eight tables: 2 of the first 30 cell strings of its first table reached the
    blocks. A cell that spans rows or columns is one object repeated through the grid; it is
    written where it first appears and left empty after, so a merged header is not read as
    five copies of itself.
    """
    grid = getattr(getattr(item, "data", None), "grid", None) or ()
    seen: set[int] = set()
    rows: list[str] = []
    for row in grid:
        cells: list[str] = []
        for cell in row:
            text = " ".join(str(getattr(cell, "text", "") or "").split())
            cells.append(text if id(cell) not in seen else "")
            seen.add(id(cell))
        if any(cells):
            rows.append(" | ".join(cells))
    return "\n".join(rows)


def _raw(item: Any) -> str:
    """An item's own words, spaces included. A PDF formula has them in `orig` alone."""
    text = str(getattr(item, "text", "") or "")
    if not text and _label(item) == "formula":
        return str(getattr(item, "orig", "") or "")
    return text


def _numbered(item: Any, text: str) -> str:
    """`text` behind the mark its list item was printed with. A bare bullet says nothing; a
    number, or a tick against a cross, does."""
    marker = str(getattr(item, "marker", "") or "").strip()
    said = any(mark.isalnum() or mark in "+✓✔✗✘" for mark in marker)
    return f"{marker} {text}" if text and said else text


def _items(document: Any) -> Iterator[tuple[Any, str, BlockKind]]:
    """Every item that is one block: the item that places it, its text and its kind.

    Docling keeps a paragraph with a bold word in it as a group of runs, and a table cell with
    formatting as items of their own beside the cell's text. Both are read as one here.

    A line Docling puts in a page's margin is furniture (§10.3.1) where it is on more than one
    page, its numbers aside. On one page alone it is content that stands high or low: the date
    of an exam, the source under a chart. A Word file's own header has no page and is on every
    one. Furniture is **labelled** rather than dropped, because the discard is a chunking
    decision, and a parser that dropped it would also drop the evidence that it did.

    Hidden text is kept, as a PDF's is (§32.85): a slide its author does not show, a paragraph
    Word does not. A slide's notes are read after what is on the slide. A comment is not read
    (§32.148): it is what somebody said of the file, and it carries their name. Docling keeps
    both in one layer, where only the notes have a page.
    """
    from docling_core.types.doc.common.content_layer import ContentLayer

    layers = set(ContentLayer) - {ContentLayer.BACKGROUND}
    written: set[str] = set()
    margins = {
        (_unnumbered(item.text), provenance.page_no)
        for item in document.texts
        if item.content_layer is ContentLayer.FURNITURE
        for provenance in item.prov
    }
    heads = Counter(head for head, _page in margins)

    def running(item: Any, text: str) -> bool:
        head = _unnumbered(text)
        return not (head and getattr(item, "prov", None)) or heads[head] > 1

    def under(root: Any) -> list[Any]:
        walk = document.iterate_items(root=root, with_groups=True, included_content_layers=layers)
        return [item for item, _level in walk]

    def run_together(group: Any) -> str:
        return "".join(_raw(run) for run in under(group) if run is not group)

    for item, _level in document.iterate_items(with_groups=True, included_content_layers=layers):
        if item.self_ref in written:
            continue
        noted = item.content_layer is ContentLayer.NOTES
        if noted and not getattr(item, "prov", None):
            continue
        label, placed = _label(item), item
        if label in _TABLE_LABELS:
            text = _table_text(item)
            said = _comparable(text)
            for cell in item.data.table_cells:
                if (ref := getattr(cell, "ref", None)) is None:
                    continue
                for inner in under(ref.resolve(document)):
                    # A nested table is not in the cell's text, so it stays an item of its own.
                    own = run_together(inner) if _label(inner) == "inline" else _raw(inner)
                    if own and _comparable(own) in said:
                        written.add(inner.self_ref)
        elif label == "inline":
            runs = [run for run in under(item) if run is not item]
            written.update(run.self_ref for run in runs)
            text = "".join(map(_raw, runs)).strip()
            placed = runs[0] if runs else item
            parent = item.parent.resolve(document) if item.parent else None
            if parent is not None and not _raw(parent).strip():
                text = _numbered(parent, text)
        else:
            text = _numbered(item, _raw(item).strip())
        if text and noted:
            text = _worded(SPEAKER_NOTES, text) + text
        if text:
            furniture = item.content_layer is ContentLayer.FURNITURE and running(placed, text)
            yield placed, text, BlockKind.FURNITURE if furniture else _kind(label)


_SENTENCE_END: Final = re.compile(r"(?<=[.!?۔؟])\s+(?![a-z\d(\s])")


def _parts(item: Any, text: str) -> Iterator[tuple[Any, str]]:
    """`text` by the page it is printed on, for a paragraph that continues overleaf.

    The sentence that crosses stays whole, on the page it begins on: a quotation of it has to
    match one chunk.
    """
    provenances = list(getattr(item, "prov", None) or [])
    if not provenances:
        yield None, text
        return
    here, start, prefix = provenances[0], 0, len(text) - len(_raw(item).strip())
    for after in provenances[1:]:
        if after.page_no == here.page_no:
            continue
        end = _SENTENCE_END.search(text, max(start, after.charspan[0] + prefix - 1))
        if end is None:
            break
        yield here, text[start : end.start()]
        here, start = after, end.end()
    yield here, text[start:]


def _blocks(document: Any) -> Iterator[tuple[int | None, ParsedBlock]]:
    """Every text-bearing item, in the reading order Docling resolved.

    Reading order is Docling's own — that is what §32.12 chose it for and what §10.3.4's
    bake-off scores — so items are taken in the order `iterate_items` yields them rather than
    re-sorted by position, which would discard the model's judgement about a two-column page.
    """
    from docling_core.types.doc.common.content_layer import ContentLayer

    pages: dict[int, Page | None] = {}
    for item, text, kind in _items(document):
        for provenance, part in _parts(item, text):
            number = int(getattr(provenance, "page_no", 0) or 0)
            if number >= 1 and number not in pages:
                pages[number] = _page_geometry(document.pages.get(number))
            geometry = pages.get(number)
            rect = _rect(provenance, geometry) if geometry is not None else None
            if item.content_layer is ContentLayer.NOTES:
                rect = _WHOLE_SLIDE
            if rect is None:
                # No page, a page whose geometry Docling did not report, or a rectangle with no
                # area. The text is real and stays; what it loses is the rectangle, and a page
                # without one is a page that cannot be highlighted — so it travels unpaginated
                # rather than carrying a page number no highlight can resolve (§10.4).
                yield None, ParsedBlock(text=part, kind=kind)
            else:
                yield number, ParsedBlock(text=part, kind=kind, page=number, bbox=rect)


@dataclass(frozen=True, slots=True)
class _Line:
    """One line of a page's text layer, with where it is."""

    text: str
    box: Box | None


LAYER_LINE_MINIMUM: Final = 12
"""How many letters and digits a text-layer line needs before its absence from the parse counts.

A line shorter than this is a fragment - a hyphenated tail, a superscript, a figure's axis tick -
and whether Docling kept it says nothing about whether it lost something. The shortest line
whose loss mattered in the pages measured is a clause."""

_NOT_LETTERS: Final = re.compile(r"[\W_]+")


def _comparable(text: str) -> str:
    """Text reduced to what survives Docling's cleaning: letters and digits, case folded.

    Docling rejoins hyphenated words, re-spaces and re-flows lines, so a layer line is looked
    for in the parse by what it is made of rather than by how it is spaced or broken.
    """
    return _NOT_LETTERS.sub("", text).casefold()


def _unnumbered(text: str) -> str:
    """`_comparable` text without its digits, so that a page's number does not set it apart."""
    return re.sub(r"\d", "", _comparable(text))


def _parsed_text(document: Any) -> dict[int, str]:
    """For each page, everything the parse says on it, reduced by `_comparable`.

    Every item counts - a table's cells, a caption, a heading, the furniture the chunker will
    drop - and an item that runs across pages counts on each, so a line is "missing" only if
    nothing Docling kept on its page contains it.
    """
    gathered: dict[int, list[str]] = {}
    for item, text, _ in _items(document):
        for provenance in getattr(item, "prov", None) or []:
            gathered.setdefault(int(getattr(provenance, "page_no", 0) or 0), []).append(text)
    return {number: _comparable(" ".join(parts)) for number, parts in gathered.items()}


def _layer_lines(data: bytes, numbers: Sequence[int]) -> Iterator[tuple[int, list[_Line]]]:
    """The text layer of the given pages, a line at a time, read the way the parse read it.

    Through `docling-parse`, the backend Docling itself reads a PDF with, so a line the layout
    stage did not keep is judged against the same cells it was given, and through the clean-up
    Docling gives them, which turns the shaped letters an Arabic font stores into plain ones. A page
    is unloaded once read: the backend caches every decoded page.
    """
    from docling.utils.text_normalization import normalize_extracted_text
    from docling_parse.pdf_parser import ContentConfig, ContentLevel, DoclingPdfParser

    # Only the lines are made into Python objects: all of it took one real file four times as long.
    lines_only = ContentConfig(
        char_cells_content_level=ContentLevel.COMPUTE,
        word_cells_content_level=ContentLevel.COMPUTE,
        shapes_content_level=ContentLevel.COMPUTE,
        bitmaps_content_level=ContentLevel.COMPUTE,
    )
    document = DoclingPdfParser().load(io.BytesIO(data), lazy=True, content_config=lines_only)
    try:
        for number in numbers:
            try:
                lines = [
                    _Line(text=normalize_extracted_text(cell.text), box=_cell_box(cell))
                    for cell in document.get_page(number).textline_cells
                ]
            finally:
                document.unload_pages((number, number + 1))
            yield number, lines
    finally:
        document.unload()


def _cell_box(cell: Any) -> Box | None:
    try:
        box = cell.rect.to_bounding_box()
        return Box(x0=float(box.l), y0=float(box.b), x1=float(box.r), y1=float(box.t)).ordered()
    except (AttributeError, TypeError, ValueError):
        return None


def _missing(lines: Sequence[_Line], covered: str) -> list[list[_Line]]:
    """The runs of consecutive layer lines that the parse does not contain.

    A line starts a run only if it is long enough to judge (`LAYER_LINE_MINIMUM`) and absent;
    a short line inside a run is carried with it, so the recovered text reads as the layer does.
    """
    runs: list[list[_Line]] = []
    current: list[_Line] = []
    for line in lines:
        letters = _comparable(line.text)
        absent = len(letters) >= LAYER_LINE_MINIMUM and letters not in covered
        fragment = 0 < len(letters) < LAYER_LINE_MINIMUM
        if absent or (current and fragment):
            current.append(line)
        elif current:
            runs.append(current)
            current = []
    if current:
        runs.append(current)
    return runs


def _block_of(run: Sequence[_Line], number: int, geometry: Page | None) -> ParsedBlock:
    """One recovered run as a paragraph block, addressed like every other (§10.4)."""
    text = " ".join(line.text.strip() for line in run if line.text.strip())
    boxes = [line.box for line in run if line.box is not None]
    if geometry is not None and boxes:
        union = Box(
            x0=min(box.x0 for box in boxes),
            y0=min(box.y0 for box in boxes),
            x1=max(box.x1 for box in boxes),
            y1=max(box.y1 for box in boxes),
        )
        try:
            return ParsedBlock(
                text=text, kind=BlockKind.TEXT, page=number, bbox=normalise(union, geometry)
            )
        except DegenerateBoxError:
            pass
    return ParsedBlock(text=text, kind=BlockKind.TEXT)


def _recover(
    data: bytes, document: Any, *, skip: frozenset[int]
) -> tuple[dict[int, list[ParsedBlock]], list[str]]:
    """Text the layout stage dropped, put back from the text layer (§32.91).

    **Docling's layout model decides what is text, and it can decide wrongly for a whole page.**
    A light or dark filled box behind or over a paragraph - a textbook's callout, a shaded
    sidebar, a redaction bar - made the model call the region a picture, and every line of the
    page vanished from the parse: no error, no warning, a page with a text layer and nothing
    indexed (reproduced: six lines, one grey rectangle, zero lines kept). The same page under
    a different CPU's floating point can come out whole, which is how a test passed on one
    machine and failed on another. A layout model is the wrong place to rest a guarantee.

    So the guarantee is made from what is deterministic: the text layer. Every line of it long
    enough to judge that the parse does not contain is kept, as a paragraph block with its own
    rectangle, after the page's other blocks, and counted on the page
    (`ParsedPage.recovered_characters`). On a real paper this adds under one per cent of its
    characters - margin stamps and the text inside figures, which §32.85's standard (content is
    not discarded on a model's say-so) keeps.

    **Pages Docling failed on are not touched**: they are `unread_pages`, and the pipeline reads
    them with OCR (§32.86); recovering their layer here would index the very text that policy
    sent for a second opinion. A page this cannot read is named in a warning, not skipped
    silently.
    """
    parsed = _parsed_text(document)
    numbers = sorted(
        number
        for number in (getattr(document, "pages", None) or {})
        if number >= 1 and number not in skip
    )
    geometries: dict[int, Page | None] = {}
    recovered: dict[int, list[ParsedBlock]] = {}
    notes: list[str] = []
    try:
        for number, lines in _layer_lines(data, numbers):
            runs = _missing(lines, parsed.get(number, ""))
            if not runs:
                continue
            if number not in geometries:
                geometries[number] = _page_geometry(document.pages.get(number))
            recovered[number] = [_block_of(run, number, geometries[number]) for run in runs]
            notes.append(f"text layer recovered on page {number}")
    except Exception as error:
        logger.warning("The text layer could not be reconciled with the parse", exc_info=True)
        notes.append(f"text layer not reconciled: {type(error).__name__}")
    return recovered, notes


def _translate(
    document: Any,
    *,
    engine: str,
    warnings: tuple[str, ...],
    unread_pages: tuple[int, ...] = (),
    recovered: Mapping[int, Sequence[ParsedBlock]] | None = None,
) -> ParsedDocument:
    """A `DoclingDocument` in §10.4's schema.

    Splitting paginated blocks from unpaginated ones is what makes "this document has no
    pages" a different fact from "this parser did not record them" — a DOCX genuinely has no
    page 3, because pagination is a rendering property of a word processor rather than of the
    file (§10.4).
    """
    paginated: dict[int, list[ParsedBlock]] = {}
    loose: list[ParsedBlock] = []
    for number, block in _blocks(document):
        if number is None:
            loose.append(block)
        else:
            paginated.setdefault(number, []).append(block)

    supplied: dict[int, int] = {}
    for number, blocks in (recovered or {}).items():
        for block in blocks:
            if block.page is None:
                loose.append(block)
            else:
                paginated.setdefault(number, []).append(block)
                supplied[number] = supplied.get(number, 0) + len(block.text)

    pages = tuple(
        ParsedPage(
            number=number,
            blocks=tuple(paginated[number]),
            replacement_ratio=_replacement_ratio(paginated[number]),
            recovered_characters=supplied.get(number, 0),
        )
        for number in sorted(paginated)
    )
    declared = len(getattr(document, "pages", {}) or {})
    return ParsedDocument(
        pages=pages,
        blocks=tuple(loose),
        engine=engine,
        born_digital=True,
        page_count=declared or (len(pages) or None),
        warnings=warnings,
        unread_pages=unread_pages,
    )


def _replacement_ratio(blocks: list[ParsedBlock]) -> float:
    body = "".join(block.text for block in blocks)
    return body.count("�") / len(body) if body else 0.0


def prefetch_models(directory: Path) -> None:
    """Download into `directory` the models `DoclingParser` loads and no others (§32.89).

    The layout model and the table model: `_build` turns OCR off and Docling's code, formula
    and picture enrichments are off by default, so the picture classifier, the code and formula
    model and the OCR models the downloader fetches unless told not to are left out. The
    layout model comes in every engine variant it ships (about 670 MB in all). Verified by
    parsing a PDF with `HF_HUB_OFFLINE=1`, an empty Hugging Face cache and
    `DOCLING_ARTIFACTS_PATH` pointing here: it succeeds, and the cache stays empty.
    """
    from docling.utils.model_downloader import download_models

    download_models(
        output_dir=directory,
        with_layout=True,
        with_tableformer=True,
        with_code_formula=False,
        with_picture_classifier=False,
        with_rapidocr=False,
    )


def main() -> int:
    """`python -m eulen.knowledge.ingestion.structural`: the image's build step (§32.89), run by
    `nixpacks.toml` for a service that sets `DOCLING_ARTIFACTS_PATH`.

    Downloads the models into `DOCLING_ARTIFACTS_PATH`, the directory Docling itself reads them
    from at run time, so one value names where they are put and where they are found. Unset, it
    refuses: a download into the Hugging Face cache would leave the image holding nothing the
    running process looks at.
    """
    from docling.datamodel.settings import settings

    logging.basicConfig(level=logging.INFO)
    directory = settings.artifacts_path
    if directory is None:
        logger.error("DOCLING_ARTIFACTS_PATH is not set, so there is nowhere to put the models")
        return 2
    prefetch_models(directory)
    logger.info(
        "The structural parser's models are in place", extra={"models_directory": str(directory)}
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())


__all__ = ["ENGINE_NAME", "DoclingParser", "prefetch_models"]
