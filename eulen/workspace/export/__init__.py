"""Export rendering — `python-docx`, `openpyxl`, `python-pptx` and WeasyPrint, §32.18's
decided stack (§16.4).

**Arabic shaping and direction are acceptance-tested in every format, not assumed.**
§16.4: "the Office writers emit markup and require explicit bidi properties — it does
not happen by default." `bidi.py` is the one place that sets `w:bidi`/`w:rtl` (DOCX),
`sheetView.rightToLeft` (XLSX), and a paragraph's `rtl` attribute (PPTX) — every renderer
below calls into it rather than re-deriving direction per format.

**PDF is the one format built through an HTML/CSS intermediate**, because WeasyPrint
renders through Pango/HarfBuzz — real text shaping, which is what makes Arabic glyph
shaping and bidi reordering achievable at all (§32.18). `pdf_export.py` emits
`dir="rtl"`/`direction: rtl` in the generated HTML for Arabic content, which is the
standard, WeasyPrint-documented mechanism for the same guarantee in that format.

**One rule about the text itself, applied in every format** (`eulen/workspace/xml_text.py`):
a document may hold a character no XML writer will accept, and an export that raised for one
would lose the whole document to a character that renders as nothing. The ASCII formats CSV
writes are the sole exception, because there is no XML for a character to be illegal in.
"""

from __future__ import annotations

from eulen.workspace.export.docx_export import render_doc_docx
from eulen.workspace.export.pdf_export import rasterise, render_doc_pdf, render_slides_pdf
from eulen.workspace.export.pptx_export import render_slides_pptx
from eulen.workspace.export.xlsx_export import (
    SheetExportError,
    render_sheet_csv,
    render_sheet_xlsx,
)
from eulen.workspace.xml_text import xml_safe

__all__ = [
    "SheetExportError",
    "rasterise",
    "render_doc_docx",
    "render_doc_pdf",
    "render_sheet_csv",
    "render_sheet_xlsx",
    "render_slides_pdf",
    "render_slides_pptx",
    "xml_safe",
]
