"""The plain routes' edges (§7.7): bytes that are not text, a workbook that is not one, a
single-column file, repeated RIS fields, and how each spreadsheet cell type is rendered.

A cell rendered wrong is a fact rendered wrong, and it is quotable — so each type's rendering
is pinned, including the date-only cell that must not acquire a midnight it never had.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from eulen.knowledge.ingestion.parsers import DocumentParseError
from eulen.knowledge.ingestion.plain import (
    CITATION_ENGINE,
    SPREADSHEET_ENGINE,
    TEXT_ENGINE,
    CitationParser,
    SpreadsheetParser,
    TextParser,
    _cell,
)

NOT_TEXT = bytes(range(256)) * 4


@pytest.mark.parametrize(
    ("value", "rendered"),
    [
        (None, ""),
        (datetime(2026, 9, 25), "2026-09-25"),
        (datetime(2026, 9, 25, 14, 30, 5), "2026-09-25 14:30"),
        (date(2026, 9, 25), "2026-09-25"),
        (3.0, "3"),
        (2.5, "2.5"),
        (Decimal("1.10"), "1.10"),
        ("  padded  ", "padded"),
    ],
    ids=["empty", "date-only", "date-time", "date", "whole-float", "float", "decimal", "text"],
)
def test_each_cell_type_renders_as_the_fact_it_holds(value: object, rendered: str) -> None:
    assert _cell(value) == rendered


@pytest.mark.parametrize(
    ("parser", "engine"),
    [
        (TextParser(), TEXT_ENGINE),
        (SpreadsheetParser(), SPREADSHEET_ENGINE),
        (CitationParser(), CITATION_ENGINE),
    ],
    ids=["text", "delimited", "citation"],
)
def test_bytes_that_are_not_text_are_a_parse_failure(parser: object, engine: str) -> None:
    assert parser.name == engine  # type: ignore[attr-defined]
    assert parser.available()  # type: ignore[attr-defined]
    with pytest.raises(DocumentParseError, match="not text"):
        parser.parse(NOT_TEXT)  # type: ignore[attr-defined]


def test_a_workbook_that_is_not_one_is_a_parse_failure() -> None:
    with pytest.raises(DocumentParseError):
        SpreadsheetParser().parse(b"PK\x03\x04" + b"\x00" * 64)


def test_a_single_column_file_is_read_as_a_column_rather_than_refused() -> None:
    parsed = SpreadsheetParser().parse(b"mitosis\nmeiosis\ncytokinesis\n")

    text = "\n".join(block.text for block in parsed.blocks)
    assert "mitosis" in text and "cytokinesis" in text


def test_a_repeated_ris_field_is_kept_whole_and_an_unknown_tag_dropped() -> None:
    ris = (
        b"TY  - JOUR\n"
        b"TI  - Mitosis in plant cells\n"
        b"AU  - Haddad, N.\n"
        b"AU  - Lovelace, A.\n"
        b"ZZ  - an unknown tag\n"
        b"PY  - \n"
        b"ER  - \n"
    )

    parsed = CitationParser().parse(ris)

    text = "\n".join(block.text for block in parsed.blocks)
    assert "Haddad, N.; Lovelace, A." in text
    assert "an unknown tag" not in text
