"""A stranger's file, opened in a process that is not the worker's (§7.6, §32.147).

**Why.** The libraries that read and draw a PDF, docling-parse and PDFium, are native code, and
they do what the file says. A kilobyte of PDF can end the process that reads it, with a drawing
that contains itself, or keep it drawing for ever, with drawings nested tenfold (measured
2026-12-24). In a worker the first was the end of every job it had, and then of every worker that
took them up again; the second kept the lock every other page waits for (`knowledge/pdfium.py`).
Files unpack as well: sixty kilobytes of Word file hold more paragraphs than there is memory for,
and nine megabytes of PDF a million objects, two gigabytes to the library that cleans it. None of
them can be asked to stop, so what a file does to its reader it does in a child process
(`external/reader.py`), with a limit on its time and one on its memory.

**A process a call, and one a parser.** `sanitise`, `probe`, `render` and `text_layer` start one
each time. A parser keeps one (`Apart`), because it takes seconds to import, and Docling's models
nine more and a gigabyte: so there each file waits for the one before it. That is why `probe` also
draws what Docling will draw: a page that takes for ever is found where nobody is waiting behind it.
A file whose job has given up is let go of, or those behind it would wait for nobody (`stopped_by`).
"""

from __future__ import annotations

import asyncio
import faulthandler
import io
import threading
from collections.abc import Callable, Generator, Sequence
from contextlib import closing, contextmanager
from contextvars import ContextVar
from functools import cache
from typing import Final, cast

from eulen.knowledge.external.reader import (
    MarkupReader,
    ReaderUnavailableError,
    ReadRefusedError,
)
from eulen.knowledge.ingestion.branch import Triage, draw_pdf, probe_pdf
from eulen.knowledge.ingestion.hardening import MAXIMUM_PDF_PAGES, sanitise_pdf
from eulen.knowledge.ingestion.parsers import (
    MAXIMUM_CHARACTERS,
    DocumentParseError,
    DocumentParser,
    PageImage,
    ParsedDocument,
)
from eulen.knowledge.ingestion.render import render_pages
from eulen.knowledge.ingestion.structural import DoclingParser
from eulen.knowledge.pdfium import PDFIUM_LOCK

PAGE_SECONDS: Final = 30.0
"""How long one page may take to be read, or drawn. The slowest of 1,141 real pages took 1.2 seconds
(19 public PDFs, measured 2026-12-24)."""

FILE_SECONDS: Final = 1800.0
"""How long all of its pages may take: half the hour its job has. The slowest of those files took a
quarter of a second a page, and a page that is one scan at 600 dots to the inch takes one."""

MEMORY_BYTES: Final = 4 * 1024**3
"""The address space a file may be read in. The largest of those took half a gigabyte, and one image
30,000 pixels square takes 1.4."""

BOOK_MEMORY: Final = 10
"""How many times its own size a PDF is given besides. `pypdf` takes nine to clean a scan (Linux,
72 and 286 MB, measured 2026-12-25), and a book of the library's may be hundreds of megabytes."""

_PROCESSES: Final = threading.BoundedSemaphore(4)
"""How many run at once for one Eulen process: each takes a core and a few hundred megabytes. One
person may have three files in hand, and the fourth keeps everyone else's moving."""

DOCLING_SECONDS: Final = 10.0 * MAXIMUM_PDF_PAGES
"""How long Docling may take over one PDF: ten seconds for each page it may have. Most take one, and
those of a tax guide, a table on every page, took nine (on a busy laptop, measured 2026-12-24). It
is there for the book library: an upload's job gives up within the hour."""

DOCLING_MEMORY_BYTES: Final = 2 * MEMORY_BYTES
"""The same, for Docling with its models. They reserve 3 GB before the first file and 4.4 after one
of thirty pages, or of 24 scanned at 600 dots to the inch, on four cores as on sixty-four (Linux,
measured 2026-12-24). A book of 191 MB took 5.2, so there is room for one of 500."""

_GIVEN_UP: Final[ContextVar[threading.Event | None]] = ContextVar("given_up", default=None)


@contextmanager
def stopped_by(cancel: threading.Event | None) -> Generator[None]:
    """Within this, a file is let go of a second after `cancel` is set: its process is stopped, or
    its place in the queue given up, and `ReaderUnavailableError` raised."""
    token = _GIVEN_UP.set(cancel)
    try:
        yield
    finally:
        _GIVEN_UP.reset(token)


def sanitise(data: bytes) -> tuple[bytes, int]:
    """`hardening.sanitise_pdf`, and how many pages the file has."""
    return _apart("pypdf", _sanitise, data, size=len(data))


def probe(data: bytes, *, language: str | None = None) -> Triage:
    """`branch.probe_pdf`, and the file drawn once if Docling is to draw it."""
    request = (data, language, PAGE_SECONDS)
    return _apart("docling_parse.pdf_parser", _probe, request, size=len(data))


def render(data: bytes, *, pages: Sequence[int], dpi: int) -> tuple[PageImage, ...]:
    """`render.render_pages`."""
    request = (data, tuple(pages), dpi, PAGE_SECONDS)
    return _apart("pypdfium2", _render, request, size=len(data))


