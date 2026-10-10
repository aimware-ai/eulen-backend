"""A real PDF, built in a few lines, so the tests read bytes PDFium and `pypdf` really parse.

The font is Helvetica, one of the fourteen every reader has, so the file needs no embedded
font and no system library (WeasyPrint, which the export tests use, needs Pango). Arabic cannot
be drawn without an embedded font, so the Arabic ordering rules are tested on the strings
measured from real Arabic PDFs, and these fixtures carry the Latin cases end to end.
"""

from __future__ import annotations

import textwrap


def _escape(line: str) -> str:
    return line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def make_pdf(pages: list[list[str]], *, title: str | None = None) -> bytes:
    """A PDF with one text page per list of lines; an empty list is a page with no text layer."""
    objects: list[bytes] = []

    def add(body: str) -> int:
        objects.append(body.encode("latin-1"))
        return len(objects)

    catalog = add("<< /Type /Catalog /Pages 2 0 R >>")
    assert catalog == 1
    add("")  # the page tree, filled in below once the page numbers are known
    font = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    page_numbers: list[int] = []
    for lines in pages:
        stream = "BT /F1 11 Tf 14 TL 50 780 Td " + " ".join(
            f"({_escape(line)}) Tj T*" for line in lines
        )
        stream += " ET" if lines else "BT ET"
        content = add(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
        page_numbers.append(
            add(
                "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                f"/Contents {content} 0 R /Resources << /Font << /F1 {font} 0 R >> >> >>"
            )
        )
    kids = " ".join(f"{number} 0 R" for number in page_numbers)
    objects[1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_numbers)} >>".encode("latin-1")
    info = ""
    if title is not None:
        info_number = add(f"<< /Title ({_escape(title)}) >>")
        info = f" /Info {info_number} 0 R"

    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R{info} >>\nstartxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(out)


PROSE = (
    "Photosynthesis converts light energy into chemical energy in the chloroplasts of plants "
    "and algae, and it is the process that supports most of the life on earth."
)


def prose_page(paragraphs: int = 6) -> list[str]:
    """A page of English prose as lines short enough to sit on the page: each paragraph wraps
    at 80 characters and ends in a short line, the way typeset paragraphs do."""
    lines: list[str] = []
    for index in range(paragraphs):
        lines += textwrap.wrap(f"{PROSE} {PROSE} Paragraph {index}.", 80)
    return lines
