"""The structures the first sanitiser left behind, and the container bounds it never had
(§7.6, §21.6).

The first build removed the name trees, `/OpenAction`, `/AA`, `/AcroForm` and annotation
actions, and its own docstring promised "embedded files and JavaScript removed". Two things hung
off places it did not look — a `/FileAttachment` annotation's file, and a bookmark's action —
and it refused every encrypted PDF including the owner-password-only ones that open in any
viewer. These tests hold the corrected behaviour on real files, asserting on the bytes where
"a viewer will not run it" and "it is not there" are different guarantees.

The container tests shrink the module's bounds with `monkeypatch` rather than building a
gigabyte: the bounds are numbers, and what is under test is that they are applied to the
central directory without inflating anything.
"""

from __future__ import annotations

import io
import json
import time
import warnings
import zipfile
from typing import Any

import pytest
from pypdf import PdfReader, PdfWriter, get_configuration
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    NameObject,
    NullObject,
    NumberObject,
    PdfObject,
    StreamObject,
    TextStringObject,
)

from eulen.knowledge.ingestion import hardening
from eulen.knowledge.ingestion.hardening import (
    SanitisationError,
    check_archive,
    sanitise_pdf,
    strip_notebook_outputs,
)

PAYLOAD = b"EMBEDDED_PAYLOAD_MARKER_9f3a"


def _written(writer: PdfWriter) -> bytes:
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _pdf_with_file_attachment_annotation() -> bytes:
    """A page whose embedded file hangs off a `/FileAttachment` annotation — not the name tree
    the first sanitiser knew about, and what a viewer shows as a paperclip."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    stream = StreamObject()
    stream._data = PAYLOAD
    stream[NameObject("/Type")] = NameObject("/EmbeddedFile")
    specification = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Filespec"),
            NameObject("/F"): TextStringObject("payload.bin"),
            NameObject("/EF"): DictionaryObject({NameObject("/F"): writer._add_object(stream)}),
        }
    )
    annotation = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/FileAttachment"),
            NameObject("/Rect"): ArrayObject([NumberObject(0)] * 4),
            NameObject("/FS"): writer._add_object(specification),
        }
    )
    page[NameObject("/Annots")] = ArrayObject([writer._add_object(annotation)])
    return _written(writer)


def _pdf_with_outline_action() -> bytes:
    """A bookmark whose action runs script when clicked."""
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    item = DictionaryObject(
        {
            NameObject("/Title"): TextStringObject("chapter"),
            NameObject("/A"): DictionaryObject(
                {
                    NameObject("/S"): NameObject("/JavaScript"),
                    NameObject("/JS"): TextStringObject("app.alert(1)"),
                }
            ),
        }
    )
    reference = writer._add_object(item)
    outlines = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Outlines"),
            NameObject("/First"): reference,
            NameObject("/Last"): reference,
            NameObject("/Count"): NumberObject(1),
        }
    )
    item[NameObject("/Parent")] = writer._add_object(outlines)
    writer._root_object[NameObject("/Outlines")] = item[NameObject("/Parent")]
    return _written(writer)


def _outline_action_types(data: bytes) -> list[str]:
    root: Any = PdfReader(io.BytesIO(data)).trailer["/Root"]
    outlines = root.get("/Outlines")
    found: list[str] = []
    item = outlines.get_object().get("/First") if outlines is not None else None
    while item is not None:
        body = item.get_object()
        action = body.get("/A")
        if action is not None:
            found.append(str(action.get_object().get("/S")))
        item = body.get("/Next")
    return found


def test_an_embedded_file_on_an_annotation_does_not_survive() -> None:
    """The first sanitiser removed the name tree and left the paperclip."""
    raw = _pdf_with_file_attachment_annotation()
    assert PAYLOAD in raw

    assert PAYLOAD not in sanitise_pdf(raw)


def test_the_embedded_file_goes_even_when_the_targeted_pass_does_not_know_the_annotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The walk is the guarantee and the removal list is the means.

    With the annotation kinds emptied, nothing names a `/FileAttachment` — and the payload
    still cannot reach a parser, because the walk asks what a dictionary *is* (it holds
    `/EF`), not where it hangs.
    """
    monkeypatch.setattr(hardening, "_REMOVED_ANNOTATION_SUBTYPES", frozenset())

    assert PAYLOAD not in sanitise_pdf(_pdf_with_file_attachment_annotation())


def test_an_outline_action_is_removed_and_the_bookmark_kept() -> None:
    raw = _pdf_with_outline_action()
    assert _outline_action_types(raw) == ["/JavaScript"]

    cleaned = sanitise_pdf(raw)

    assert _outline_action_types(cleaned) == []
    root: Any = PdfReader(io.BytesIO(cleaned)).trailer["/Root"]
    assert "/Outlines" in root


