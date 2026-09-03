"""§7.6's magic-byte re-validation: the declared type is never trusted.

**The verification item this module holds is "magic-byte mismatch is rejected before
parsing"** (plan §9). Every case here is a real file of one type declared as another, and the
assertion is that the sniff refuses it — before any parser is chosen, which is what makes it
a control rather than a check.

The OOXML cases are the ones that make content sniffing real: DOCX, PPTX and XLSX all begin
`PK\\x03\\x04`, so a prefix cannot separate them and the declared type is exactly what §7.6
refuses to believe.
"""

from __future__ import annotations

import pytest

from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.ingestion.sniff import UnrecognisedUploadError, decode, sniff
from tests.eulen.knowledge.ingestion.conftest import (
    born_digital_pdf,
    docx,
    png,
    pptx,
    xlsx,
    zip_container,
)

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PNG = "image/png"
TEXT = "text/plain"
SOURCE = "text/x-source"


# ------------------------------------------------------------- the type is the bytes ---


def test_a_real_pdf_declared_as_a_pdf_is_accepted() -> None:
    sniffed = sniff(born_digital_pdf(["Cell structure."]), declared=PDF)

    assert sniffed.entry.mime == PDF
    assert sniffed.entry.route is IngestionRoute.PAGED


def test_a_png_declared_as_a_pdf_is_refused() -> None:
    """The mismatch case, and the reason the check exists at all.

    A parser handed bytes it never agreed to open is §21.6's upload-safety failure; this is
    the one thing standing between the two.
    """
    with pytest.raises(UnrecognisedUploadError):
        sniff(png(), declared=PDF)


def test_a_pdf_declared_as_a_png_is_refused() -> None:
    """Symmetric, because the check is on agreement rather than on either side alone."""
    with pytest.raises(UnrecognisedUploadError):
        sniff(born_digital_pdf(["Anything."]), declared=PNG)


def test_a_type_no_row_accepts_is_refused_before_anything_reads_it() -> None:
    with pytest.raises(UnrecognisedUploadError):
        sniff(born_digital_pdf(["Anything."]), declared="application/zip")


def test_bytes_matching_no_accepted_type_are_refused() -> None:
    """A real ZIP that is not an OOXML document matches no row.

    Archives get **no category shortcut in either direction** (§7.6): a familiar container
    header is not an acceptance, and the OOXML rows are accepted as themselves rather than as
    ZIPs.
    """
    with pytest.raises(UnrecognisedUploadError):
        sniff(zip_container({"readme.txt": b"hello"}), declared=DOCX)


# --------------------------------------------------------------- the OOXML family ---


@pytest.mark.parametrize(
    ("build", "declared"),
    [
        (lambda: docx(["A paragraph."]), DOCX),
        (lambda: pptx([("Title", "Body")]), PPTX),
        (lambda: xlsx("Sheet", [["a", 1]]), XLSX),
    ],
    ids=["docx", "pptx", "xlsx"],
)
def test_each_ooxml_type_is_recognised_by_its_own_part_layout(build: object, declared: str) -> None:
    """Only a Word document carries `word/document.xml`.

    Three formats, one prefix — so the part layout is the only thing that can tell them
    apart, and it is what the sniffer reads.
    """
    assert sniff(build(), declared=declared).entry.mime == declared  # type: ignore[operator]


def test_a_docx_declared_as_a_pptx_is_refused() -> None:
    """The case a prefix check would wave through.

    Both files begin `PK\\x03\\x04`; a sniffer that stopped at the header would accept a Word
    document as a presentation and hand it to the slide route.
    """
    with pytest.raises(UnrecognisedUploadError):
        sniff(docx(["A paragraph."]), declared=PPTX)


def test_a_corrupt_zip_declared_as_a_docx_is_refused() -> None:
    """A truncated container is not a document, and the failure is a refusal not a crash."""
    with pytest.raises(UnrecognisedUploadError):
        sniff(docx(["A paragraph."])[:200], declared=DOCX)


# ------------------------------------------------------------------- the text family ---


def test_text_is_accepted_and_decoded_once() -> None:
    """The decode is carried out of the sniff because it has already been paid for.

    Repeating it in the parser would decode a 25 MB file twice for one answer.
    """
    sniffed = sniff(b"Alpha.\n\nBeta.", declared=TEXT)

    assert sniffed.text == "Alpha.\n\nBeta."


def test_arabic_text_survives_the_decode() -> None:
    """§22.1 makes the two languages equal, and a sniffer that only proved ASCII would be a
    sniffer that rejected half the corpus."""
    body = "الميتوكوندريا هي موقع الفسفرة التأكسدية."
    assert sniff(body.encode("utf-8"), declared=TEXT).text == body


def test_a_source_file_is_accepted_as_source_rather_than_as_plain_text() -> None:
    """The text family is resolved against the declaration, which routes and grants nothing.

    Every text row carries the same sniff, the same mitigations and the same cap, so
    believing the client's hint about which of them it is costs nothing — and refusing it
    would mean a `.py` file reported as `text/plain`.
    """
    assert sniff(b"def cell():\n    return 1\n", declared=SOURCE).entry.mime == SOURCE


def test_binary_bytes_declared_as_text_are_refused() -> None:
    """The one check a headerless format admits, and it is the one that protects the reader.

    A file dense with NULs is not prose, and passing it to something that will treat it as
    prose is what the check exists to stop.
    """
    with pytest.raises(UnrecognisedUploadError):
        sniff(bytes(range(256)) * 40, declared=TEXT)


def test_a_lone_nul_byte_disqualifies_a_text_file() -> None:
    """A NUL is the marker of a binary file smuggled past a reader that stops at the first
    one."""
    assert decode(b"Perfectly ordinary prose\x00with a surprise") is None


def test_a_stray_control_character_does_not_disqualify_a_real_text_file() -> None:
    """A legacy export carrying one `\\x1a` is still a student's lecture notes.

    Refusing it would be the wrong trade, and the ratio is what keeps that judgement from
    becoming "anything decodes".
    """
    body = ("A long and entirely ordinary paragraph of lecture notes. " * 20) + "\x1a"
    assert decode(body.encode()) is not None


def test_an_empty_file_decodes_as_text() -> None:
    """Empty is an accepted type with no content, which the pipeline reports as such.

    Calling it binary here would report the wrong reason for the right refusal.
    """
    assert decode(b"") == ""


def test_utf_sixteen_is_decoded() -> None:
    """What a Windows editor writes. Three encodings, and no permissive fallback: latin-1
    decodes every byte sequence, which would turn this check into one that always passes."""
    assert decode("Mitochondria.".encode("utf-16")) == "Mitochondria."