def text_layer(data: bytes, *, pages: int, characters: int) -> tuple[str, ...]:
    """The text a PDF carries on each of its first `pages` pages, `characters` of each at most, and
    nothing for one that is a scan."""
    request = (data, pages, characters, PAGE_SECONDS)
    return _apart("pypdfium2", _text_layer, request, size=len(data))


class Apart:
    """`parser`, in a process of its own that reads one file at a time and stays for the next.

    A file that ends the process is refused, and the next has a new one.
    """

    def __init__(
        self,
        parser: DocumentParser,
        *,
        seconds: float = FILE_SECONDS,
        memory_bytes: int = MEMORY_BYTES,
    ) -> None:
        self._parser = parser
        self._reader = MarkupReader(
            processes=1, deadline_seconds=seconds, memory_bytes=memory_bytes, preload=(__name__,)
        )
        # Jobs call from threads, each with an event loop of its own, and the reader's queue is
        # good for one loop only.
        self._turn = threading.Lock()

    @property
    def name(self) -> str:
        return self._parser.name

    def available(self) -> bool:
        return self._parser.available()

    def parse(self, data: bytes, *, language: str | None = None) -> ParsedDocument:
        return self._run(_parse, (type(self._parser), data, language))

    def _run[A, R](self, function: Callable[[A], R], argument: A) -> R:
        try:
            with _place(self._turn):
                return asyncio.run(_read(self._reader, function, argument))
        except ReadRefusedError as error:
            raise DocumentParseError(self.name, error.reason) from error


class DoclingProcess(Apart):
    """Docling with the models it reads a PDF with, loaded before the first one comes."""

    def __init__(self) -> None:
        super().__init__(
            DoclingParser(), seconds=DOCLING_SECONDS, memory_bytes=DOCLING_MEMORY_BYTES
        )

    def warm_up(self) -> None:
        self._run(_warm_up, None)


@cache
def _kept(kind: type[DocumentParser]) -> DocumentParser:
    """The child's own parser, kept with what it has loaded from file to file."""
    return kind()


def _warm_up(_: None) -> None:
    cast(DoclingParser, _kept(DoclingParser)).warm_up()


def _parse(request: tuple[type[DocumentParser], bytes, str | None]) -> ParsedDocument:
    kind, data, language = request
    document = _kept(kind).parse(data, language=language)
    if len(document.text) > MAXIMUM_CHARACTERS:
        raise DocumentParseError(document.engine, "it holds more text than any file may")
    return document


def _apart[A, R](library: str, function: Callable[[A], R], argument: A, *, size: int) -> R:
    """`function(argument)` in a child that has already imported `library`, so that importing it is
    not counted as a page's time. The file in `argument` is `size` bytes long.

    Raises `DocumentParseError` for a file that ended its reader, or was not read in time, and
    `ReaderUnavailableError` where there was no process to read it in.
    """

    async def call() -> R:
        reader = MarkupReader(
            processes=1,
            deadline_seconds=FILE_SECONDS,
            memory_bytes=MEMORY_BYTES + BOOK_MEMORY * size,
            preload=(__name__, library),
        )
        try:
            return await _read(reader, function, argument)
        finally:
            await reader.close()

    try:
        with _place(_PROCESSES):
            return asyncio.run(call())
    except ReadRefusedError as error:
        raise DocumentParseError(library, error.reason) from error


def _given_up() -> bool:
    cancel = _GIVEN_UP.get()
    return cancel is not None and cancel.is_set()


@contextmanager
def _place(places: threading.Lock | threading.Semaphore) -> Generator[None]:
    """One of `places`, unless the file's job gives up before one is free."""
    while not places.acquire(timeout=1):
        if _given_up():
            raise ReaderUnavailableError("the file's job gave up before its turn")
    try:
        yield
    finally:
        places.release()


async def _read[A, R](reader: MarkupReader, function: Callable[[A], R], argument: A) -> R:
    """`function(argument)` in a child of `reader`, stopped if the file's job gives up."""
    reading = asyncio.create_task(reader.run(function, argument))
    while not (await asyncio.wait({reading}, timeout=1))[0]:
        if _given_up():
            await reader.stop()
    return await reading


def _sanitise(data: bytes) -> tuple[bytes, int]:
    from pypdf import PdfReader

    hardened = sanitise_pdf(data)
    return hardened, len(PdfReader(io.BytesIO(hardened)).pages)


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


def _text_layer(request: tuple[bytes, int, int, float]) -> tuple[str, ...]:
    import pypdfium2

    data, pages, characters, page_seconds = request
    texts: list[str] = []
    try:
        with (
            PDFIUM_LOCK,
            _page_by_page(page_seconds) as next_page,
            closing(pypdfium2.PdfDocument(data)) as document,
        ):
            for number in range(min(pages, len(document))):
                next_page()
                with closing(document[number]) as page, closing(page.get_textpage()) as text:
                    texts.append(text.get_text_range()[:characters])
    except pypdfium2.PdfiumError as error:
        raise DocumentParseError("pypdfium2", "the PDF could not be opened") from error
    return tuple(texts)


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
    "BOOK_MEMORY",
    "DOCLING_MEMORY_BYTES",
    "DOCLING_SECONDS",
    "FILE_SECONDS",
    "MEMORY_BYTES",
    "PAGE_SECONDS",
    "Apart",
    "DoclingProcess",
    "probe",
    "render",
    "sanitise",
    "stopped_by",
    "text_layer",
]
