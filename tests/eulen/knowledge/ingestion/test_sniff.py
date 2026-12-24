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

import struct

import pytest

from eulen.knowledge.ingestion import hardening
from eulen.knowledge.ingestion.parsers import DocumentParseError
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.ingestion.sniff import UnrecognisedUploadError, decode, sniff
from eulen.knowledge.ingestion.transcribe import recording_seconds
from tests.eulen.knowledge.ingestion.conftest import (
    born_digital_pdf,
    docx,
    png,
    pptx,
    xlsx,
    zip_container,
)
from tests.eulen.knowledge.ingestion.samples import m4a, mp3, wav

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PNG = "image/png"
M4A = "audio/mp4"
MP3 = "audio/mpeg"
TEXT = "text/plain"
SOURCE = "text/x-source"


# ------------------------------------------------------------- the type is the bytes ---


def test_a_real_pdf_declared_as_a_pdf_is_accepted() -> None:
    entry = sniff(born_digital_pdf(["Cell structure."]), declared=PDF)

    assert entry.mime == PDF
    assert entry.route is IngestionRoute.PAGED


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
    assert sniff(build(), declared=declared).mime == declared  # type: ignore[operator]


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


# --------------------------------------------------------------------- the recordings ---


@pytest.mark.parametrize("brand", [b"mp42", b"isom", b"3gp5"])
def test_a_recording_with_a_general_brand_is_told_by_its_tracks(brand: bytes) -> None:
    """Only Apple's recorder writes `M4A `; the brands others write are a video's as well."""
    recording = m4a(brand=brand)

    assert sniff(recording, declared=M4A).mime == M4A
    assert recording_seconds(recording) == 2


@pytest.mark.parametrize(
    "data",
    [
        m4a(brand=b"isom", tracks=(b"soun", b"vide")),
        m4a(brand=b"isom", tracks=()),
        m4a(brand=b"isom")[:60],
        m4a(brand=b"isom")[:28] + b"\x00\x00\xff\xffmoov" * 5_000,
    ],
    ids=["video", "no-track", "cut-short", "nested-without-end"],
)
def test_an_mp4_that_is_not_proven_a_recording_is_refused(data: bytes) -> None:
    with pytest.raises(UnrecognisedUploadError):
        sniff(data, declared=M4A)


@pytest.mark.parametrize(
    ("header", "size"),
    [
        (b"\xff\xfb\x90", 417),
        (b"\xff\xfa\x90", 417),
        (b"\xff\xf3\x80", 208),
        (b"\xff\xf2\x80", 208),
        (b"\xff\xe3\x80", 417),
        (b"\xff\xe2\x80", 417),
    ],
    ids=lambda value: value.hex() if isinstance(value, bytes) else "",
)
def test_every_mp3_header_is_accepted_and_measured(header: bytes, size: int) -> None:
    """MPEG 1, 2 and 2.5, each without a checksum and with one."""
    recording = mp3(header=header, size=size)

    assert sniff(recording, declared=MP3).mime == MP3
    assert recording_seconds(recording) >= 1


def test_the_tag_of_a_recording_is_never_read() -> None:
    """Reading one takes time that grows with the square of its entries: hours, for a small file
    built for it. A tag of a version nobody reads stands for any of them."""
    tag = b"ID3\x09\x00\x00\x00\x00\x00\x10" + bytes(16)
    body = wav(2.0)[8:] + b"id3 " + struct.pack("<I", len(tag)) + tag

    assert recording_seconds(tag + mp3()) == 2
    assert recording_seconds(b"RIFF" + struct.pack("<I", len(body)) + body) == 2


def test_a_recording_in_more_parts_than_any_real_one_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its reader makes an object of each, so eight bytes of the file become hundreds."""
    monkeypatch.setattr(hardening, "RECORDING_MAXIMUM_READS", 1_000)
    parts = struct.pack(">I4s", 8, b"free") * 1_000

    with pytest.raises(DocumentParseError):
        recording_seconds(m4a() + parts)
    with pytest.raises(UnrecognisedUploadError):
        sniff(m4a(brand=b"isom") + parts, declared=M4A)


# ------------------------------------------------------------------- the text family ---


def test_arabic_text_survives_the_decode() -> None:
    """§22.1 makes the two languages equal, and a sniffer that only proved ASCII would be a
    sniffer that rejected half the corpus."""
    body = "الميتوكوندريا هي موقع الفسفرة التأكسدية."
    assert sniff(body.encode(), declared=TEXT).mime == TEXT
    assert decode(body.encode()) == body


def test_a_source_file_is_accepted_as_source_rather_than_as_plain_text() -> None:
    """The text family is resolved against the declaration, which routes and grants nothing.

    Every text row carries the same sniff, the same mitigations and the same cap, so
    believing the client's hint about which of them it is costs nothing — and refusing it
    would mean a `.py` file reported as `text/plain`.
    """
    assert sniff(b"def cell():\n    return 1\n", declared=SOURCE).mime == SOURCE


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


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16"])
def test_a_byte_order_mark_is_read_and_never_kept(encoding: str) -> None:
    """What a Windows editor writes. No permissive fallback: latin-1 decodes every byte
    sequence, which would turn this check into one that always passes."""
    assert decode("Mitochondria.".encode(encoding)) == "Mitochondria."


@pytest.mark.parametrize("length", [97, 98])
def test_text_in_an_old_windows_encoding_is_refused(length: int) -> None:
    """Half of these byte counts also read as UTF-16, as Chinese characters nobody wrote."""
    assert decode(("café résumé " * 10).encode("cp1252")[:length]) is None
