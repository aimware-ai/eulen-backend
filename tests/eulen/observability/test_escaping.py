"""Escaping the control, format and separator characters that could steer a log line (§25.1).

Two properties are load-bearing and are tested together. The table must cover exactly the
classes it claims — a hole in it is the defect it exists to close, reopened — and escaping
must be lossless, so the reader sees which character was there and a parser gets the
original string back.
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Final

from eulen.observability.escaping import UNSAFE_ESCAPES, escape_unsafe_characters

UNSAFE_CLASSES: Final = frozenset({"Cc", "Cf", "Zl", "Zp"})
"""The Unicode general categories the boundary escapes, as `escaping.py` documents."""

_ESCAPE_PATTERN: Final = re.compile(r"\\u[0-9a-f]{4}(?:\\u[0-9a-f]{4})?")


def test_the_table_is_exactly_the_control_format_and_separator_classes() -> None:
    """Both directions in one assertion: nothing in the classes is missing, and nothing
    outside them is escaped — over-escaping would quietly rewrite ordinary text."""
    expected = {
        code_point
        for code_point in range(0x110000)
        if unicodedata.category(chr(code_point)) in UNSAFE_CLASSES
    }

    assert set(UNSAFE_ESCAPES) == expected


def test_every_entry_is_a_lowercase_hex_escape() -> None:
    """The spelling is JSON's own `\\uXXXX` form, never a placeholder or a strip."""
    assert all(_ESCAPE_PATTERN.fullmatch(escape) for escape in UNSAFE_ESCAPES.values())


def test_every_entry_round_trips_through_json_to_its_code_point() -> None:
    """The whole point of escaping rather than stripping: the character is recoverable."""
    for code_point, escape in UNSAFE_ESCAPES.items():
        assert json.loads(f'"{escape}"') == chr(code_point)


def test_the_bidi_controls_and_del_are_spelled_as_themselves() -> None:
    assert UNSAFE_ESCAPES[0x202E] == "\\u202e", "RIGHT-TO-LEFT OVERRIDE"
    assert UNSAFE_ESCAPES[0x200F] == "\\u200f", "RIGHT-TO-LEFT MARK"
    assert UNSAFE_ESCAPES[0x2028] == "\\u2028", "LINE SEPARATOR"
    assert UNSAFE_ESCAPES[0x007F] == "\\u007f", "DELETE"


def test_arabic_is_not_escaped() -> None:
    """§22.1 makes the two languages equals; a log a reader cannot read is not a log."""
    assert escape_unsafe_characters("جاري التحميل") == "جاري التحميل"


def test_a_supplementary_code_point_uses_the_surrogate_pair_spelling() -> None:
    escaped = escape_unsafe_characters("\U000e007f")

    assert escaped == "\\udb40\\udc7f"
    assert json.loads(f'"{escaped}"') == "\U000e007f"


def test_a_line_separator_survives_as_an_escape_not_as_a_separator() -> None:
    escaped = escape_unsafe_characters("first\u2028second")

    assert "\u2028" not in escaped
    assert json.loads(f'"{escaped}"') == "first\u2028second"
