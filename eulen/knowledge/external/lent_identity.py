"""Whether what was found under a number is the paper stored under the DOI that a record lends it
(§32.161).

The stored document is never changed by it (`materialise`, `ExternalCandidate.lent`). This decides
only whether the stored text is an answer to what was found. A reranker that answers scores that
text itself, so a wrong yes costs a place among the passages scored. Where there is no reranker, or
it fails, the text stands on the score that the found one earned.
"""

from __future__ import annotations

import html
import uuid
from collections.abc import Mapping
from typing import Final

from eulen.knowledge.external.materialise import ExternalCandidate, Standing
from eulen.knowledge.external.models import document_identity
from eulen.knowledge.external.providers import clean_abstract
from eulen.knowledge.external.query import fold
from eulen.knowledge.passages import letters

TELLING_LETTERS: Final = 20
"""The fewest letters a title or a text must have for its being part of another to say they are the
same: a title cut before its subtitle has more, and `Introduction` has fewer."""

_PERSIAN: Final = str.maketrans(
    {"\N{ARABIC LETTER FARSI YEH}": "ي", "\N{ARABIC LETTER KEHEH}": "ك"},
)
"""The Persian letters that Arabic journals' records are often typed with."""


def mistaken(candidate: ExternalCandidate, standing: Mapping[uuid.UUID, Standing]) -> bool:
    """Whether `candidate` was lent the DOI of a stored paper that is another one: its title and its
    text both differ from what is stored, however each is printed.

    **A title that is missing does not say so.** A provider puts an identifier in its place. Nearly
    every number is right, so without a sign that this one is not, the stored paper is given.
    """
    stored = standing.get(document_identity(candidate.canonical_id))
    if not candidate.lent or stored is None or not stored.another_printing:
        return False
    signals = candidate.signals
    identifiers = {*signals.keys, *signals.external_ids.values()} if signals is not None else set()
    if not identifiers.isdisjoint((candidate.title.strip(), stored.title)):
        return False
    title, stored_title = _plain(candidate.title), _plain(stored.title)
    if title == stored_title or _cut(title, stored_title) or _cut(stored_title, title):
        return False
    text, stored_texts = _plain(candidate.text), [_plain(each) for each in stored.texts]
    return not (
        any(_inside(text, each) for each in stored_texts)
        or (stored_texts and all(_inside(each, text) for each in stored_texts))
    )


def _plain(printed: str) -> str:
    """The letters and digits of `printed`, without its markup and with one spelling of each."""
    return letters(fold(clean_abstract(html.unescape(printed))).translate(_PERSIAN))


def _cut(one: str, other: str) -> bool:
    """Whether the title `one` begins or ends `other`. In the middle it is a subject that many
    papers name."""
    return len(one) >= TELLING_LETTERS and (other.startswith(one) or other.endswith(one))


def _inside(one: str, other: str) -> bool:
    return len(one) >= TELLING_LETTERS and one in other


__all__ = ["TELLING_LETTERS", "mistaken"]
