"""Real files for the ingestion tests to read (§7.6, §10.3, §29.3).

**Everything here is a genuine file of its declared type**, built by the library that writes
that type or assembled byte by byte to the specification. §29.3 exercises a dependency against
real input rather than a stub, and an ingestion pipeline tested against fabricated "PDF-like"
bytes would be tested against the fabrication: the whole point of magic-byte re-validation,
structural sanitisation and a born-digital branch is what they do to real containers.

The PDFs are hand-assembled rather than produced by a writer library, and that is deliberate
for two of them. A born-digital page needs a real text layer at known coordinates so the
coordinate assertions have something exact to compare against; a page carrying `/OpenAction`,
`/AA`, `/Names /JavaScript` and an embedded file needs those structures present, and no
library will put them there on request.
"""

from __future__ import annotations

import io
import json
import os
import re
import struct
import sys
import time
import zipfile
import zlib
from collections.abc import Sequence
from importlib.util import find_spec
from pathlib import Path
from typing import Final

import pytest

PAGE_WIDTH = 612.0
PAGE_HEIGHT = 792.0
"""US Letter, in PDF points — the page every built PDF here declares."""

FIRST_LINE_BASELINE = 720.0
LINE_LEADING = 18.0
FONT_SIZE = 14.0
LEFT_MARGIN = 72.0
"""The text layout the built PDFs use, so a coordinate assertion has known numbers."""


def _assemble(objects: list[bytes]) -> bytes:
    """A minimal but valid PDF file from a list of object bodies, with a real xref table."""
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n".encode()
        + b"%%EOF\n"
    )
    return bytes(out)


def _content_stream(lines: list[str]) -> bytes:
    body = [
        "BT",
        f"/F1 {FONT_SIZE:g} Tf",
        f"{LEFT_MARGIN:g} {FIRST_LINE_BASELINE:g} Td",
        f"{LINE_LEADING:g} TL",
    ]
    for line in lines:
        escaped = line.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
        body.extend([f"({escaped}) Tj", "T*"])
    body.append("ET")
    return "\n".join(body).encode("ascii")


def born_digital_pdf(lines: list[str], *, rotate: int = 0, pages: int = 1) -> bytes:
    """A PDF whose pages carry a real Helvetica text layer.

    The born-digital case: §10.3.2's branch must route this away from OCR entirely, and
    `test_pipeline.py` asserts it by instrumentation rather than by inspection.
    """
    content = _content_stream(lines)
    kids = " ".join(f"{3 + index * 2} 0 R" for index in range(pages))
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {pages} >>".encode(),
    ]
    for _ in range(pages):
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Rotate "
            + str(rotate).encode()
            + b" /Resources << /Font << /F1 "
            + str(2 + pages * 2 + 1).encode()
            + b" 0 R >> >> /Contents "
            + str(objects.__len__() + 2).encode()
            + b" 0 R >>"
        )
        objects.append(
            b"<< /Length "
            + str(len(content)).encode()
            + b" >>\nstream\n"
            + content
            + b"\nendstream"
        )
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    return _assemble(objects)


def drawn_pdf(
    content: bytes, drawing: bytes = b"<< >>", *, text: Sequence[str] = (), width: int = 612
) -> bytes:
    """A page of `text` that then draws `content`, in which `/X` is `drawing`, object 5."""
    written = _content_stream(list(text)) + b"\n" + content
    return _assemble(
        [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 6 0 R >> /XObject << /X 5 0 R >> >> >>" % width,
            b"<< /Length %d >>\nstream\n%s\nendstream" % (len(written), written),
            drawing,
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        ]
    )


def endless_drawing_pdf() -> bytes:
    """A drawing that contains itself. `docling-parse` follows it until its process ends."""
    return drawn_pdf(
        b"/X Do",
        b"<< /Type /XObject /Subtype /Form /BBox [0 0 612 792] /Length 5 "
        b"/Resources << /XObject << /X 5 0 R >> >> >>\nstream\n/X Do\nendstream",
    )


