"""Neutralising spreadsheet cells whose text a spreadsheet would evaluate.

§16.3 and §16.4 export question/answer pairs and a sheet's cells as CSV, and a CSV is opened
in a spreadsheet — where a field opening with `=`, `+`, `-`, `@`, tab or carriage return is a
formula, not text. That is OWASP's CSV-injection class: `=HYPERLINK(...)` and
`=WEBSERVICE(...)` reach the network, and `+cmd|' /C ...'!A1` is the DDE form. A card's
prompt or a cell's value can be model-written from retrieved pages, so it is untrusted
content and the file is what a student hands in — the same posture §21.4 takes toward a
fetched page, applied to a cell.

**A leading apostrophe is the neutraliser** — the convention every spreadsheet reads as "show
this literally". Two refinements over the textbook rule so it mangles no real data:

- a value that is plainly a number (`-5`, `-1.5e3`) is left as it is, because `-5` is a
  number in every spreadsheet and `'-5` is a visible artefact;
- an empty field is never prefixed.
"""

from __future__ import annotations

import re
from typing import Final

_LEADS: Final = ("=", "+", "@", "\t", "\r")
"""The triggers with no innocent reading — every one is a formula or a control the format
does not use for data."""

_NEGATIVE_NUMBER: Final = re.compile(r"^-\d+(?:\.\d+)?(?:[eE][+-]?\d+)?$")
"""A leading `-` followed by nothing but a number, which a spreadsheet reads as a number."""


def looks_like_formula(text: str) -> bool:
    """Whether a spreadsheet would read `text` as a formula rather than as the text it is."""
    if not text:
        return False
    if text.startswith(_LEADS):
        return True
    return text.startswith("-") and not _NEGATIVE_NUMBER.match(text)


def neutralise(text: str) -> str:
    """`text`, prefixed with an apostrophe where a spreadsheet would otherwise evaluate it."""
    return f"'{text}" if looks_like_formula(text) else text


__all__ = ["looks_like_formula", "neutralise"]
