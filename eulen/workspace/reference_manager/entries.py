"""The one shape every reference-manager source produces (§16.1, §32.53).

Zotero's item JSON, Mendeley's document JSON, and a parsed RIS/BibTeX/EndNote-XML record
are three different wire shapes describing the same handful of bibliographic facts. This
module is where they become one `ImportedEntry`, so `service.py`'s dedup and persistence
logic reads one shape regardless of which adapter produced it.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class Author:
    given: str = ""
    family: str = ""
    literal: str = ""
    """The whole name as one string, for a source that does not split given/family —
    RIS's bare `AU` tag, an organisation as an author. Non-empty exactly when `given`
    and `family` are both empty."""

    def display(self) -> str:
        if self.literal:
            return self.literal
        return f"{self.given} {self.family}".strip()


@dataclass(frozen=True, slots=True)
class ImportedEntry:
    """One bibliographic record, from whichever vendor produced it."""

    title: str
    authors: tuple[Author, ...] = ()
    year: int | None = None
    doi: str | None = None
    venue: str | None = None
    url: str | None = None
    item_type: str | None = None
    vendor_item_id: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    """The source record as the vendor gave it, kept whole for faithful BibTeX/RIS
    export (`eulen/workspace/bibliography.py`)."""


_PUNCTUATION_PATTERN = re.compile(r"[^\w\s]", re.UNICODE)
_WHITESPACE_PATTERN = re.compile(r"\s+")


def normalise_title(title: str) -> str:
    """A title reduced to its comparable form — §16.1's second dedup key.

    Case-folded, accents stripped, punctuation removed and whitespace collapsed, so "The
    Structure of Scientific Revolutions" and "the structure of scientific revolutions:"
    (a colon a different export happened to keep) compare equal. Titles are compared
    after this normalisation and never before it — the raw string stays in `raw` for
    display and export.
    """
    decomposed = unicodedata.normalize("NFKD", title)
    without_accents = "".join(char for char in decomposed if not unicodedata.combining(char))
    stripped = _PUNCTUATION_PATTERN.sub(" ", without_accents)
    return _WHITESPACE_PATTERN.sub(" ", stripped).strip().casefold()


def normalise_doi(doi: str | None) -> str | None:
    """A DOI as §16.1's first dedup key reads it — lower-cased, and stripped of a
    resolver prefix a vendor sometimes includes (`https://doi.org/10.1234/x` and
    `10.1234/x` are one DOI)."""
    if not doi:
        return None
    cleaned = doi.strip()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if cleaned.lower().startswith(prefix):
            cleaned = cleaned[len(prefix) :]
            break
    cleaned = cleaned.strip().casefold()
    return cleaned or None


__all__ = ["Author", "ImportedEntry", "normalise_doi", "normalise_title"]
