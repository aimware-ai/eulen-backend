"""A stranger's file, read and drawn in a process that is not the worker's (§7.6, §32.147).

**Why.** The libraries that read and draw a PDF, docling-parse and PDFium, are native code, and
they do what the file says. A kilobyte of PDF can end the process that reads it, with a drawing
that contains itself, or keep it drawing for ever, with drawings nested tenfold (measured
2026-12-24). In a worker the first was the end of every job it had, and then of every worker that
took them up again; the second kept the lock every other page waits for (`knowledge/pdfium.py`).
Native code cannot be asked to stop, so what a file does to its reader it does in a child process
(`external/reader.py`).

**A process a call, and one for Docling.** `probe` and `render` start a process each time, with a
limit on its time and one on its memory. Docling keeps one (`DoclingProcess`), because its models
take nine seconds to load and a gigabyte to hold, so there each file waits for the one before it.
That is why `probe` also draws what Docling will draw: a page that takes for ever is found where
nobody is waiting behind it.
"""

from __future__ import annotations

import asyncio
import faulthandler
import threading
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from functools import cache
from typing import Final

from eulen.knowledge.external.reader import MarkupReader, ReadRefusedError
from eulen.knowledge.ingestion.branch import Triage, draw_pdf, probe_pdf
from eulen.knowledge.ingestion.parsers import DocumentParseError, PageImage, ParsedDocument
from eulen.knowledge.ingestion.render import render_pages
from eulen.knowledge.ingestion.structural import ENGINE_NAME, DoclingParser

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

DOCLING_SECONDS: Final = 4 * FILE_SECONDS
"""How long Docling may take over one file: about a second a page, four times what `probe` takes,
and a PDF has at most 5,000 (`hardening.MAXIMUM_PDF_PAGES`)."""


def probe(data: bytes, *, language: str | None = None) -> Triage:
    """`branch.probe_pdf`, and the file drawn once if Docling is to draw it."""
    return _apart("docling_parse.pdf_parser", _probe, (data, language, PAGE_SECONDS))


def render(data: bytes, *, pages: Sequence[int], dpi: int) -> tuple[PageImage, ...]:
    """`render.render_pages`."""
    return _apart("pypdfium2", _render, (data, tuple(pages), dpi, PAGE_SECONDS))


class DoclingProcess:
    """`structural.DoclingParser`, in the one process that holds its models.

    A file that ends the process is refused, and the next has a new one, once that has loaded the
    models again. Its memory has no limit: a PDF's pages have just been read and drawn within one.
    """

    def __init__(self) -> None:
        self._reader = MarkupReader(
            processes=1, deadline_seconds=DOCLING_SECONDS, memory_bytes=None, preload=(__name__,)
        )
        # Jobs call from threads, each with an event loop of its own, and the reader's queue is
        # good for one loop only.
        self._turn = threading.Lock()

    @property
    def name(self) -> str:
        return ENGINE_NAME

    def available(self) -> bool:
        return DoclingParser().available()

    def warm_up(self) -> None:
        self._run(_warm_up, None)

    def parse(self, data: bytes, *, language: str | None = None) -> ParsedDocument:
        return self._run(_parse, (data, language))

    def _run[A, R](self, function: Callable[[A], R], argument: A) -> R:
        try:
            with self._turn:
                return asyncio.run(self._reader.run(function, argument))
        except ReadRefusedError as error:
            raise DocumentParseError(ENGINE_NAME, error.reason) from error


@cache
def _docling() -> DoclingParser:
    """The child's own, kept with its models from file to file."""
    return DoclingParser()


def _warm_up(_: None) -> None:
    _docling().warm_up()


def _parse(request: tuple[bytes, str | None]) -> ParsedDocument:
    data, language = request
    return _docling().parse(data, language=language)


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


__all__ = [
    "DOCLING_SECONDS",
    "FILE_SECONDS",
    "MEMORY_BYTES",
    "PAGE_SECONDS",
    "DoclingProcess",
    "probe",
    "render",
]
