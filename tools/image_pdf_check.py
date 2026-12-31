"""Whether the deployed image can render a PDF, English and Arabic (§16.4, §29.2, §32.18).

Run **inside the image Nixpacks builds** (`python -m tools.image_pdf_check`), by CI's `Deployed
image` job. The suite cannot answer this: it runs on the runner's Python with the runner's
libraries, and the image's Python is Nix's, which finds its libraries elsewhere. Every PDF test
passed while every PDF export failed in production (2026-12-30), because the libraries were in
the image and its Python could not see them.

It renders what the export job renders, through the exporter itself: a document and a deck in each
language, and a chart as DOCX takes it. A page set in a font without Arabic still holds the
letters as text and shows boxes, so the names of the embedded fonts are read, and the face
`pdf_export.py` names for the language must be among them. Exits 0, or raises naming what is wrong.
"""

from __future__ import annotations

import io
import logging
import sys
from collections.abc import Mapping
from typing import Any, Final

from pypdf import PdfReader

from eulen.accounts.models import Language
from eulen.services import diagrams
from eulen.workspace.export.pdf_export import rasterise, render_doc_pdf, render_slides_pdf
from eulen.workspace.writer_content import DocContent, ParagraphBlock, Run, Slide, SlidesContent

logger = logging.getLogger(__name__)

TEXTS: Final[Mapping[Language, str]] = {
    Language.EN: "Cells divide in two.",
    Language.AR: "تنقسم الخلية إلى خليتين.",
}
FACES: Final[Mapping[Language, str]] = {Language.EN: "Noto-Sans", Language.AR: "Noto-Naskh-Arabic"}
"""The embedded name of the face each language is set in."""


class WrongFontError(RuntimeError):
    """A PDF was rendered without the font the exporter names for its language."""


def fonts_of(pdf: bytes) -> set[str]:
    """The names of the fonts embedded in `pdf`."""
    names: set[str] = set()
    for page in PdfReader(io.BytesIO(pdf)).pages:
        resources: Any = page["/Resources"].get_object()
        fonts: Any = resources["/Font"].get_object()
        names.update(str(font.get_object()["/BaseFont"]) for font in fonts.values())
    return names


def check() -> None:
    """Render each language's document and deck, and a chart, and read the fonts back."""
    for language, text in TEXTS.items():
        paragraph = ParagraphBlock(runs=(Run(text=text),))
        rendered = {
            "document": render_doc_pdf(
                DocContent(blocks=(paragraph,)),
                title=text,
                language=language,
                sources={},
                diagrams={},
                formulas={},
            ),
            "deck": render_slides_pdf(
                SlidesContent(slides=(Slide(title=text, bullets=(text,)),)),
                language=language,
                diagrams={},
            ),
        }
        for kind, pdf in rendered.items():
            fonts = fonts_of(pdf)
            if not any(FACES[language] in font for font in fonts):
                raise WrongFontError(f"The {language.value} {kind} is set in {sorted(fonts)}.")
            logger.info("%s %s: %d bytes, %s", language.value, kind, len(pdf), sorted(fonts))

    chart = diagrams.validate_chart(
        {
            "kind": "bar",
            "title": "Marks",
            "categories": ["1", "2"],
            "series": [{"name": "2026", "values": [3.0, 5.0]}],
        }
    )
    picture = rasterise(diagrams.render_chart(chart))
    logger.info("chart: %d bytes of %s", len(picture.data), picture.media_type)


def main() -> int:
    logging.basicConfig(format="%(message)s", stream=sys.stdout)
    logger.setLevel(logging.INFO)
    check()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