def crowded_pdf(*, text: Sequence[str] = (), width: int = 612) -> bytes:
    """A page that draws one picture twenty thousand times over. It is read in a third of a second,
    and drawing it takes PDFium 76 seconds and `docling-parse` 39 (measured 2026-12-24)."""
    return drawn_pdf(
        b"q 490 0 0 792 0 0 cm /X Do Q\n" * 20_000,
        b"<< /Type /XObject /Subtype /Image /Width 2 /Height 1 /ColorSpace /DeviceGray "
        b"/BitsPerComponent 8 /Length 2 >>\nstream\n\x40\x80\nendstream",
        text=text,
        width=width,
    )


def embedded_cmap_pdf(lines: list[str]) -> bytes:
    """A page whose text layer is present and decodes to nothing readable.

    The font is a Type0 whose `/Encoding` is an **embedded CMap stream** and which carries **no
    `/ToUnicode`**, so the codes in the content stream are glyph ids and nothing in the file
    maps them back to characters. pdfminer resolves only predefined CMap names and decodes not
    one character; PDFium and `docling-parse` hand back the raw codes, which are control
    characters rather than text.

    **That is §10.3.3 gate 1's actual shape** — a text layer that exists and is worthless — and
    the fixture exists so the branch is pinned to route it to OCR however the measurement is
    taken. Measured on real files: the fixture yields 290 characters of which 6 are printable.
    The font is built by `fontTools`, a box per glyph with a real `cmap`, so the fixture needs
    no font file from the machine it runs on.
    """
    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.ttGlyphPen import TTGlyphPen

    characters = sorted(set("".join(lines)))
    names = [".notdef", *(f"u{ord(character):04X}" for character in characters)]

    def box() -> object:
        pen = TTGlyphPen(None)
        pen.moveTo((50, 0))
        pen.lineTo((50, 700))
        pen.lineTo((450, 700))
        pen.lineTo((450, 0))
        pen.closePath()
        return pen.glyph()

    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder(names)
    builder.setupCharacterMap({ord(c): f"u{ord(c):04X}" for c in characters})
    builder.setupGlyf({name: box() for name in names})
    builder.setupHorizontalMetrics(dict.fromkeys(names, (500, 50)))
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({"familyName": "EulenCMap", "styleName": "Regular"})
    builder.setupOS2(sTypoAscender=800, usWinAscent=800, usWinDescent=200)
    builder.setupPost()
    program = io.BytesIO()
    builder.save(program)
    font = program.getvalue()

    glyph = {character: names.index(f"u{ord(character):04X}") for character in characters}
    body = ["BT", f"/F1 {FONT_SIZE:g} Tf", f"{LEFT_MARGIN:g} {FIRST_LINE_BASELINE:g} Td"]
    body.append(f"{LINE_LEADING:g} TL")
    for line in lines:
        body.extend([f"<{''.join(f'{glyph[c]:04X}' for c in line)}> Tj", "T*"])
    body.append("ET")
    content = "\n".join(body).encode("ascii")
    cmap = (
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> def "
        b"/CMapName /Eulen-Embedded-H def /CMapType 1 def "
        b"1 begincodespacerange <0000> <FFFF> endcodespacerange "
        b"1 begincidrange <0000> <FFFF> 0 endcidrange "
        b"endcmap CMapName currentdict /CMap defineresource pop end end"
    )

    def stream(dictionary: bytes, data: bytes) -> bytes:
        return (
            dictionary[:-2] + f" /Length {len(data)} >>\nstream\n".encode() + data + b"\nendstream"
        )

    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        stream(b"<< >>", content),
        # The Type0 font: an embedded CMap as its encoding, and no /ToUnicode.
        b"<< /Type /Font /Subtype /Type0 /BaseFont /EulenCMap /Encoding 6 0 R "
        b"/DescendantFonts [7 0 R] >>",
        stream(
            b"<< /Type /CMap /CMapName /Eulen-Embedded-H "
            b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> >>",
            cmap,
        ),
        b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /EulenCMap "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
        b"/FontDescriptor 8 0 R /CIDToGIDMap /Identity /DW 500 >>",
        b"<< /Type /FontDescriptor /FontName /EulenCMap /Flags 32 /FontBBox [0 -200 1000 800] "
        b"/ItalicAngle 0 /Ascent 800 /Descent -200 /CapHeight 700 /StemV 80 /FontFile2 9 0 R >>",
        stream(f"<< /Length1 {len(font)} >>".encode(), font),
    ]
    return _assemble(objects)


