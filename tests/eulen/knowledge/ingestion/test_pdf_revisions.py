"""A PDF cut off inside an incremental update is refused, not read as the older revision (§7.6).

An incremental update is appended after the previous `%%EOF`. A transfer that stopped part-way
through one leaves a file that still ends in the earlier, complete revision - which every reader,
`pypdf` included, opens at without an error or a warning, so what the update added is simply not
there. Reproduced on the pinned `pypdf`: an eight-page file cut inside its update is read as five
pages.

What is refused is the shape that cut leaves - the start of the update's own objects after the
last `%%EOF`, or a header cut short. Other bytes there are carried by files that read to their
last page, and are not. The boundary test cuts three kinds of update at **every** byte and says
exactly what is and is not seen.
"""

from __future__ import annotations

import io
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import FreeText

from eulen.knowledge.ingestion.hardening import SanitisationError, sanitise_pdf
from tests.eulen.knowledge.ingestion.conftest import born_digital_pdf

ORIGINAL_PAGES = 5
ADDED_PAGES = 3


def _pages(data: bytes) -> int:
    return len(PdfReader(io.BytesIO(data)).pages)


def _title(data: bytes) -> str | None:
    metadata = PdfReader(io.BytesIO(data)).metadata
    return str(metadata.title) if metadata and metadata.title else None


def _annotations(data: bytes) -> int:
    return len(PdfReader(io.BytesIO(data)).pages[0].get("/Annots") or [])


def _add_pages(writer: PdfWriter) -> None:
    for _ in range(ADDED_PAGES):
        writer.add_blank_page(612, 792)


def _retitle(writer: PdfWriter) -> None:
    writer.add_metadata({"/Title": "Edited title"})


def _annotate(writer: PdfWriter) -> None:
    writer.add_annotation(0, FreeText(text="A note the student added", rect=(50, 550, 200, 700)))


@dataclass(frozen=True)
class Update:
    """One kind of edit, and the one thing about a file that shows whether it was applied."""

    apply: Callable[[PdfWriter], None]
    observe: Callable[[bytes], object]


UPDATES = {
    "pages added": Update(_add_pages, _pages),
    "metadata changed": Update(_retitle, _title),
    "annotation added": Update(_annotate, _annotations),
}


@pytest.fixture(scope="module")
def original() -> bytes:
    return born_digital_pdf(["Page marker one", "Page marker two"], pages=ORIGINAL_PAGES)


def _updated(original: bytes, update: Update) -> tuple[bytes, int]:
    """`original` with `update` appended, and the offset at which the update proper begins.

    `pypdf` writes an incremental update to an in-memory stream as a complete copy of the
    original, with its own `%%EOF`, followed by the new objects - so the update proper starts after
    the second marker, and cutting before it would test the copy, not the update.
    """
    source = io.BytesIO(original)
    writer = PdfWriter(fileobj=source, incremental=True)
    update.apply(writer)
    writer.write(source)
    data = source.getvalue()
    end_of_copy = data.find(b"%%EOF", len(original)) + len(b"%%EOF")
    return data, end_of_copy + (1 if data[end_of_copy : end_of_copy + 1] == b"\n" else 0)


@pytest.fixture(scope="module")
def updated(original: bytes) -> bytes:
    return _updated(original, UPDATES["pages added"])[0]


def test_a_complete_incremental_update_is_sanitised_whole(original: bytes, updated: bytes) -> None:
    assert _pages(original) == ORIGINAL_PAGES
    assert _pages(updated) == ORIGINAL_PAGES + ADDED_PAGES
    assert _pages(sanitise_pdf(updated)) == ORIGINAL_PAGES + ADDED_PAGES


