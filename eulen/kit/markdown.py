"""A Writer draft as Markdown: what `eulen-writer` answers with (§16.2).

The Writer's content is a list of typed blocks, and every one of them has a Markdown form. Its
words are escaped where Markdown would read them as marks, so a draft about `*args` keeps its
asterisk.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Final

from eulen.workspace.writer_content import (
    BibliographyBlock,
    Block,
    CodeBlock,
    DiagramBlock,
    DocContent,
    HeadingBlock,
    ListBlock,
    MathBlock,
    ParagraphBlock,
    Run,
    TableBlock,
)

_MARKS: Final = re.compile(r"([\\`*_\[\]<>$])")
_LINE_MARKS: Final = re.compile(
    r"^(\s*)(#{1,6}(?=\s)|[-+](?=\s)|>|~{3}|(\d{1,9})([.)])(?=\s))", re.M
)


def _words(text: str) -> str:
    return _MARKS.sub(r"\\\1", text)


def _line_start(text: str) -> str:
    """`text` with a mark at the start of a line made plain: `1. ` and `- ` would open a list."""

    def plain(match: re.Match[str]) -> str:
        if match[3] is not None:
            return f"{match[1]}{match[3]}\\{match[4]}"
        return f"{match[1]}\\{match[2]}"

    return _LINE_MARKS.sub(plain, text)


def _run(run: Run) -> str:
    if run.math:
        return f"${run.text}$"
    core = run.text.strip()
    if not core:
        return run.text
    before, after = run.text[: run.text.index(core)], run.text[run.text.index(core) + len(core) :]
    said = _words(core)
    mark = "***" if run.bold and run.italic else "**" if run.bold else "*" if run.italic else ""
    said = f"{mark}{said}{mark}"
    if run.link is not None:
        said = f"[{said}](<{run.link.replace('>', '%3E')}>)"
    return f"{before}{said}{after}"


def _runs(runs: Iterable[Run]) -> str:
    return "".join(_run(run) for run in runs)


def _cell(runs: Iterable[Run]) -> str:
    return " ".join(_runs(runs).replace("|", "\\|").split())


def _fenced(text: str, language: str) -> str:
    longest = max((len(found) for found in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language}\n{text}\n{fence}"


def _table(block: TableBlock) -> str:
    rows = [[_cell(cell) for cell in row] for row in block.rows]
    head = rows.pop(0) if block.header else [""] * len(rows[0])
    lines = [head, ["---"] * len(head), *rows]
    return "\n".join(f"| {' | '.join(line)} |" for line in lines)


def _block(block: Block) -> str:
    match block:
        case HeadingBlock():
            return f"{'#' * block.level} {_words(' '.join(block.text.split()))}"
        case ParagraphBlock():
            return _line_start(_runs(block.runs))
        case ListBlock():
            numbered = block.type == "numbered_list"
            return "\n".join(
                f"{f'{block.start + place}.' if numbered else '-'} {' '.join(_runs(item).split())}"
                for place, item in enumerate(block.items)
            )
        case TableBlock():
            return _table(block)
        case CodeBlock():
            return _fenced(block.text, block.language or "")
        case DiagramBlock():
            return _fenced(block.spec, block.format)
        case MathBlock():
            return f"$$\n{block.tex}\n$$"
        case BibliographyBlock():
            return "\n\n".join(_runs(entry.runs) for entry in block.entries)


def written(content: DocContent) -> str:
    """The whole draft."""
    return "\n\n".join(text for block in content.blocks if (text := _block(block)).strip())


__all__ = ["written"]