def identity_font_pdf(
    lines: list[str],
    *,
    to_unicode: bool,
    ordering: str = "Identity",
    in_form: bool = False,
    inline_font: bool = False,
) -> bytes:
    """A page set the way a subsetting producer sets it: an `Identity-H` Type0 font.

    **The shape of the silent failure.** Skia (Chrome's "Save as PDF"), and most producers that
    subset, write each character as a glyph id and say what the ids mean in `/ToUnicode`. The
    subset carries no `cmap` and no glyph names, so with that one object removed nothing in the
    file ties a code to a character — and the glyph ids of a Latin font fall on printable
    ASCII, so `docling-parse` answers `&HOO 6WUXFWXUH` rather than U+FFFD or control codes. A
    glyph id here is `ord(character) - 29`, which is how Arial numbers its Latin glyphs, so the
    wrong text is exactly the text a real file of this shape produces.

    `to_unicode` restores the object; `ordering` is the CIDSystemInfo ordering; `in_form` draws
    the text through a Form XObject, which carries its own resources; `inline_font` writes the
    font dictionary inside the resources instead of as an indirect object.
    """
    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.ttGlyphPen import TTGlyphPen

    offset = 29
    characters = sorted(set("".join(lines)))
    top = ord(characters[-1]) - offset
    names = [".notdef"] + [f"g{index}" for index in range(1, top + 1)]

    pen = TTGlyphPen(None)
    pen.moveTo((50, 0))
    pen.lineTo((50, 700))
    pen.lineTo((450, 700))
    pen.lineTo((450, 0))
    pen.closePath()
    box = pen.glyph()

    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder(names)
    builder.setupCharacterMap({})
    builder.setupGlyf(dict.fromkeys(names, box))
    builder.setupHorizontalMetrics(dict.fromkeys(names, (500, 50)))
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({"familyName": "EulenSubset", "styleName": "Regular"})
    builder.setupOS2(sTypoAscender=800, usWinAscent=800, usWinDescent=200)
    builder.setupPost(keepGlyphNames=False)
    program = io.BytesIO()
    builder.save(program)
    font = program.getvalue()

    def stream(dictionary: bytes, data: bytes) -> bytes:
        return (
            dictionary[:-2] + f" /Length {len(data)} >>\nstream\n".encode() + data + b"\nendstream"
        )

    drawing = ["BT", f"/F1 {FONT_SIZE:g} Tf", f"{LEFT_MARGIN:g} {FIRST_LINE_BASELINE:g} Td"]
    drawing.append(f"{LINE_LEADING:g} TL")
    for line in lines:
        drawing.extend([f"<{''.join(f'{ord(c) - offset:04X}' for c in line)}> Tj", "T*"])
    drawing.append("ET")
    text = "\n".join(drawing).encode("ascii")

    information = f"<< /Registry (Adobe) /Ordering ({ordering}) /Supplement 0 >>".encode()
    type0 = (
        b"<< /Type /Font /Subtype /Type0 /BaseFont /EulenSubset /Encoding /Identity-H "
        b"/DescendantFonts [7 0 R]" + (b" /ToUnicode 6 0 R" if to_unicode else b"") + b" >>"
    )
    resources_font = type0 if inline_font else b"5 0 R"
    font_resources = b"/Font << /F1 " + resources_font + b" >>"
    cmap = (
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def "
        b"/CMapName /EulenSubset-UCS def /CMapType 2 def "
        b"1 begincodespacerange <0000> <FFFF> endcodespacerange "
        + f"{len(characters)} beginbfchar\n".encode()
        + "\n".join(f"<{ord(c) - offset:04X}> <{ord(c):04X}>" for c in characters).encode()
        + b"\nendbfchar endcmap CMapName currentdict /CMap defineresource pop end end"
    )

    page_content = b"/Fm1 Do" if in_form else text
    page_resources = b"/XObject << /Fm1 9 0 R >>" if in_form else font_resources
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << "
        + page_resources
        + b" >> /Contents 4 0 R >>",
        stream(b"<< >>", page_content),
        type0,
        stream(b"<< >>", cmap),
        b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /EulenSubset /CIDSystemInfo "
        + information
        + b" /FontDescriptor 8 0 R /CIDToGIDMap /Identity /DW 500 >>",
        b"<< /Type /FontDescriptor /FontName /EulenSubset /Flags 4 /FontBBox [0 -200 1000 800] "
        b"/ItalicAngle 0 /Ascent 800 /Descent -200 /CapHeight 700 /StemV 80 /FontFile2 10 0 R >>",
        stream(
            b"<< /Type /XObject /Subtype /Form /BBox [0 0 612 792] /Resources << "
            + font_resources
            + b" >> >>",
            text,
        ),
        stream(f"<< /Length1 {len(font)} >>".encode(), font),
    ]
    return _assemble(objects)


