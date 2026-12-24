"""What an exported file says about itself (§16.4, §26.3).

The Office writers stamp their own identity into a saved file by default — `python-docx` as the
creator with a 2013 template date, `python-pptx` as "Steve Canny", `openpyxl` as
"Microsoft Excel Compatible / Openpyxl x.y". None of that belongs in a student's coursework: it
names an internal library to whoever opens the file, and the template dates are simply false
(§8.5's rule that no outward-facing string names a technology). Each renderer stamps the same
honest identity here instead — the file was produced by Eulen, and the title is the document's
own — which is also what a student sees under "Details" and what a plagiarism checker reads.
"""

from __future__ import annotations

import io
import re
import zipfile
from datetime import UTC, datetime
from typing import Any, Final

EXPORT_AUTHOR: Final = "Eulen"
"""The creator every exported artifact names, in place of the library that wrote it."""

_APPLICATION: Final = re.compile(rb"<Application>.*?</Application>", re.DOTALL)
"""`docProps/app.xml`'s application element, which every Office writer names itself in."""

_TITLE_PROPERTY: Final = 255
"""The most characters `python-docx` writes in a core property; it refuses a longer one. The page
itself carries the whole title."""


def _times(properties: Any, now: datetime) -> None:
    """The created/modified pair, snake_cased, as `python-docx` and `python-pptx` name them."""
    properties.created = now
    properties.modified = now


def stamp_docx(document: Any, *, title: str, now: datetime | None = None) -> None:
    """The core properties of a `python-docx` document."""
    properties = document.core_properties
    properties.title = title[:_TITLE_PROPERTY]
    properties.author = EXPORT_AUTHOR
    properties.last_modified_by = EXPORT_AUTHOR
    properties.comments = ""
    _times(properties, now if now is not None else datetime.now(UTC))


def stamp_pptx(presentation: Any, *, now: datetime | None = None) -> None:
    """The core properties of a `python-pptx` presentation — a deck has no title of its own."""
    properties = presentation.core_properties
    properties.author = EXPORT_AUTHOR
    properties.last_modified_by = EXPORT_AUTHOR
    properties.comments = ""
    _times(properties, now if now is not None else datetime.now(UTC))


def stamp_xlsx(workbook: Any, *, now: datetime | None = None) -> None:
    """The core properties of an `openpyxl` workbook, whose properties are camelCased."""
    properties = workbook.properties
    properties.creator = EXPORT_AUTHOR
    properties.lastModifiedBy = EXPORT_AUTHOR
    properties.description = ""
    stamp_now = now if now is not None else datetime.now(UTC)
    properties.created = stamp_now
    properties.modified = stamp_now


def rewrite_application(data: bytes, *, application: str = EXPORT_AUTHOR) -> bytes:
    """`data` as an OOXML package whose `docProps/app.xml` names `application`.

    **The core properties are not enough, in any of the three formats.** `docProps/core.xml`
    holds the creator and the dates; `docProps/app.xml` holds a second, separate identity in
    its `<Application>` element, and none of the libraries exposes a property for it —
    `workbook.properties`, `document.core_properties` and `presentation.core_properties` all
    cover the core part only. What sits there is whatever template they start from, so a
    file handed in still says "Microsoft Macintosh Word" or "Microsoft Excel Compatible /
    Openpyxl x.y" under its details, naming a technology the student never used (§8.5).
    The package is rewritten to say Eulen wrote it. Every other part is copied byte-for-byte,
    in order, so the archive stays valid.
    """
    source = zipfile.ZipFile(io.BytesIO(data))
    output = io.BytesIO()
    replacement = f"<Application>{application}</Application>".encode()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target:
        for item in source.infolist():
            payload = source.read(item.filename)
            if item.filename == "docProps/app.xml":
                payload = _APPLICATION.sub(lambda _match: replacement, payload)
            target.writestr(item, payload)
    source.close()
    return output.getvalue()


__all__ = ["EXPORT_AUTHOR", "rewrite_application", "stamp_docx", "stamp_pptx", "stamp_xlsx"]
