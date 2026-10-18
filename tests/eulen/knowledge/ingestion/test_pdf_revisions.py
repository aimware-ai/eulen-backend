"""A PDF cut off inside an incremental update is refused, not read as the older revision (§7.6).

An incremental update is appended after the previous `%%EOF`. A transfer that stopped part-way
through one leaves a file that still ends in the earlier, complete revision — which every reader,
`pypdf` included, opens at without an error or a warning, so the pages the update added are
simply not there. Reproduced on the pinned `pypdf`: an eight-page file cut inside its update is
read as five pages.

What is refused is the shape that cut leaves — the start of the update's own objects after the
last `%%EOF`. Other bytes there are carried by files that read to their last page, and are not.
"""

from __future__ import annotations

import io
import logging

import pytest
from pypdf import PdfReader, PdfWriter

from eulen.knowledge.ingestion.hardening import SanitisationError, sanitise_pdf
from tests.eulen.knowledge.ingestion.conftest import born_digital_pdf

ORIGINAL_PAGES = 5
ADDED_PAGES = 3


def _pages(data: bytes) -> int:
    return len(PdfReader(io.BytesIO(data)).pages)


@pytest.fixture(scope="module")
def original() -> bytes:
    return born_digital_pdf(["Page marker one", "Page marker two"], pages=ORIGINAL_PAGES)


@pytest.fixture(scope="module")
def updated(original: bytes) -> bytes:
    """The original with three pages added by an incremental update — two `%%EOF` markers."""
    source = io.BytesIO(original)
    writer = PdfWriter(fileobj=source, incremental=True)
    for _ in range(ADDED_PAGES):
        writer.add_blank_page(612, 792)
    writer.write(source)
    return source.getvalue()


def test_the_fixture_is_a_two_revision_file(original: bytes, updated: bytes) -> None:
    assert _pages(original) == ORIGINAL_PAGES
    assert _pages(updated) == ORIGINAL_PAGES + ADDED_PAGES
    assert updated.count(b"%%EOF") > original.count(b"%%EOF")


def test_a_complete_incremental_update_is_sanitised_whole(updated: bytes) -> None:
    assert _pages(sanitise_pdf(updated)) == ORIGINAL_PAGES + ADDED_PAGES


@pytest.mark.parametrize("percent", [1, 10, 25, 50, 75, 90, 99])
def test_a_file_cut_inside_its_update_is_refused(
    original: bytes, updated: bytes, percent: int
) -> None:
    """Without the check, every one of these is read as the five-page original with no error:
    the pages the update added are gone and nothing says so."""
    cut = updated[: len(original) + (len(updated) - len(original)) * percent // 100]
    assert _pages(cut) == ORIGINAL_PAGES  # the silent failure this guards against

    with pytest.raises(SanitisationError, match="part-way through an update"):
        sanitise_pdf(cut)


@pytest.mark.parametrize(
    "tail",
    [
        b"\x00" * 512,
        b"\r\n",
        b"\n\nserved by a proxy that appends a banner\n",
        b"PK\x03\x04" + b"x" * 100,
        bytes(range(1, 200)),
    ],
    ids=["nul-padding", "line-ending", "text-banner", "zip-tail", "binary-noise"],
)
def test_other_bytes_after_the_last_marker_do_not_cost_a_complete_file(
    updated: bytes, tail: bytes
) -> None:
    """Each of these is read to the last page, so refusing it would turn away a whole document
    for carrying something after it."""
    assert _pages(updated + tail) == ORIGINAL_PAGES + ADDED_PAGES

    assert _pages(sanitise_pdf(updated + tail)) == ORIGINAL_PAGES + ADDED_PAGES


def test_bytes_after_the_last_marker_are_counted_in_the_log(
    updated: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    """The one trace of a cut that fell before the update's first complete object."""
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