def arabic_pdf(lines: list[str]) -> bytes:
    """`lines` as a page holds them: glyphs from left to right in the order they are printed, so
    the letters of a line run backwards and the digits of a number do not."""
    drawn = (re.sub(r"\d+", lambda number: number[0][::-1], line)[::-1] for line in lines)
    drawing = " ".join(f"<{line.encode('utf-16-be').hex()}> Tj T*" for line in drawn)
    cmap = (
        "/CIDInit /ProcSet findresource begin 12 dict begin begincmap /CMapName /Eulen-UCS def "
        "/CMapType 2 def 1 begincodespacerange <0000> <FFFF> endcodespacerange "
        "1 beginbfrange <0000> <FFFF> <0000> endbfrange endcmap end end"
    )

    def stream(data: str) -> bytes:
        return f"<< /Length {len(data)} >>\nstream\n{data}\nendstream".encode("ascii")

    return _assemble(
        [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
            stream(f"BT /F1 14 Tf 72 720 Td 18 TL {drawing} ET"),
            b"<< /Type /Font /Subtype /Type0 /BaseFont /EulenNaskh /Encoding /Identity-H "
            b"/ToUnicode 6 0 R /DescendantFonts [7 0 R] >>",
            stream(cmap),
            b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /EulenNaskh /CIDSystemInfo "
            b"<< /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
            b"/FontDescriptor 8 0 R /DW 500 >>",
            b"<< /Type /FontDescriptor /FontName /EulenNaskh /Flags 4 /FontBBox [0 -200 1000 800] "
            b"/ItalicAngle 0 /Ascent 800 /Descent -200 /CapHeight 700 /StemV 80 >>",
        ]
    )


HIDDEN_TEXT_LINES: dict[str, str] = {
    "visible": "The visible sentence about the mitochondrion.",
    "white": "The white sentence about the chloroplast.",
    "invisible": "The invisible sentence about the ribosome.",
    "tiny": "The tiny sentence about the lysosome.",
    "layer": "The hidden layer sentence about the nucleus.",
    "covered": "The covered sentence about the golgi body.",
}
"""What `hidden_text_pdf` draws, by the way each line is hidden."""


