"""An assistant's written report, as a document an export can render (§16.4).

§16.4 exports a Deep Research report, an agent task's study plan or practice questions, and
a Council synthesis to DOCX and PDF. Each is stored as the text the model wrote — Markdown,
because that is how a model organises a long answer — and each renderer takes Writer's
structured `DocContent`. This module is the one conversion between them.

**Parsed by `markdown-it-py`, CommonMark's reference-conformant parser, not by pattern
matching.** A heading, a nested list and a fenced block are exactly the structures a
hand-written splitter gets subtly wrong, and a report is the one artifact a student hands
in.

**A citation becomes structure, and only a verified one.** The text carries §10.12's
`"quote" [n]` markers; each is lifted into a run carrying its `Citation`, so the renderers
number it and list its source the same way a Writer document's citations are listed. A
marker is matched to the message's stored, verified citations by the words it quotes. A
marker with no verified citation behind it is dropped rather than printed — the quoted
words stay, the claim of a source goes — which is §10.12's own degradation (`citations.strip`)
applied to the export.

**A diagram becomes a diagram.** A block fenced `mermaid` or `chart` — the format every
answer is taught (`eulen/inference/prompt.py`) — becomes a `DiagramBlock`, recognised by the
same rule chat uses (`diagrams.fence_format`, `diagrams.fence_closed`), so the export draws
what the student saw drawn and carries as source what they saw as source. A block the
answer never closed stays text: it was cut short, and drawing what survived would show a
different diagram than the one the answer meant.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal

from markdown_it import MarkdownIt
from markdown_it.token import Token

from eulen.knowledge.citations import CITATION_PATTERN
from eulen.workspace import diagrams
from eulen.workspace.writer_content import (
    DIAGRAM_SPEC_CHARACTERS,
    Block,
    Citation,
    DiagramBlock,
    DocContent,
    HeadingBlock,
    ListBlock,
    ParagraphBlock,
    Run,
)

RUN_CHARACTERS: Final = 20_000
"""`Run.text`'s own bound: longer text is split across runs rather than refused."""

_PARSER: Final = MarkdownIt("commonmark")


@dataclass(frozen=True, slots=True)
class StoredCitation:
    """One of the message's `message_citations` rows that verified."""

    quote: str
    chunk_id: uuid.UUID
    page: int | None


def document_from(text: str, citations: Sequence[StoredCitation]) -> DocContent:
    """`text`'s structure as blocks, its verified citations as citation runs."""
    verified = {citation.quote: citation for citation in citations}
    blocks: list[Block] = []
    lines = diagrams.markdown_lines(text)
    tokens = _PARSER.parse(text)
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.type == "heading_open":
            inline = tokens[index + 1]
            level = min(int(token.tag[1:]), 3)
            blocks.append(HeadingBlock(level=level, text=_plain(inline)))
            index += 3
        elif token.type == "paragraph_open":
            runs = _runs(tokens[index + 1], verified)
            if runs:
                blocks.append(ParagraphBlock(runs=runs))
            index += 3
        elif token.type in ("bullet_list_open", "ordered_list_open"):
            index, items = _list_items(tokens, index, verified)
            if items:
                kind: Literal["bullet_list", "numbered_list"] = (
                    "bullet_list" if token.type == "bullet_list_open" else "numbered_list"
                )
                blocks.append(ListBlock(type=kind, items=items))
        elif token.type in ("fence", "code_block", "html_block"):
            content = token.content.rstrip("\n")
            diagram_format = diagrams.fence_format(token.info) if token.type == "fence" else None
            if (
                diagram_format is not None
                and diagrams.fence_closed(token, lines)
                and len(content) <= DIAGRAM_SPEC_CHARACTERS
            ):
                blocks.append(DiagramBlock(format=diagram_format, spec=content))
            elif content:
                blocks.append(ParagraphBlock(runs=_pieces(content)))
            index += 1
        else:
            index += 1
    return DocContent(blocks=tuple(blocks))


