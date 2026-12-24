"""An uploaded PDF read and drawn in a process of its own (§7.6, §32.147).

Real processes and real files throughout: what is under test is that a file made to end its reader,
or to keep it for ever, does so to a process nobody else is using.
"""

from __future__ import annotations

import asyncio
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import pytest

from eulen.knowledge.external.reader import MarkupReader
from eulen.knowledge.ingestion import apart
from eulen.knowledge.ingestion.branch import probe_pdf
from eulen.knowledge.ingestion.parsers import DocumentParseError
from eulen.knowledge.ingestion.render import render_pages
from tests.eulen.knowledge.ingestion import reader_calls
from tests.eulen.knowledge.ingestion.conftest import (
    born_digital_pdf,
    crowded_pdf,
    endless_drawing_pdf,
)

LINES = ["The mitochondrion is the site of oxidative phosphorylation in eukaryotic cells."] * 3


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
    ],
)
def test_a_file_that_would_end_or_keep_docling_is_refused(
    data: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(apart, "PAGE_SECONDS", 3.0)

    with pytest.raises(DocumentParseError, match="its reader stopped"):
        apart.probe(data)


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