def hidden_text_pdf() -> bytes:
    """A page whose text layer carries every kind of text a reader does not see (§32.85).

    One visible line and five others: white on white, text render mode 3 (invisible — how a
    scanner's OCR layer is written), a one-point font, a line in an optional-content group that
    the document switches off, and a line under a black rectangle. All of it is real text in
    the layer, which is the point: this is what a PDF can carry that a viewer does not show.
    """
    lines = HIDDEN_TEXT_LINES
    content = "\n".join(
        [
            f"BT /F1 14 Tf 72 720 Td ({lines['visible']}) Tj ET",
            f"q 1 1 1 rg BT /F1 14 Tf 72 690 Td ({lines['white']}) Tj ET Q",
            f"BT /F1 14 Tf 3 Tr 72 660 Td ({lines['invisible']}) Tj 0 Tr ET",
            f"BT /F1 1 Tf 72 630 Td ({lines['tiny']}) Tj ET",
            f"/OC /Hidden BDC BT /F1 14 Tf 72 600 Td ({lines['layer']}) Tj ET EMC",
            f"BT /F1 14 Tf 72 570 Td ({lines['covered']}) Tj ET",
            "q 0 g 60 565 320 24 re f Q",
        ]
    ).encode("ascii")
    return _assemble(
        [
            b"<< /Type /Catalog /Pages 2 0 R "
            b"/OCProperties << /OCGs [6 0 R] /D << /OFF [6 0 R] >> >> >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> /Properties << /Hidden 6 0 R >> >> "
            b"/Contents 4 0 R >>",
            b"<< /Length "
            + str(len(content)).encode()
            + b" >>\nstream\n"
            + content
            + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Type /OCG /Name (Hidden) >>",
        ]
    )


PARAGRAPH_LINES: list[str] = [
    "The mitochondrion is the site of oxidative phosphorylation in eukaryotic cells and",
    "produces most of the chemical energy a cell requires for growth and repair, while",
    "chloroplasts capture light energy and convert it into carbohydrate stored as starch",
    "in the stroma, which the cell later respires when light is not available to it.",
    "Ribosomes assemble polypeptides from messenger RNA templates in the cytoplasm and",
    "on the rough endoplasmic reticulum, where secretory proteins fold before transport.",
]
"""Six lines of prose, long enough that each is judged on its own (`LAYER_LINE_MINIMUM`)."""


def boxed_paragraph_pdf(box: str = "", *, behind: bool = False) -> bytes:
    """`PARAGRAPH_LINES` with a filled shape drawn over them, or behind them.

    `box` is PDF path-painting operators. A grey or dark rectangle on a page of prose is what a
    textbook's callout or a redaction bar is, and Docling's layout model reads some of them as a
    picture and keeps none of the text beneath (§32.91) - which is why this page is the fixture
    rather than a model-dependent assertion about it.
    """
    body = ["BT /F1 12 Tf 72 700 Td 16 TL", *(f"({line}) Tj T*" for line in PARAGRAPH_LINES), "ET"]
    drawing = [box, *body] if behind else [*body, box]
    content = "\n".join(drawing).encode("ascii")
    return _assemble(
        [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
            b"<< /Length "
            + str(len(content)).encode()
            + b" >>\nstream\n"
            + content
            + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        ]
    )


def imageless_pdf(page_count: int = 1) -> bytes:
    """A PDF whose pages carry no text at all — the scan case, without the pixels.

    A real scan is a full-page image, and a page with neither text nor image exercises the
    same branch for the same reason: `branch.probe_pdf` finds no usable text layer, so the
    page routes to OCR. What the OCR engine then reads is `test_ocr.py`'s question, not this
    fixture's.
    """
    kids = " ".join(f"{3 + index} 0 R" for index in range(page_count))
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {page_count} >>".encode(),
    ]
    objects.extend(
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>" for _ in range(page_count)
    )
    return _assemble(objects)


def scanned_pdf(page_count: int = 1) -> bytes:
    """A PDF whose pages carry no text and each *look different* — the scan case with pixels.

    `imageless_pdf`'s pages are all blank, so they render to identical bytes, which is exactly
    what a checkpoint keyed on the rendered page treats as one page. Here page `n` is a dark
    bar whose height grows with `n`: no text layer and no image, so the branch routes it to
    OCR, and every page renders to its own PNG.
    """
    kids = " ".join(f"{3 + index} 0 R" for index in range(page_count))
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {page_count} >>".encode(),
    ]
    for index in range(page_count):
        content = 4 + page_count - 1 + index
        objects.append(
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {content} 0 R >>"
            ).encode()
        )
    for index in range(page_count):
        draw = f"0 g 72 600 468 {20 + 10 * index} re f".encode()
        newline = bytes([10])
        objects.append(
            b"<< /Length "
            + str(len(draw)).encode()
            + b" >>"
            + newline
            + b"stream"
            + newline
            + draw
            + newline
            + b"endstream"
        )
    return _assemble(objects)


