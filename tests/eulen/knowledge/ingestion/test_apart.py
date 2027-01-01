"""An uploaded file read and drawn in a process that is not the worker's (§7.6, §32.147).

Real processes and real files throughout: what is under test is that a file made to end its reader,
or to keep it for ever, does so to a process nobody else is using.
"""

from __future__ import annotations

import asyncio
import io
import pickle
import sys
import threading
import time
import zipfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import psutil
import pytest

from eulen.knowledge.external import reader
from eulen.knowledge.external.reader import MarkupReader, ReaderUnavailableError
from eulen.knowledge.ingestion import apart
from eulen.knowledge.ingestion.branch import probe_pdf
from eulen.knowledge.ingestion.hardening import SanitisationError, sanitise_pdf
from eulen.knowledge.ingestion.parsers import DocumentParseError, DocumentParser
from eulen.knowledge.ingestion.pipeline import ExtractionCancelledError, RouteUnavailableError
from eulen.knowledge.ingestion.plain import SpreadsheetParser
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.ingestion.render import PageRenderError, render_pages
from eulen.knowledge.ingestion.structural import DoclingParser
from tests.eulen.knowledge.external.reader_calls import die, double, sleep_then_echo
from tests.eulen.knowledge.ingestion import reader_calls
from tests.eulen.knowledge.ingestion.conftest import (
    active_content_pdf,
    born_digital_pdf,
    crowded_pdf,
    docx,
    drawn_pdf,
    endless_drawing_pdf,
    imageless_pdf,
    require_docling_models,
    xlsx,
    zip_container,
)

LINES = ["The mitochondrion is the site of oxidative phosphorylation in eukaryotic cells."] * 3

WORDS = docx(["Chloroplasts capture light energy."])
MARKS = xlsx("Marks", [["Student", "Mark"], ["Amal", 17]])

on_linux = pytest.mark.skipif(
    sys.platform != "linux", reason="only Linux keeps a limit on a child's memory"
)

NO_LARGER_PICTURE = 33_000
"""The width of a page Docling draws, and cannot draw again at twice the size: a picture has at most
65,535 pixels a side there."""


def test_a_file_is_cleaned_apart_as_it_is_here() -> None:
    data = active_content_pdf()

    assert apart.sanitise(data) == (sanitise_pdf(data), 1)


def test_one_that_ends_the_process_that_cleans_it_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(apart, "_sanitise", die)

    with pytest.raises(DocumentParseError, match=r"pypdf .* its reader stopped"):
        apart.sanitise(active_content_pdf())


@on_linux
def test_a_book_is_given_memory_by_its_size(monkeypatch: pytest.MonkeyPatch) -> None:
    """`pypdf` takes nine times what a scan does, and the library's may be hundreds of megabytes."""
    monkeypatch.setattr(apart, "MEMORY_BYTES", 2**29)
    size = 60_000_000
    scan = b"<< /Type /XObject /Subtype /Image /Width 6000 /Height 10000 /ColorSpace /DeviceGray "
    scan += b"/BitsPerComponent 8 /Length %d >>\nstream\n%s\nendstream" % (size, bytes(size))

    assert apart.sanitise(drawn_pdf(b"/X Do", scan))[1] == 1


def test_a_file_is_measured_apart_as_it_is_here() -> None:
    data = born_digital_pdf(LINES, pages=2)

    assert apart.probe(data, language="ar") == probe_pdf(data, language="ar")


