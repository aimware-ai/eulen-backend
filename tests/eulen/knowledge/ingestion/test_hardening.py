"""§7.6's upload hardening, against real files carrying the structures it removes.

**The verification item this module holds is "a sanitised PDF has its active content
stripped"** (plan §9). The fixture is a genuine PDF carrying `/OpenAction`, a page-level
`/AA`, a `/Names /JavaScript` tree, an embedded file and a link annotation whose `/A` runs a
script — and the assertions are on the *bytes* of the result, because "a viewer will not run
it" and "it is not there" are different guarantees and only the second survives a reader that
walks the object table rather than the document tree.

The notebook cases hold the other half of §7.6's stated build work: a stored output can be a
base64 image blob or arbitrary HTML, and reading a `.ipynb` as raw text would put both into
the model's context as though a student had typed them.
"""

from __future__ import annotations

import io
import json

import pytest

from eulen.knowledge.ingestion.hardening import (
    SanitisationError,
    sanitise_pdf,
    strip_notebook_outputs,
)
from tests.eulen.knowledge.ingestion.conftest import active_content_pdf, born_digital_pdf

ACTIVE_MARKERS = (b"/OpenAction", b"/JavaScript", b"/EmbeddedFiles", b"/AA", b"/AcroForm")
"""Every structure §7.6 names, as it appears in a PDF's bytes."""


def _visible_text(data: bytes) -> str:
    import pdfplumber

    with pdfplumber.open(io.BytesIO(data)) as pdf:
        return pdf.pages[0].extract_text() or ""


# ------------------------------------------------------------------------ the PDF ---


def test_the_fixture_really_carries_active_content() -> None:
    """A guard on every assertion below.

    A sanitiser test whose input carried nothing to sanitise would pass forever while
    covering nothing, which is the specific way this kind of test rots.
    """
    raw = active_content_pdf()

    assert all(marker in raw for marker in ACTIVE_MARKERS[:4])


@pytest.mark.parametrize("marker", ACTIVE_MARKERS, ids=lambda marker: marker.decode())
def test_every_active_structure_is_gone_from_the_bytes(marker: bytes) -> None:
    """§7.6: `/OpenAction`, `/AA`, embedded files and JavaScript stripped.

    On the bytes rather than on the object tree, because removing a *reference* leaves the
    object it pointed at physically in the file — unreachable from the catalog and findable
    by anything that reads the cross-reference table.
    """
    assert marker not in sanitise_pdf(active_content_pdf())


def test_the_javascript_payload_itself_does_not_survive() -> None:
    """The action object, not only the key that pointed at it.

    Matched on a fragment that survives PDF string escaping — a writer re-emits `app.alert`
    as `app\\056alert`, so asserting on the whole call would pass against a file that still
    contained it.
    """
    assert b"alert" not in sanitise_pdf(active_content_pdf())
    assert b"owned" not in sanitise_pdf(active_content_pdf())


def test_the_page_content_survives_the_sanitiser() -> None:
    """Sanitisation never silently drops content.

    A sanitiser that dropped a page it disliked would be flag-rather-than-delete violated at
    the one stage where the original is still available to compare against.
    """
    assert "Photosynthesis" in _visible_text(sanitise_pdf(active_content_pdf()))


def test_a_clean_pdf_passes_through_readable() -> None:
    """The ordinary case: nothing to remove, and the text layer intact for the branch."""
    cleaned = sanitise_pdf(born_digital_pdf(["Chloroplasts capture light energy."]))

    assert "Chloroplasts capture light energy." in _visible_text(cleaned)


def test_bytes_that_are_not_a_pdf_are_refused_rather_than_passed_through() -> None:
    """A file that cannot be sanitised is not parsed.

    A mitigation that is skipped when it is inconvenient is a mitigation an attacker only has
    to make inconvenient.
    """
    with pytest.raises(SanitisationError):
        sanitise_pdf(b"%PDF-1.4\nnot really a pdf at all")


# ------------------------------------------------------------------- the notebook ---


def test_a_stored_output_never_reaches_the_extracted_text() -> None:
    """§7.6's second named consequence, and the reason `.ipynb` is not read as raw text."""
    document = json.dumps(
        {
            "cells": [
                {"cell_type": "markdown", "source": ["# Mitosis\n", "Four phases."]},
                {
                    "cell_type": "code",
                    "execution_count": 12,
                    "source": "plot(cells)",
                    "outputs": [
                        {"data": {"image/png": "AAAABASE64BLOB", "text/html": "<script>x</script>"}}
                    ],
                },
            ]
        }
    )

    stripped = strip_notebook_outputs(document)

    assert "AAAABASE64BLOB" not in stripped
    assert "<script>" not in stripped
    assert "# Mitosis" in stripped
    assert "plot(cells)" in stripped


def test_the_json_scaffolding_does_not_reach_the_model() -> None:
    """A notebook is a document of code and prose; its cell metadata is tokens for nothing."""
    stripped = strip_notebook_outputs(
        json.dumps(
            {
                "nbformat": 4,
                "metadata": {"kernelspec": {"name": "python3", "display_name": "Python 3"}},
                "cells": [{"cell_type": "code", "source": "x = 1", "metadata": {"tags": ["a"]}}],
            }
        )
    )

    assert stripped == "x = 1"


def test_a_source_list_and_a_source_string_read_the_same() -> None:
    """`nbformat` permits both, and a parser that handled one would silently lose the other."""
    as_list = strip_notebook_outputs(
        json.dumps({"cells": [{"cell_type": "code", "source": ["a = 1\n", "b = 2"]}]})
    )
    as_string = strip_notebook_outputs(
        json.dumps({"cells": [{"cell_type": "code", "source": "a = 1\nb = 2"}]})
    )

    assert as_list == as_string == "a = 1\nb = 2"


def test_a_cell_keeps_the_indentation_its_first_line_opens_with() -> None:
    """Four leading spaces make a Markdown cell a code block, and a cell that continues an
    indented body opens indented; trimming the first line changed what each says. The blank
    lines around a cell are all that goes."""
    stripped = strip_notebook_outputs(
        json.dumps(
            {
                "cells": [
                    {"cell_type": "markdown", "source": "\n\n    indented code\n\n"},
                    {"cell_type": "code", "source": "    return value  \n"},
                ]
            }
        )
    )

    assert stripped == "    indented code\n\n    return value"


@pytest.mark.parametrize(
    "document",
    [
        "not json at all",
        '["a list, not an object"]',
        '{"no": "cells"}',
        '{"cells": [], "nbformat": ' + "9" * 5_000 + "}",
        "[" * 50_000,
    ],
    ids=["malformed", "not-an-object", "no-cells", "endless-number", "endless-nesting"],
)
def test_a_file_that_is_not_a_notebook_is_refused(document: str) -> None:
    """Refused rather than read as text, which is the one thing §7.6 rules out for this
    type."""
    with pytest.raises(SanitisationError):
        strip_notebook_outputs(document)
