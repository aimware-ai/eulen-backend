"""The sources an exported document cites, numbered and described (§16.4).

**One numbering, shared by every format.** A citation is numbered by the first time its
passage is cited, and every later citation of the same passage reuses that number — the
convention a reader expects, and the one DOCX and PDF must agree on, since a student may
export the same essay both ways.

**A reference names a source, never an internal identifier.** Each line reads as the
document the passage came from and its page, resolved by the export job from the corpus
(`Source`). A passage whose document is gone — a Library item the student has since
deleted — is described by the words that were quoted from it, which is the most a reader
can still check, rather than by a row id that means nothing outside this database.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass

from eulen.accounts.copy import EXPORT_PAGE, EXPORT_SOURCE_REMOVED, EXPORT_SOURCE_RETRACTED
from eulen.accounts.models import Language
from eulen.workspace.citation_styles import CitationStyle
from eulen.workspace.writer_content import Citation, DocContent, references_in, run_groups


@dataclass(frozen=True, slots=True)
class Source:
    """Where one cited passage came from: its document's title, and the passage's page."""

    title: str
    page: int | None = None
    removed: bool = False
    """Whether the source itself no longer exists — the student deleted it after citing it.

    The title is then the citation's own snapshot of it (§16.2), and the line is marked so a
    reader knows the source is gone rather than merely unavailable."""

    retracted: bool = False
    """Whether it is, or is headed by, a paper known to be retracted (§32.166, §32.167). False says
    nothing about it."""


@dataclass(frozen=True, slots=True)
class References:
    """A document's citations, numbered, and the line each number stands for."""

    numbers: dict[uuid.UUID, int]
    lines: tuple[str, ...]
    """`"[n] source"`, in number order."""

    def number(self, citation: Citation) -> int:
        return self.numbers[citation.chunk_id]


def collect(
    content: DocContent, *, sources: Mapping[uuid.UUID, Source], language: Language
) -> References:
    """Number every cited passage by first appearance and describe each one.

    They follow on from the document's own numbered references, where it has some: two sources
    marked `[1]` would each be the wrong one."""
    first: dict[uuid.UUID, Citation] = {}
    for runs in run_groups(content):
        for run in runs:
            # A passage quoted from a reference is cited by that reference's own citation.
            if run.citation is not None and run.reference is None:
                first.setdefault(run.citation.chunk_id, run.citation)

    numbers = {
        chunk_id: index for index, chunk_id in enumerate(first, start=_numbered(content) + 1)
    }
    lines = tuple(
        f"[{numbers[chunk_id]}] {describe(citation, sources.get(chunk_id), language)}"
        for chunk_id, citation in first.items()
    )
    return References(numbers=numbers, lines=lines)


def _numbered(content: DocContent) -> int:
    """How many references the document's own bibliography numbers."""
    if content.citation_style is not CitationStyle.IEEE:
        return 0
    return len(references_in(content))


def describe(citation: Citation, source: Source | None, language: Language) -> str:
    """One reference line's text: the source and page, the quoted words, what is gone, and whether
    the source is, or is headed by, a paper known to be retracted.

    **A line always names something, and never presents a quotation as an entry.** A quotation
    names nothing a reader can look up, so where the source is gone the citation's snapshot
    title is used and the line is marked as removed; where even the title is unavailable — a
    citation written before snapshots existed — the quoted words carry the mark instead. Nothing
    is invented to fill either gap, which is the rule every export in this module keeps.
    """
    removed = f" — {EXPORT_SOURCE_REMOVED.resolve(language)}"
    if source is None:
        return f"“{citation.quote}”{removed}"
    page = citation.page if citation.page is not None else source.page
    line = (
        source.title
        if page is None
        else f"{source.title}, {EXPORT_PAGE.resolve(language).format(page)}"
    )
    if source.retracted:
        line = f"{line} — {EXPORT_SOURCE_RETRACTED.resolve(language)}"
    return f"{line}{removed}" if source.removed else line


__all__ = ["References", "Source", "collect", "describe"]
