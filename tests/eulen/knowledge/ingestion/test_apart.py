"""An uploaded file read and drawn in a process that is not the worker's (§7.6, §32.147).

Real processes and real files throughout: what is under test is that a file made to end its reader,
or to keep it for ever, does so to a process nobody else is using.
"""

from __future__ import annotations

import asyncio
import pickle
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import pytest

from eulen.knowledge.external import reader
from eulen.knowledge.external.reader import MarkupReader
from eulen.knowledge.ingestion import apart
from eulen.knowledge.ingestion.branch import probe_pdf
from eulen.knowledge.ingestion.parsers import DocumentParseError
from eulen.knowledge.ingestion.pipeline import ExtractionCancelledError, RouteUnavailableError
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.ingestion.render import PageRenderError, render_pages
from eulen.knowledge.ingestion.structural import DoclingParser
from tests.eulen.knowledge.external.reader_calls import die
from tests.eulen.knowledge.ingestion import reader_calls
from tests.eulen.knowledge.ingestion.conftest import (
    born_digital_pdf,
    crowded_pdf,
    docx,
    drawn_pdf,
    endless_drawing_pdf,
    require_docling_models,
)

LINES = ["The mitochondrion is the site of oxidative phosphorylation in eukaryotic cells."] * 3

NO_LARGER_PICTURE = 33_000
"""The width of a page Docling draws, and cannot draw again at twice the size: a picture has at most
65,535 pixels a side there."""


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


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux keeps a limit on a child's memory")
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


# ------------------------------------------------------------------ Docling's process ---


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


def test_a_file_that_ends_docling_is_refused_and_the_next_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docling = apart.DoclingProcess()

    with monkeypatch.context() as patch:
        patch.setattr(apart, "_parse", die)
        with pytest.raises(DocumentParseError, match=r"docling .* its reader stopped"):
            docling.parse(b"")

    assert "Chloroplasts" in docling.parse(docx(["Chloroplasts capture light energy."])).text


def test_a_file_that_keeps_docling_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(apart, "DOCLING_SECONDS", 0.1)

    with pytest.raises(DocumentParseError, match=r"docling .* not read within 0\.1 seconds"):
        apart.DoclingProcess().parse(docx(["Chloroplasts capture light energy."]))


def test_what_docling_says_of_a_file_it_cannot_read_arrives_whole() -> None:
    broken = b"not a document"
    with pytest.raises(DocumentParseError) as here:
        DoclingParser().parse(broken)

    with pytest.raises(DocumentParseError) as there:
        apart.DoclingProcess().parse(broken)

    assert (str(there.value), vars(there.value)) == (str(here.value), vars(here.value))


@pytest.mark.parametrize(
    "error",
    [
        DocumentParseError("azure", "throttled", billed_units=3, estimated_units=2),
        PageRenderError("no page"),
        RouteUnavailableError(IngestionRoute.PAGED),
        ExtractionCancelledError("azure", billed_units=4),
    ],
    ids=lambda error: type(error).__name__,
)
def test_no_parse_error_is_changed_by_crossing_processes(error: DocumentParseError) -> None:
    arrived = pickle.loads(pickle.dumps(error))

    assert type(arrived) is type(error)
    assert (str(arrived), vars(arrived)) == (str(error), vars(error))
