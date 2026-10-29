"""What a document's text must be before an XML-backed writer sees it (§16.4, §16.4.1).

**The defect this closes is an output that fails for a whole document over one invisible
character.** `python-docx` and `openpyxl` write OOXML — XML — and an SVG is XML: XML 1.0's
`Char` production admits no C0 control character but tab, line feed and carriage return, and
no `U+FFFE`, `U+FFFF` or lone surrogate. `Run.text`, `HeadingBlock.text` and `SheetCell.value`
bound *length* only, so a document can hold one and be saved and read back; measured
2026-10-16, rendering it then raised for every such character in DOCX and XLSX — `ValueError:
All strings must be XML compatible` and `openpyxl`'s `IllegalCharacterError` — and for
`U+FFFE`/`U+FFFF` in PPTX. A chart specification is the same case one layer down: its labels
are free text from a model, `ChartSpec` bounds their length only, and measured 2026-10-23 an
escaped `U+0001` in a category produced an SVG no XML parser can read.

**Where such a character can come from is not exotic.** Uploaded text files carry form feed
and vertical tab (`knowledge/ingestion/sniff.py` admits both), a PDF's text layer carries
whatever the producer embedded, a model's JSON can escape any C0 code point, and a document
stored before the write gate had its own rules is exported rather than refused
(`writer_content.check_sheet`). The gate is a good place to refuse one going forward; it is
not a place that can protect a document already stored, and an output that raises loses the
student's whole document to a character that renders as nothing.

**Removed, not replaced.** These characters are invisible in every format that can carry them,
so a replacement would *introduce* something a person sees — `U+FFFD`, the replacement
character — into a document that showed nothing at all. The surrounding characters keep their
order, and every character XML permits — including every Arabic and Persian orthographic mark
§22.1 makes load-bearing — passes through untouched.

**Why it is on the platform tier** (`EULEN_MODULAR_MONOLITH.md` §3.4, B5), **not in
`workspace.export`: it has two callers on two sides of a package boundary** — `workspace`'s
export writers, and the tier's own diagram renderer (`services.diagrams`), which draws a chart's
SVG. The renderer cannot import upward into a block, so the one definition sits beneath both,
and `workspace.export` re-exports it. An admitted service needing it counts as one of the
admission rule's two needs (`tests/eulen/test_services.py`), and it imports nothing but the
standard library.
"""

from __future__ import annotations

import re
from typing import Final

# XML 1.0's `Char`, negated. Spelled as the complement of the production rather than as a
# list of the exclusions so that what is *kept* is readable at a glance: tab, line feed,
# carriage return, the printable block from space to U+D7FF, the block from U+E000 to
# U+FFFD, and everything in the supplementary planes. A lone surrogate is removed here
# (U+D800–U+DFFF falls in no kept range) rather than by a check of its own.
_ILLEGAL_XML: Final = re.compile("[^\t\n\r\x20-퟿-�\U00010000-\U0010ffff]")


def xml_safe(text: str) -> str:
    """`text` without the characters an XML-backed writer refuses (`_ILLEGAL_XML`)."""
    return _ILLEGAL_XML.sub("", text)


__all__ = ["xml_safe"]