ACTIVE_CONTENT_LINES = [
    "Photosynthesis and Cellular Respiration",
    "Photosynthesis converts light into chemical energy stored as carbohydrate,",
    "which the cell later respires. Chloroplasts house the thylakoid membranes",
    "where the light-dependent reactions establish a proton gradient, and the",
    "stroma where carbon fixation assembles triose phosphate from carbon dioxide.",
]
"""A full page of prose, so the fixture clears §10.3.2's characters-per-page floor."""


def active_content_pdf() -> bytes:
    """A PDF carrying every structure §7.6 requires stripped before a parser sees it.

    `/OpenAction` and `/AA` at the document and page level, a `/Names /JavaScript` tree, an
    embedded file, and a link annotation whose `/A` runs the same script.

    Plus a **full page** of real text, so `test_hardening.py` can assert the content survived
    what the sanitiser removed *and* so the page stays born-digital through §10.3.2's branch:
    a two-line fixture falls under the characters-per-page floor and routes to OCR, which is
    the branch working correctly and the wrong input for a sanitisation assertion.
    """
    content = _content_stream(ACTIVE_CONTENT_LINES)
    return _assemble(
        [
            b"<< /Type /Catalog /Pages 2 0 R /OpenAction 6 0 R /AA << /WC 6 0 R >> "
            b"/Names << /JavaScript 7 0 R /EmbeddedFiles 8 0 R >> >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /AA << /O 6 0 R >> "
            b"/Annots [9 0 R] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Length "
            + str(len(content)).encode()
            + b" >>\nstream\n"
            + content
            + b"\nendstream",
            rb"<< /S /JavaScript /JS (app.alert\('owned'\);) >>",
            b"<< /Names [(script) 6 0 R] >>",
            b"<< /Names [(payload.txt) 10 0 R] >>",
            b"<< /Type /Annot /Subtype /Link /Rect [0 0 10 10] /A 6 0 R /AA << /E 6 0 R >> >>",
            b"<< /Type /Filespec /F (payload.txt) >>",
        ]
    )


def docx(paragraphs: list[str], *, heading: str = "") -> bytes:
    """A real DOCX, written by `python-docx`."""
    from docx import Document

    document = Document()
    if heading:
        document.add_heading(heading, level=1)
    for paragraph in paragraphs:
        document.add_paragraph(paragraph)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def pptx(slides: list[tuple[str, str]]) -> bytes:
    """A real PPTX, written by `python-pptx`. Lecture slides, which §7.6 accepts by name."""
    from pptx import Presentation

    presentation = Presentation()
    layout = presentation.slide_layouts[1]
    for title, body in slides:
        slide = presentation.slides.add_slide(layout)
        slide.shapes.title.text = title
        slide.placeholders[1].text = body
    buffer = io.BytesIO()
    presentation.save(buffer)
    return buffer.getvalue()


def xlsx(sheet: str, rows: list[list[object]]) -> bytes:
    """A real XLSX, written by `openpyxl`."""
    from openpyxl import Workbook

    workbook = Workbook()
    worksheet = workbook.active
    assert worksheet is not None
    worksheet.title = sheet
    for row in rows:
        worksheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def notebook(cells: list[tuple[str, str]], *, output_marker: str) -> bytes:
    """A real `.ipynb` carrying a stored output, so the strip can be proved (§7.6)."""
    return json.dumps(
        {
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {"kernelspec": {"name": "python3"}},
            "cells": [
                {
                    "cell_type": kind,
                    "metadata": {},
                    "source": source,
                    **(
                        {
                            "execution_count": 7,
                            "outputs": [
                                {
                                    "output_type": "display_data",
                                    "data": {"image/png": output_marker},
                                }
                            ],
                        }
                        if kind == "code"
                        else {}
                    ),
                }
                for kind, source in cells
            ],
        }
    ).encode("utf-8")