@pytest.mark.parametrize("kind", list(UPDATES))
def test_no_cut_through_an_update_is_accepted_while_the_update_is_missing(
    original: bytes, kind: str
) -> None:
    """**The whole boundary, byte by byte.** For every point at which the update can be cut, the
    result is refused, or it reads exactly as the complete file does, or it is the one cut that
    no file can show: the end of the previous revision.

    That last case is the honest limit. A file cut exactly where a revision ends is byte for byte
    a complete earlier revision, with nothing after its `%%EOF` to say a later one was begun.
    """
    update = UPDATES[kind]
    data, start = _updated(original, update)
    complete = update.observe(data)
    assert update.observe(data[:start]) != complete, "the update must change what is observed"

    accepted_but_short: list[int] = []
    refused_though_complete = 0
    for cut in range(start, len(data)):
        try:
            sanitise_pdf(data[:cut])
        except SanitisationError:
            if update.observe(data[:cut]) == complete:
                refused_though_complete += 1
            continue
        if update.observe(data[:cut]) != complete:
            accepted_but_short.append(cut - start)

    assert accepted_but_short == [0], (
        f"{kind}: cuts accepted although the update is missing, by offset into the update"
    )
    # The last few bytes of the final marker: `pypdf` recovers everything, and the file is
    # still refused because it is visibly cut. Bounded by the marker's own length.
    assert refused_though_complete <= len(b"%%EOF")


@pytest.mark.parametrize("kind", list(UPDATES))
def test_the_end_of_a_revision_is_a_clean_complete_file_the_check_cannot_tell_from_one(
    original: bytes, kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    """**Why the one accepted cut cannot be refused.** The file cut where the previous revision
    ends is a well-formed PDF: it ends in its own `%%EOF`, the reader opens it without a repair
    or a warning, and sanitising it keeps every page it has. Nothing in its bytes marks it as
    cut - which is the same thing as saying it is a file a student could simply have saved
    earlier. (What reaches this check has already passed the upload's declared size and digest,
    so the only such file left is one cut before the client hashed it.)"""
    update = UPDATES[kind]
    data, start = _updated(original, update)
    earlier = data[:start]

    with caplog.at_level(logging.WARNING, logger="pypdf"):
        kept = sanitise_pdf(earlier)

    assert [r for r in caplog.records if r.name.startswith("pypdf")] == []
    assert earlier.rstrip(b"\r\n").endswith(b"%%EOF")
    assert update.observe(kept) == update.observe(earlier)
    assert update.observe(earlier) != update.observe(data)


@pytest.mark.parametrize(
    ("tail", "refused"),
    [
        (b"1", True),
        (b"12 0", True),
        (b"\n12 0 o", True),
        (b"12 0 ob", True),
        (b"12 0 obj", True),
        (b"12 0 obj\n<< /Type /Page", True),
        (b"12 0 ox", False),
        (b"\r\n", False),
        (b"\x00" * 512, False),
        (b"served by a proxy", False),
        (b"PK\x03\x04" + b"x" * 100, False),
    ],
    ids=[
        "number",
        "number-and-generation",
        "header-without-b",
        "header-without-j",
        "header",
        "header-and-body",
        "not-a-header",
        "line-ending",
        "nul-padding",
        "text-banner",
        "zip-tail",
    ],
)
def test_what_follows_the_last_marker_decides_whether_the_file_is_cut(
    updated: bytes, tail: bytes, refused: bool
) -> None:
    """A header begun or complete is the shape of a cut; padding, a banner and a ZIP tail are
    carried by files that read to their last page."""
    if refused:
        with pytest.raises(SanitisationError, match="part-way through an update"):
            sanitise_pdf(updated + tail)
    else:
        assert _pages(sanitise_pdf(updated + tail)) == ORIGINAL_PAGES + ADDED_PAGES


def test_a_number_that_never_ends_after_the_last_marker_is_read_at_once(updated: bytes) -> None:
    started = time.thread_time()

    sanitise_pdf(updated + b"x" + b"1" * 50_000)

    assert time.thread_time() - started < 2


def test_bytes_after_the_last_marker_are_counted_in_the_log(
    updated: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    """The one trace of a tail that is let through."""
    with caplog.at_level(logging.INFO, logger="eulen.knowledge.ingestion.hardening"):
        sanitise_pdf(updated + b"\nserved by a proxy\n")

    [record] = [r for r in caplog.records if "after its last" in r.getMessage()]
    # White space is not counted: it is the one thing a conforming file may carry there.
    assert record.trailing_bytes == len(b"servedbyaproxy")  # type: ignore[attr-defined]


def test_a_file_with_no_marker_is_left_to_the_reader_to_judge(original: bytes) -> None:
    """There is no revision boundary to be after, so the check has nothing to say; the reader
    that follows decides, exactly as it did."""
    with pytest.raises(SanitisationError, match="could not be read"):
        sanitise_pdf(original.replace(b"%%EOF", b"%%EOX"))
