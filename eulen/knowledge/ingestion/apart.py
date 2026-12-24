"""A stranger's PDF, read and drawn in a process of its own (§7.6, §32.147).

**Why.** The libraries that read and draw a PDF, docling-parse and PDFium, are native code, and
they do what the file says. A kilobyte of PDF can end the process that reads it, with a drawing
that contains itself, or keep it drawing for ever, with drawings nested tenfold (measured
2026-12-24). In a worker the first was the end of every job it had, and then of every worker that
took them up again; the second kept the lock every other page waits for (`knowledge/pdfium.py`).
Native code cannot be asked to stop, so each call here has a process of its own
(`external/reader.py`), a limit on its time and one on its memory, and what a file does to its
reader it does there.

**What is still read in the worker.** Docling's own pass, with the gigabyte of models it holds. It
reads and draws with the code that `probe` has just tried the file on, so a file that ends its
reader ends it here.
"""

from __future__ import annotations

import asyncio
import faulthandler
import threading
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from typing import Final

from eulen.knowledge.external.reader import MarkupReader, ReadRefusedError
from eulen.knowledge.ingestion.branch import Triage, draw_pdf, probe_pdf
from eulen.knowledge.ingestion.parsers import DocumentParseError, PageImage
from eulen.knowledge.ingestion.render import render_pages

PAGE_SECONDS: Final = 30.0
"""How long one page may take to be read, or drawn. The slowest of 1,141 real pages took 1.2 seconds
(19 public PDFs, measured 2026-12-24)."""

FILE_SECONDS: Final = 1800.0
"""How long all of its pages may take: half the hour its job has. The slowest of those files took a
quarter of a second a page, and a page that is one scan at 600 dots to the inch takes one."""

MEMORY_BYTES: Final = 4 * 1024**3
"""The address space a file may be read in. The largest of those took half a gigabyte, and one image
30,000 pixels square takes 1.4."""

_PROCESSES: Final = threading.BoundedSemaphore(4)
"""How many run at once for one Eulen process: each takes a core and a few hundred megabytes. One
person may have three files in hand, and the fourth keeps everyone else's moving."""


def probe(data: bytes, *, language: str | None = None) -> Triage:
    """`branch.probe_pdf`, and the file drawn once if Docling is to draw it."""
    return _apart("docling_parse.pdf_parser", _probe, (data, language, PAGE_SECONDS))


def render(data: bytes, *, pages: Sequence[int], dpi: int) -> tuple[PageImage, ...]:
    """`render.render_pages`."""
    return _apart("pypdfium2", _render, (data, tuple(pages), dpi, PAGE_SECONDS))


def _apart[A, R](library: str, function: Callable[[A], R], argument: A) -> R:
    """`function(argument)` in a child that has already imported `library`, so that importing it is
    not counted as a page's time.

    Raises `DocumentParseError` for a file that ended its reader, or was not read in time, and
    `ReaderUnavailableError` where there was no process to read it in.
    """

    async def call() -> R:
        reader = MarkupReader(
            processes=1,
            deadline_seconds=FILE_SECONDS,
            memory_bytes=MEMORY_BYTES,
            preload=(__name__, library),
        )
        try:
            return await reader.run(function, argument)
        finally:
            await reader.close()

    try:
        with _PROCESSES:
            return asyncio.run(call())
    except ReadRefusedError as error:
        raise DocumentParseError(library, error.reason) from error


def _probe(request: tuple[bytes, str | None, float]) -> Triage:
    data, language, page_seconds = request
    with _page_by_page(page_seconds) as next_page:
        triage = probe_pdf(data, language=language, on_page=next_page)
        if any(page.carries_text for page in triage.pages):
            # Docling is given such a file whole, and draws every page it is given. Some pages
            # are read in a second and never drawn.
            draw_pdf(data, on_page=next_page)
    return triage


def _render(request: tuple[bytes, tuple[int, ...], int, float]) -> tuple[PageImage, ...]:
    data, pages, dpi, page_seconds = request
    drawn: list[PageImage] = []
    with _page_by_page(page_seconds) as next_page:
        for number in pages:
            next_page()
            drawn += render_pages(data, pages=(number,), dpi=dpi)
    return tuple(drawn)


@contextmanager
def _page_by_page(seconds: float) -> Generator[Callable[[], None]]:
    """End this process, a child's, unless what is yielded is called again within `seconds`.

    The child ends itself, because one whose parent has died is under nobody else's deadline.
    """

    def next_page() -> None:
        faulthandler.dump_traceback_later(seconds, exit=True)

    next_page()
    try:
        yield next_page
    finally:
        faulthandler.cancel_dump_traceback_later()


__all__ = ["FILE_SECONDS", "MEMORY_BYTES", "PAGE_SECONDS", "probe", "render"]