def png(width: int = 40, height: int = 20, colour: tuple[int, int, int] = (255, 255, 255)) -> bytes:
    """A real PNG, written by Pillow."""
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (width, height), colour).save(buffer, format="PNG")
    return buffer.getvalue()


def declared_png(width: int, height: int) -> bytes:
    """A few dozen bytes whose header declares `width` x `height` pixels and which hold none, so
    anything that decoded them would fail for a different reason than their size."""

    def part(kind: bytes, body: bytes) -> bytes:
        checksum = struct.pack(">I", zlib.crc32(kind + body))
        return struct.pack(">I", len(body)) + kind + body + checksum

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + part(b"IHDR", header) + part(b"IDAT", b"") + part(b"IEND", b"")


def zip_container(members: dict[str, bytes]) -> bytes:
    """A ZIP with the named members — for the OOXML sniffing cases."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, body in members.items():
            archive.writestr(name, body)
    return buffer.getvalue()


@pytest.fixture
def assets(tmp_path: Path) -> Path:
    """A directory the bake-off's case files can be written into."""
    directory = tmp_path / "cases"
    directory.mkdir()
    return directory


def require_module(name: str) -> None:
    """Skip locally where `name` is not installed — and **fail in CI**, where it must be.

    `pytest.importorskip` is the wrong tool for a dependency the product ships: CI installs
    every dependency group, so a skip there means the test that proves a format is decodable
    quietly stopped proving it. A missing module on a developer's machine is a skip; on the
    build that gates a merge it is a defect.
    """
    if find_spec(name) is not None:
        return
    if os.environ.get("CI"):
        pytest.fail(f"{name} must be installed in CI (the `ingest` group ships it)")
    pytest.skip(f"{name} is not installed in this environment")


_TABLEFORMER_MODEL = ("docling-project/docling-models", "v2.3.0")
"""The table-structure weights, as `TableStructureModel.download_models` names them.

Restated rather than imported because the class publishes its cache folder and not this pair
(`docling/models/stages/table_structure/table_structure_model.py`, docling 2.123.1), and
because a pair read off docling's own options is only possible where docling carries it in an
option object — the layout model below does, this one does not. If docling moves either half,
`require_docling_models` fails in CI naming the repository it cannot find.
"""


def docling_model_artifacts() -> tuple[tuple[str, str], ...]:
    """The `(repo_id, revision)` pairs a PDF parse resolves from Hugging Face first.

    Read off docling's own options object — `LayoutObjectDetectionOptions()` is the layout half
    of the `PdfPipelineOptions()` that `structural.py` builds — through the accessors its
    object-detection engine factory itself calls, so a docling upgrade that changes the preset
    changes this probe with it. Only these two stages load weights: OCR is off in Eulen's
    parser, and the code/formula, picture-classification and picture-description models are
    constructed disabled, each of which is guarded by its own `if self.enabled` inside docling.

    **Public because CI calls it too.** `.github/workflows/ci.yml`'s test job fetches exactly
    these pairs in a step before pytest, and a fetch that computed its own list would be a
    second answer to the question `require_docling_models` asks — the two would agree until a
    docling upgrade moved one of them, at which point the fetch would download one snapshot and
    the gate would look for another.
    """
    from docling.datamodel.pipeline_options import LayoutObjectDetectionOptions

    layout = LayoutObjectDetectionOptions()
    engine = layout.engine_options.engine_type
    return (
        (layout.model_spec.get_repo_id(engine), layout.model_spec.get_revision(engine)),
        _TABLEFORMER_MODEL,
    )


FETCH_WAITS_SECONDS: Final = (60, 120, 180)
"""Between the tries of `fetch_docling_models`. Together longer than the 300-second window Hugging
Face counts requests in, by address, and GitHub's runners share theirs."""


