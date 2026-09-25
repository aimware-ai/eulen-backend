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

from eulen.accounts.copy import EXPORT_PAGE
from eulen.accounts.models import Language
from eulen.workspace.writer_content import Citation, DocContent, ListBlock, ParagraphBlock, Run


@dataclass(frozen=True, slots=True)
class Source:
    """Where one cited passage came from: its document's title, and the passage's page."""

    title: str
    page: int | None = None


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
    """Number every cited passage by first appearance and describe each one."""
    first: dict[uuid.UUID, Citation] = {}
    for runs in _cited_runs(content):
        for run in runs:
            if run.citation is not None:
                first.setdefault(run.citation.chunk_id, run.citation)

    numbers = {chunk_id: index for index, chunk_id in enumerate(first, start=1)}
    lines = tuple(
        f"[{numbers[chunk_id]}] {describe(citation, sources.get(chunk_id), language)}"
        for chunk_id, citation in first.items()
    )
    return References(numbers=numbers, lines=lines)


def _cited_runs(content: DocContent) -> list[tuple[Run, ...]]:
    """Every run sequence that can carry a citation: paragraphs and list items alike."""
    found: list[tuple[Run, ...]] = []
    for block in content.blocks:
        if isinstance(block, ParagraphBlock):
            found.append(block.runs)
        elif isinstance(block, ListBlock):
            found.extend(block.items)
    return found


def describe(citation: Citation, source: Source | None, language: Language) -> str:
    """One reference line's text: the source and page, or the quoted words."""
    if source is None:
        return f"“{citation.quote}”"
    page = citation.page if citation.page is not None else source.page
    if page is None:
        return source.title
    return f"{source.title}, {EXPORT_PAGE.resolve(language).format(page)}"


__all__ = ["References", "Source", "collect", "describe"]