def test_a_file_the_verification_walk_still_finds_something_in_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail closed: if the repairing pass leaves active content behind, the file is not
    parsed."""
    original = hardening._neutralise

    def repair_nothing(root: object, *, repair: bool) -> int:
        return original(root, repair=False)

    # Nothing removes the annotation, and the repairing walk is disabled: the file still holds
    # an embedded-file reference, which only the verifying walk can now see.
    monkeypatch.setattr(hardening, "_REMOVED_ANNOTATION_SUBTYPES", frozenset())
    monkeypatch.setattr(hardening, "_neutralise", repair_nothing)

    with pytest.raises(SanitisationError, match="remained"):
        sanitise_pdf(_pdf_with_file_attachment_annotation())


def _pdf_whose_font_maps(characters: bytes, *, font: str = "/F1") -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    written = StreamObject()
    written._data = characters
    named = DictionaryObject({NameObject("/ToUnicode"): writer._add_object(written)})
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject(font): named})}
    )
    return _written(writer)


@pytest.mark.parametrize(
    ("listed", "kept"),
    [
        (b"<0026> <0043>\n<0048> <0065> endbfchar", True),
        (b"<0026><0043><0048><00660069>\r<0049>/i endbfchar", True),
        (b"<0026> /beginbfchar <0048> /xbeginbfchar endbfchar", True),
        (b"  endbfchar 1 beginbfchar <0026> <0043> endbfchar", True),
        (b"<0026>\0<0043> <0048>/f.alt endbfchar100 beginbfchar endbfchar", True),
        (b"<0026> <0043> <0048>", True),
        (b"<0026> <0043> <0048> endbfchar", False),
        (b"<0026> or <0043> <0048> <0065> endbfchar", False),
        (b"<0026> <0043> <0048> <00x5> endbfchar", False),
        (b"<0026> <0043> endbfchar 1 beginbfchar <0048> endbfchar", False),
        (b"<0026> <0043> endbfcharbeginbfchar <0048> endbfchar", False),
        (b"<0026> <0043> endbfchar-x <0048> endbfchar", False),
        (b"<0026> <0043> endbfchar.x <0048> endbfchar", False),
        (b"<0026> <0043> endbfchar <0048> endbfchar", False),
        (b"<0026> <0043> endbfchar % 1 beginbfchar\n<0048> endbfchar", False),
        (b"<0026> <0043> endbfchar ID % EI 1 beginbfchar\n<0048> endbfchar", False),
    ],
)
def test_a_map_to_unicode_that_lists_half_a_pair_is_removed(listed: bytes, kept: bool) -> None:
    """`docling-parse` runs past the end of such a list, and the worker's process ends with it. A
    list with no end it reads without harm. Where a word or a comment ends is the reader's to say,
    so a map it might divide otherwise is removed too."""
    raw = _pdf_whose_font_maps(b"begincmap 2 beginbfchar " + listed + b" endcmap")

    assert (b"beginbfchar" in sanitise_pdf(raw)) is kept


def test_a_font_is_checked_under_any_name() -> None:
    raw = _pdf_whose_font_maps(b"1 beginbfchar <0026> endbfchar", font="/P")

    assert b"beginbfchar" not in sanitise_pdf(raw)


def test_a_map_to_unicode_is_read_once_through() -> None:
    """A map that begins a list on every line and ends none was read to its end from each: one of a
    megabyte took a quarter of an hour, and nothing else in the process ran meanwhile."""
    lists = b"beginbfchar\n" * 80_000
    started = time.process_time()

    cleaned = sanitise_pdf(_pdf_whose_font_maps(lists))

    assert time.process_time() - started < 5
    assert lists in cleaned


def test_a_map_to_unicode_larger_than_any_font_has_is_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hardening, "MAXIMUM_MAP_BYTES", 40)

    for size, kept in ((40, True), (41, False)):
        written = b"1 beginbfchar <0026> <0043> endbfchar".ljust(size)
        assert (b"beginbfchar" in sanitise_pdf(_pdf_whose_font_maps(written))) is kept


@pytest.mark.parametrize("names", [NullObject(), NumberObject(4)])
def test_a_pdf_whose_name_tree_is_not_one_is_read_as_the_file_it_is(names: PdfObject) -> None:
    """A viewer opens it: a null entry is an absent one (ISO 32000-1 §7.3.9)."""
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.root_object[NameObject("/Names")] = names

    assert len(PdfReader(io.BytesIO(sanitise_pdf(_written(writer)))).pages) == 1


def _encrypted(*, user_password: str) -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.encrypt(user_password=user_password, owner_password="owner-secret", algorithm="AES-256")
    return _written(writer)


def test_a_pdf_with_only_an_owner_password_is_sanitised() -> None:
    """It opens in every viewer with no prompt — an empty *user* password — and is how a large
    share of lecture notes and publisher PDFs are distributed."""
    cleaned = sanitise_pdf(_encrypted(user_password=""))

    assert not PdfReader(io.BytesIO(cleaned)).is_encrypted
    assert len(PdfReader(io.BytesIO(cleaned)).pages) == 1


def test_a_pdf_that_needs_a_password_to_open_is_refused_without_a_guess() -> None:
    with pytest.raises(SanitisationError, match="password"):
        sanitise_pdf(_encrypted(user_password="needs-a-real-password"))


def test_a_pdf_with_more_pages_than_any_document_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hardening, "MAXIMUM_PDF_PAGES", 2)
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(width=100, height=100)

    with pytest.raises(SanitisationError, match="pages"):
        sanitise_pdf(_written(writer))


def _pdf_with_page_tree_depth(depth: int) -> bytes:
    """One blank page under `depth` nested `/Pages` nodes, written by hand: `PdfWriter`
    flattens a page tree, and the nesting is the point."""
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>"]
    for level in range(depth):
        parent = b"" if level == 0 else b" /Parent %d 0 R" % (level + 1)
        objects.append(b"<< /Type /Pages /Kids [%d 0 R] /Count 1%s >>" % (level + 3, parent))
    objects.append(b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 200 200] >>" % (depth + 1))
    body = bytearray(b"%PDF-1.7\n")
    offsets = []
    for number, content in enumerate(objects, start=1):
        offsets.append(len(body))
        body += b"%d 0 obj\n%s\nendobj\n" % (number, content)
    xref = len(body)
    body += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    body += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    body += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(body)


def test_a_pdf_past_one_of_pypdfs_own_bounds_is_refused_rather_than_escaping() -> None:
    """`pypdf` bounds the work a file can ask of it and raises `LimitReachedError`, which is
    not a `PdfReadError`. Escaping the sanitiser, it was a defect to the upload job: retried on
    the same file, then recorded as `interrupted` rather than `not_sanitisable`."""
    deepest = get_configuration().page_tree_maximum_depth
    assert len(PdfReader(io.BytesIO(sanitise_pdf(_pdf_with_page_tree_depth(deepest)))).pages) == 1

    with pytest.raises(SanitisationError, match="LimitReachedError"):
        sanitise_pdf(_pdf_with_page_tree_depth(deepest + 1))


# ------------------------------------------------------------------- the containers ---


def _zip(members: list[tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # duplicate names are the point of one case
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, content in members:
                archive.writestr(name, content)
    return buffer.getvalue()


def test_an_ordinary_container_passes() -> None:
    check_archive(_zip([("word/document.xml", b"<w/>"), ("[Content_Types].xml", b"<t/>")]))


def test_a_container_with_too_many_parts_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hardening, "ARCHIVE_MAXIMUM_MEMBERS", 2)

    with pytest.raises(SanitisationError, match="parts"):
        check_archive(_zip([(f"p{index}.xml", b"x") for index in range(3)]))


def test_a_container_that_names_one_part_twice_is_refused() -> None:
    """Two readers that disagree about which `word/document.xml` is real are a differential,
    and the sniffer saw one while the parser would read the other."""
    with pytest.raises(SanitisationError, match="twice"):
        check_archive(_zip([("word/document.xml", b"<a/>"), ("word/document.xml", b"<b/>")]))


@pytest.mark.parametrize("name", ["../evil.xml", "/etc/passwd", "a/../../b"])
def test_a_part_named_outside_the_container_is_refused(name: str) -> None:
    with pytest.raises(SanitisationError, match="outside"):
        check_archive(_zip([(name, b"x")]))


def test_a_container_that_expands_past_the_bound_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bound is on the declared uncompressed size, read from the directory with nothing
    inflated."""
    monkeypatch.setattr(hardening, "ARCHIVE_MAXIMUM_UNCOMPRESSED_BYTES", 100)

    with pytest.raises(SanitisationError, match="expands"):
        check_archive(_zip([("a.xml", b"a" * 80), ("b.xml", b"b" * 80)]))