def fetch_docling_models() -> None:
    """Download what `docling_model_artifacts` names, for CI's step before pytest.

    `snapshot_download` does not try again where its first request, for the revision, is refused.
    """
    import httpx2
    from huggingface_hub import snapshot_download

    for repo_id, revision in docling_model_artifacts():
        for wait in (*FETCH_WAITS_SECONDS, None):
            try:
                snapshot_download(repo_id=repo_id, revision=revision)
            except (OSError, httpx2.HTTPError) as error:
                if wait is None:
                    raise RuntimeError(
                        f"{repo_id}@{revision} could not be fetched in "
                        f"{len(FETCH_WAITS_SECONDS) + 1} tries over {sum(FETCH_WAITS_SECONDS)} s"
                    ) from error
                print(f"{repo_id}@{revision}: {error}\nAgain in {wait} s", flush=True)  # noqa: T201
                time.sleep(wait)
            else:
                print("fetched", repo_id, revision, flush=True)  # noqa: T201
                break


def _in_the_hugging_face_cache(repo_id: str, revision: str) -> bool:
    """Whether `repo_id@revision` is on disk, resolved the way docling resolves it.

    `snapshot_download(local_files_only=True)` is the call `docling.models.utils.hf_model_download`
    makes, with outgoing traffic disabled: it resolves the revision through `HF_HUB_CACHE` (which
    `HF_HOME` moves) and tells us the snapshot is absent — or present but incomplete — by
    raising `LocalEntryNotFoundError`, which both of those are.
    """
    from huggingface_hub import snapshot_download
    from huggingface_hub.errors import LocalEntryNotFoundError

    try:
        snapshot_download(repo_id=repo_id, revision=revision, local_files_only=True)
    except LocalEntryNotFoundError:
        return False
    return True


def require_docling_models() -> None:
    """Skip locally where Docling's weights are not on disk — and **fail in CI**, where they are.

    Docling fetches its layout and table-structure weights from Hugging Face the first time a
    PDF is converted, so a machine that cannot reach the Hub fails inside the parse: in the
    vellum evaluation that was fourteen tests reporting a `snapshot_download` traceback, which
    names the library rather than the artifact a developer has to fetch. **A model weight is a
    test asset as ordinary as a package**, and it takes `require_module`'s contract for the same
    reason — a skip on a machine that lacks it, a defect on the build that gates a merge, where
    a skip would quietly drop the proof that a born-digital PDF is read at all.

    Nothing here downloads, and nothing here needs the Hub to answer: the probe is local, so a
    developer on a plane is told what is missing instead of waiting for a timeout.
    """
    require_module("docling")
    absent = [
        (repo_id, revision)
        for repo_id, revision in docling_model_artifacts()
        if not _in_the_hugging_face_cache(repo_id, revision)
    ]
    if not absent:
        return
    named = ", ".join(f"{repo_id}@{revision}" for repo_id, revision in absent)
    fetch = "\n".join(
        f"  uv run --frozen --group ingest hf download {repo_id} --revision {revision}"
        for repo_id, revision in absent
    )
    if os.environ.get("CI"):
        pytest.fail(
            f"Docling's model weights are not on disk in CI: {named}. The test job fetches "
            "them in a step of its own before pytest (`OPERATIONS.md` §1) — a parse that "
            "downloads them mid-suite is a test that only passes where Hugging Face answers."
        )
    from huggingface_hub import constants

    pytest.skip(
        f"Docling's model weights are not in the Hugging Face cache "
        f"({constants.HF_HUB_CACHE}): {named}. Fetch them once with:\n{fetch}"
    )


def without_packages(monkeypatch: pytest.MonkeyPatch, packages: frozenset[str]) -> None:
    """Simulate an image that never installed `packages`, for a probe that imports one and for a
    probe that only looks for it (§32.44).

    What the suite has already imported is forgotten first: `import x.y` finds an `x.y` that is
    there without asking about `x`, and a test would pass while measuring nothing.
    """
    for name in list(sys.modules):
        if name.split(".")[0] in packages:
            monkeypatch.delitem(sys.modules, name)
    for package in packages:
        # Python's own mark for a package that is not there.
        monkeypatch.setitem(sys.modules, package, None)