def test_pages_are_drawn_apart_as_they_are_here() -> None:
    data = born_digital_pdf(LINES, pages=3)

    assert apart.render(data, pages=(3, 1), dpi=72) == render_pages(data, pages=(3, 1), dpi=72)


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(endless_drawing_pdf(), id="a drawing that contains itself"),
        pytest.param(crowded_pdf(text=LINES), id="a page read at once and never drawn"),
        pytest.param(crowded_pdf(text=LINES, width=NO_LARGER_PICTURE), id="and too wide as well"),
    ],
)
def test_a_file_that_would_end_or_keep_docling_is_refused(
    data: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(apart, "PAGE_SECONDS", 3.0)

    with pytest.raises(DocumentParseError, match="its reader stopped"):
        apart.probe(data)


def test_a_page_that_is_only_long_is_read() -> None:
    """A web page saved as one page, or a whiteboard."""
    assert apart.probe(drawn_pdf(b"", text=LINES, width=NO_LARGER_PICTURE)).born_digital


def test_a_scan_is_refused_where_it_is_drawn(monkeypatch: pytest.MonkeyPatch) -> None:
    """Docling is not given a file without text, so `probe` does not draw one: that would be most of
    what reading a long scan costs, twice."""
    monkeypatch.setattr(apart, "PAGE_SECONDS", 3.0)
    data = crowded_pdf()

    assert apart.probe(data).scanned_pages == (1,)
    with pytest.raises(DocumentParseError, match="its reader stopped"):
        apart.render(data, pages=(1,), dpi=200)


def test_four_files_are_read_at_once_and_no_more(monkeypatch: pytest.MonkeyPatch) -> None:
    """A worker takes ten uploads at once, and each reader holds a core and its libraries."""
    four, lock = threading.Barrier(4), threading.Lock()
    reading = most = 0

    class Reader:
        def __init__(self, **_: object) -> None: ...

        async def run(self, _function: object, _argument: object) -> None:
            nonlocal reading, most
            with lock:
                reading += 1
                most = max(most, reading)
            four.wait(timeout=30)
            await asyncio.sleep(0.02)
            with lock:
                reading -= 1

        async def close(self) -> None: ...

    monkeypatch.setattr(apart, "MarkupReader", Reader)

    with ThreadPoolExecutor(8) as jobs:
        list(jobs.map(apart.probe, [b""] * 8))

    assert most == 4


@on_linux
@pytest.mark.parametrize("call", [reader_calls.memory_to_probe, reader_calls.memory_to_render])
async def test_an_ordinary_file_leaves_most_of_its_memory_unused(
    call: Callable[[bytes], int],
) -> None:
    """The native libraries reserve address space before a file asks for any, and how much is their
    version's decision. Past this, the limit would begin to refuse real files."""
    reader = MarkupReader(processes=1, deadline_seconds=60, memory_bytes=apart.MEMORY_BYTES)
    try:
        used = await reader.run(call, born_digital_pdf(LINES, pages=3))
    finally:
        await reader.close()

    assert used < apart.MEMORY_BYTES / 2


# -------------------------------------------------------------- a job that gives up ---


def test_a_file_is_let_go_of_when_its_job_gives_up() -> None:
    """A job is stopped from outside, and the thread that waits for the reader is not. The file
    would be read to its end for nobody, and the one behind it would wait."""
    gave_up, process = threading.Event(), apart.Apart(SpreadsheetParser())

    def read(call: Callable[[], object]) -> object:
        with apart.stopped_by(gave_up):
            return call()

    here = psutil.Process()
    others = set(here.children(recursive=True))
    process._run(double, 1)
    with ThreadPoolExecutor(2) as jobs:
        reading = [
            jobs.submit(read, lambda: process._run(sleep_then_echo, 120.0)),
            jobs.submit(read, lambda: apart._apart("json", sleep_then_echo, 120.0, size=0)),
        ]
        time.sleep(3)
        readers = set(here.children(recursive=True)) - others
        gave_up.set()
        for ended in reading:
            with pytest.raises(ReaderUnavailableError):
                ended.result(timeout=60)

    assert len(readers) >= 2
    assert psutil.wait_procs(readers, timeout=30)[1] == []
    assert process._run(double, 4) == 8


def test_and_leaves_the_queue_if_it_still_waits() -> None:
    gave_up, process = threading.Event(), apart.Apart(SpreadsheetParser())
    gave_up.set()

    with (
        process._turn,
        apart.stopped_by(gave_up),
        pytest.raises(ReaderUnavailableError, match="before its turn"),
    ):
        process.parse(MARKS)


# ---------------------------------------------------------------- a parser's process ---


@pytest.mark.parametrize(
    ("parser", "data"), [(DoclingParser(), WORDS), (SpreadsheetParser(), MARKS)]
)
def test_a_document_is_read_apart_as_it_is_here(parser: DocumentParser, data: bytes) -> None:
    assert apart.Apart(parser).parse(data) == parser.parse(data)


def test_a_file_that_unpacks_into_more_text_than_one_may_hold_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(apart, "MAXIMUM_CHARACTERS", 10)

    with pytest.raises(DocumentParseError, match="more text"):
        apart._parse((SpreadsheetParser, MARKS, None))


@on_linux
def test_a_workbook_there_is_no_memory_for_is_refused_and_the_next_is_read() -> None:
    """Eight million empty cells, which compress to thirty kilobytes."""
    with zipfile.ZipFile(io.BytesIO(MARKS)) as parts:
        members = {name: parts.read(name) for name in parts.namelist()}
    sheet = "xl/worksheets/sheet1.xml"
    cells = b"<row>" + b"<c/>" * 8_000_000 + b"</row></sheetData>"
    members[sheet] = members[sheet].replace(b"</sheetData>", cells)
    workbooks = apart.Apart(SpreadsheetParser(), memory_bytes=2**30)

    with pytest.raises(DocumentParseError):
        workbooks.parse(zip_container(members))

    assert "Amal" in workbooks.parse(MARKS).text


@on_linux
@pytest.mark.parametrize(
    ("make", "data", "memory"),
    [
        (lambda: apart.Apart(SpreadsheetParser()), MARKS, apart.MEMORY_BYTES),
        (lambda: apart.Apart(DoclingParser()), WORDS, apart.MEMORY_BYTES),
        (apart.DoclingProcess, born_digital_pdf(LINES, pages=3), apart.DOCLING_MEMORY_BYTES),
    ],
    ids=["workbook", "word", "pdf"],
)
def test_an_ordinary_document_leaves_a_third_of_its_parsers_memory_unused(
    make: Callable[[], apart.Apart], data: bytes, memory: int
) -> None:
    """As above: a parser's libraries reserve far more than a file asks for."""
    require_docling_models()
    process = make()
    process.parse(data)

    assert process._run(reader_calls.most_held, None) < memory * 2 / 3


def test_a_file_that_comes_while_the_models_load_is_read_as_it_is_here(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker loads them on a thread while uploads may already be arriving, and one process
    holds them however many ask."""
    require_docling_models()
    launched: list[object] = []
    launch = reader._launch

    def counted(*settings: object) -> object:
        launched.append(settings)
        return launch(*settings)  # type: ignore[arg-type]

    monkeypatch.setattr(reader, "_launch", counted)
    docling, data = apart.DoclingProcess(), born_digital_pdf(LINES, pages=2)

    with ThreadPoolExecutor(3) as jobs:
        warming = jobs.submit(docling.warm_up)
        documents = [jobs.submit(docling.parse, data) for _ in range(2)]

    assert warming.result() is None
    assert [document.result() for document in documents] == [DoclingParser().parse(data)] * 2
    assert len(launched) == 1


def test_a_file_that_ends_its_parser_is_refused_and_the_next_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    documents = apart.Apart(DoclingParser())

    with monkeypatch.context() as patch:
        patch.setattr(apart, "_parse", die)
        with pytest.raises(DocumentParseError, match=r"docling .* its reader stopped"):
            documents.parse(b"")

    assert "Chloroplasts" in documents.parse(WORDS).text


def test_a_file_that_keeps_its_parser_is_refused() -> None:
    with pytest.raises(DocumentParseError, match=r"docling .* not read within 0\.1 seconds"):
        apart.Apart(DoclingParser(), seconds=0.1).parse(WORDS)


def test_what_a_parser_says_of_a_file_it_cannot_read_arrives_whole() -> None:
    broken = b"not a document"
    with pytest.raises(DocumentParseError) as here:
        DoclingParser().parse(broken)

    with pytest.raises(DocumentParseError) as there:
        apart.Apart(DoclingParser()).parse(broken)

    assert (str(there.value), vars(there.value)) == (str(here.value), vars(here.value))


@pytest.mark.parametrize(
    "error",
    [
        DocumentParseError("azure", "throttled", billed_units=3, estimated_units=2),
        PageRenderError("no page"),
        RouteUnavailableError(IngestionRoute.PAGED),
        ExtractionCancelledError("azure", billed_units=4),
        SanitisationError("it needs a password to open"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_no_refusal_is_changed_by_crossing_processes(error: Exception) -> None:
    arrived = pickle.loads(pickle.dumps(error))

    assert type(arrived) is type(error)
    assert (str(arrived), vars(arrived)) == (str(error), vars(error))


def test_the_text_layer_of_the_opening_pages_is_read_and_a_scan_has_none() -> None:
    file = born_digital_pdf(LINES, pages=3)
    first, second = apart.text_layer(file, pages=2, characters=5_000)
    assert LINES[0] in first
    assert LINES[0] in second
    assert apart.text_layer(file, pages=2, characters=9) == (first[:9], second[:9])
    assert apart.text_layer(imageless_pdf(), pages=2, characters=9) == ("",)
    with pytest.raises(DocumentParseError):
        apart.text_layer(b"%PDF-1.7 and nothing else", pages=2, characters=9)