def test_a_single_part_larger_than_any_document_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hardening, "ARCHIVE_MAXIMUM_MEMBER_BYTES", 50)

    with pytest.raises(SanitisationError, match="larger"):
        check_archive(_zip([("a.xml", b"a" * 80)]))


def test_a_part_compressed_a_thousandfold_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shape of a bomb: megabytes that deflate to kilobytes."""
    monkeypatch.setattr(hardening, "ARCHIVE_SUSPICIOUS_RATIO_FLOOR_BYTES", 1024)

    with pytest.raises(SanitisationError, match="compressed"):
        check_archive(_zip([("a.xml", b"\x00" * 4_000_000)]))


def test_bytes_that_are_not_a_container_are_refused() -> None:
    with pytest.raises(SanitisationError, match="container"):
        check_archive(b"PK\x03\x04 definitely not a zip")


def test_a_notebook_reads_only_each_cells_source() -> None:
    """An allow-list: a key the model has no use for — outputs, attachments, metadata — cannot
    reach it by being a key nobody thought to strip."""
    stripped = strip_notebook_outputs(
        json.dumps(
            {
                "cells": [
                    {
                        "cell_type": "markdown",
                        "source": "![x](attachment:a.png)",
                        "attachments": {"a.png": {"image/png": "QkFTRTY0"}},
                        "future_key_with_payload": "SECRET_BLOB",
                    }
                ]
            }
        )
    )

    assert stripped == "![x](attachment:a.png)"