def _list_items(
    tokens: list[Token], start: int, verified: dict[str, StoredCitation]
) -> tuple[int, tuple[tuple[Run, ...], ...]]:
    """Every item of the list opening at `start`, nested lists flattened into it.

    Flattened because `ListBlock` is one level deep; a nested item keeps its own text and
    position rather than being lost, which is what matters in a handed-in report.
    """
    depth = 0
    items: list[tuple[Run, ...]] = []
    index = start
    while index < len(tokens):
        token = tokens[index]
        if token.type in ("bullet_list_open", "ordered_list_open"):
            depth += 1
        elif token.type in ("bullet_list_close", "ordered_list_close"):
            depth -= 1
            if depth == 0:
                return index + 1, tuple(items)
        elif token.type == "inline":
            runs = _runs(token, verified)
            if runs:
                items.append(runs)
        index += 1
    return index, tuple(items)


def _plain(inline: Token) -> str:
    return "".join(child.content for child in inline.children or () if child.type != "softbreak")


def _runs(inline: Token, verified: dict[str, StoredCitation]) -> tuple[Run, ...]:
    """An inline token's text as runs: emphasis kept, citation markers lifted."""
    runs: list[Run] = []
    bold = italic = False
    for child in inline.children or ():
        if child.type == "strong_open":
            bold = True
        elif child.type == "strong_close":
            bold = False
        elif child.type == "em_open":
            italic = True
        elif child.type == "em_close":
            italic = False
        elif child.type in ("softbreak", "hardbreak"):
            runs.extend(_pieces(" " if child.type == "softbreak" else "\n"))
        elif child.type in ("text", "code_inline"):
            runs.extend(_cited(child.content, verified, bold=bold, italic=italic))
    return tuple(_merged(runs))


def _cited(
    text: str, verified: dict[str, StoredCitation], *, bold: bool, italic: bool
) -> list[Run]:
    """`text` with each `"quote" [n]` marker replaced by a citation on the words before it."""
    runs: list[Run] = []
    cursor = 0
    for match in CITATION_PATTERN.finditer(text):
        quote = next(
            (value for key, value in match.groupdict().items() if key.startswith("q") and value),
            None,
        )
        marker = text.rfind("[", match.start(), match.end())
        cited_text = text[cursor:marker].rstrip()
        stored = verified.get(quote) if quote is not None else None
        citation = (
            Citation(chunk_id=stored.chunk_id, quote=stored.quote, page=stored.page)
            if stored is not None
            else None
        )
        if cited_text:
            runs.extend(_pieces(cited_text, bold=bold, italic=italic, citation=citation))
        cursor = match.end()
    if cursor < len(text):
        runs.extend(_pieces(text[cursor:], bold=bold, italic=italic))
    return runs


def _merged(runs: list[Run]) -> list[Run]:
    """Adjacent uncited runs with the same emphasis, joined — fewer runs, same document."""
    merged: list[Run] = []
    for run in runs:
        previous = merged[-1] if merged else None
        if (
            previous is not None
            and previous.citation is None
            and run.citation is None
            and (previous.bold, previous.italic) == (run.bold, run.italic)
            and len(previous.text) + len(run.text) <= RUN_CHARACTERS
        ):
            merged[-1] = Run(text=previous.text + run.text, bold=run.bold, italic=run.italic)
        else:
            merged.append(run)
    return merged


def _pieces(
    text: str, *, bold: bool = False, italic: bool = False, citation: Citation | None = None
) -> tuple[Run, ...]:
    """`text` as runs no longer than `Run.text` allows, split before any is built — the
    model validates the bound on construction. The citation stays on the last piece, where
    its number is printed."""
    chunks = [text[start : start + RUN_CHARACTERS] for start in range(0, len(text), RUN_CHARACTERS)]
    return tuple(
        Run(
            text=chunk,
            bold=bold,
            italic=italic,
            citation=citation if position == len(chunks) - 1 else None,
        )
        for position, chunk in enumerate(chunks)
    )


__all__ = ["RUN_CHARACTERS", "StoredCitation", "document_from"]
