"""A stored reference list, rendered as JSON, BibTeX or RIS (§16.4, §32.13).

Pure: what is checked is the rendering of records the reference lane stored, with the citation
keys the Writer's bibliography would give the same entries (`bibliography.key_for`), so a list
exported from an upload and one built in the Writer do not disagree about what an entry is
called.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi import Response

from eulen.chat.attachment_references import (
    BIBTEX_MEDIA_TYPE,
    RIS_MEDIA_TYPE,
    ReferenceFormat,
    ReferenceList,
)
from eulen.workspace.reference_export import render

DOCUMENT = uuid.UUID("aaaaaaaa-0000-4000-8000-000000000001")

ENTRIES: list[dict[str, Any]] = [
    {
        "title": "Attention is all you need",
        "authors": ["Vaswani, A.", "Shazeer, N."],
        "year": "2017",
        "journal": "NeurIPS",
        "doi": "10.5555/3295222.3295349",
        "raw": "Vaswani A, Shazeer N. Attention is all you need. NeurIPS 2017.",
    },
    {"title": "", "authors": [], "year": "", "journal": "", "doi": "", "raw": "An unparsed line"},
]


def _body(rendered: Response | ReferenceList) -> str:
    assert isinstance(rendered, Response)
    return bytes(rendered.body).decode()


def _media_type(rendered: Response | ReferenceList) -> str | None:
    assert isinstance(rendered, Response)
    return rendered.media_type


def test_json_carries_every_field_and_the_printed_form() -> None:
    rendered = render(DOCUMENT, ENTRIES, ReferenceFormat.JSON)

    assert isinstance(rendered, ReferenceList)
    first, second = rendered.references
    assert first.authors == ("Vaswani, A.", "Shazeer, N.")
    assert first.raw.startswith("Vaswani A")
    assert second.raw == "An unparsed line"


def test_bibtex_types_an_article_and_a_bare_line_differently() -> None:
    response = render(DOCUMENT, ENTRIES, ReferenceFormat.BIBTEX)

    assert _media_type(response) == BIBTEX_MEDIA_TYPE
    body = _body(response)
    assert "@article{" in body
    assert "journal = {NeurIPS}" in body
    assert "doi = {10.5555/3295222.3295349}" in body
    assert "@misc{" in body
    # An entry the parser could not read is still exported, titled by what the paper printed.
    assert "title = {An unparsed line}" in body


def test_ris_has_one_record_per_entry() -> None:
    response = render(DOCUMENT, ENTRIES, ReferenceFormat.RIS)

    assert _media_type(response) == RIS_MEDIA_TYPE
    body = _body(response)
    assert body.count("TY  - ") == 2
    assert body.count("ER  - ") == 2
    assert "AU  - Vaswani, A." in body


def test_a_name_is_written_family_first_and_a_year_only_where_it_is_one() -> None:
    entry = {"title": "Sleep", "authors": ["Nadia Haddad"], "year": "²⁰²⁰", "journal": "Gut"}

    bibtex = _body(render(DOCUMENT, [entry], ReferenceFormat.BIBTEX))
    ris = _body(render(DOCUMENT, [entry], ReferenceFormat.RIS))

    assert "author = {Haddad, Nadia}" in bibtex
    assert "AU  - Haddad, Nadia" in ris
    assert "year = " not in bibtex
    assert "PY  - " not in ris


@pytest.mark.parametrize("fmt", [ReferenceFormat.BIBTEX, ReferenceFormat.RIS])
def test_the_same_list_renders_the_same_bytes(fmt: ReferenceFormat) -> None:
    """Keys are derived from the document and the position, so exporting twice gives a file a
    reference manager recognises as the same one rather than a fresh set of entries."""
    first = _body(render(DOCUMENT, ENTRIES, fmt))
    second = _body(render(DOCUMENT, ENTRIES, fmt))

    assert first == second


def test_a_different_document_gets_different_keys() -> None:
    one = _body(render(DOCUMENT, ENTRIES, ReferenceFormat.BIBTEX))
    other = _body(render(uuid.uuid4(), ENTRIES, ReferenceFormat.BIBTEX))

    assert one != other
