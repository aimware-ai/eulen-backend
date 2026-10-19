"""Source text into blocks along its own structure: Python statements, Markdown blocks, and
indented source (§7.6, §7.7, §10.4; `cocoindex/EVALUATION.md` F1).

## Model Experience

**Model-visible text:** none of its own — this module authors no strings. What it decides is
the *units* a text-route upload reaches the model in: every block of a Python, Markdown,
source, configuration or notebook file is drawn here, and `ingestion/chunking.py` packs those
blocks into the passages `knowledge/passages.py` renders and the attachment path inlines. It
is in the registry for the reason `chunking.py` is: a module that decides how much of
somebody else's text reaches the model, and in what pieces, contributes model-visible content
whether or not it wrote any.

**Token effect:** neutral in volume, by construction. Every block is an exact slice and the
blocks laid end to end are the file, so nothing is added or dropped; chunk size stays
`chunking.DEFAULT_CHARACTERS` and the overlap `chunking.DEFAULT_OVERLAP`. What moves is where
a chunk ends — between definitions rather than at blank lines — and kept indentation counts
toward the same character target, so a source passage holds slightly fewer words of code.

**KV cache effect:** none directly. Passages enter region B after the stable prefix (§32.29),
and an inlined attachment is rendered identically on every turn of its thread, since a file
is divided the same way each time it is read.

---

**A block boundary is where the file's own structure has one.** The text route used to divide
everything on blank lines, so a function, a class or a fenced block holding a blank line
became several blocks the packer could place in different chunks — and a definition split
over two chunks is quotable from neither as a whole and retrieved as half of itself. Here a
definition is one block while it fits a chunk, and only a definition longer than a chunk is
divided, at its header and then at the statements its body holds. Measured with this module
on the evaluation's corpus definitions (§32.98), the share of units of at most 1,400
characters kept whole in one chunk rose from 94.3 % to 100 % (759 standard-library
definitions) and from 90.6 % to 100 % (647 fenced blocks in 113 Markdown files).

**Every block is an exact slice of the source, indentation and line ends included**
(`BlockKind.PREFORMATTED`). Laid end to end, the blocks are the file; nothing is stripped from
the start of a line, because a Python body re-indented to column zero, or a YAML key moved to
the top level, is a different program or a different document.

**Read, never run** (§7.6's `READ_AS_TEXT_NEVER_EXECUTED`). Python is read by the standard
library's tokenizer, which lexes and evaluates nothing; Markdown by `markdown-it-py`, already a
dependency. Both are single-pass readers chosen over the heavier alternatives by measurement:
`ast` needed 344 MiB for 4 MiB of source and 375 MiB for a 1 MiB list literal, where
`tokenize` read 25 MiB of ordinary source in 3.4 s within 100 MiB. Markdown's inline stage is
not run at all — boundaries need only the block structure, and inline parsing is where
`markdown-it-py` is super-linear (a run of `[` took 6 s at 256 KiB).

**Only a file of a size people write is read for its structure**
(`MAXIMUM_STRUCTURED_CHARACTERS`); a longer one is read as indented source, which keeps every
line where it was. A file either reader refuses — a tokenizer error, an unclosed string — is
read the same way: structure is an improvement on a correct read, never a precondition for one.

**Native, not the `cocoindex` package**, whose tree-sitter build reads 39 languages and aborts
the interpreter on a 303-byte Markdown block quote (`EVALUATION.md` F2, H1). Adopting it waits
on a process boundary that can contain such an abort.
"""

from __future__ import annotations

import io
import re
import tokenize
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from markdown_it import MarkdownIt

from eulen.knowledge.ingestion.parsers import BlockKind, ParsedBlock, TextSyntax

MAXIMUM_STRUCTURED_CHARACTERS: Final = 1_048_576
"""The longest Python or Markdown file read for its structure, in characters.

Both readers cost what the file's *tokens* cost, not what its bytes do, and a file at the
25 MiB upload cap is generated rather than written. `markdown-it-py` keeps a token per block:
at 25 MiB a file of fenced blocks peaked at 2.1 GB and one of short paragraphs at 827 MiB. The
tokenizer took 36 s over a 25 MiB one-line statement and 22 s over a 25 MiB list literal,
where reading the same files as indented source takes about a second. At 1 MiB the worst
measured shape of either costs 1.1 s and stays under 100 MiB, inside what the text route
already used for the largest file it accepts (290 MiB).
"""

MARKDOWN_MIME: Final = "text/markdown"
SOURCE_MIME: Final = "text/x-source"
"""The two accepted types (`registry.ACCEPTED_TYPES`) whose text has a structure to follow."""

_LINE: Final = re.compile(r"[^\n]*\n|[^\n]+")
"""A line with its own `\\n`, cut at `\\n` alone — how `tokenize` numbers rows. A form feed or
a lone `\\r` is part of the line it sits on, as it is to the tokenizer."""

_MARKDOWN_LINE: Final = re.compile(r"[^\r\n]*(?:\r\n?|\n)|[^\r\n]+")
"""A line as `markdown-it-py` numbers it: it normalises `\\r\\n` and `\\r` to `\\n` first."""


def syntax_for(mime: str, filename: str | None) -> TextSyntax:
    """The structure a text-route file is read along, from its accepted type and its name.

    The MIME type is the sniffed, verified one and decides Markdown on its own. Python shares
    `text/x-source` with every other language, so only the name can tell it apart; a file
    whose name was lost or cut short is read as source, which is what it is.
    """
    if mime == MARKDOWN_MIME:
        return TextSyntax.MARKDOWN
    if mime == SOURCE_MIME:
        if filename is not None and filename.strip().lower().endswith(".py"):
            return TextSyntax.PYTHON
        return TextSyntax.SOURCE
    return TextSyntax.PROSE


def structured_blocks(
    text: str, syntax: TextSyntax, *, target_characters: int
) -> tuple[ParsedBlock, ...]:
    """`text` as exact, preformatted slices along `syntax`'s structure.

    `target_characters` is the chunk target: a Python definition at or under it stays one
    block, and only a longer one is divided. `TextSyntax.PROSE` has no structure to follow
    here and is the caller's to read.
    """
    if syntax is TextSyntax.PROSE:
        raise ValueError("prose has no structure to follow; it is read as paragraphs")
    if len(text) > MAXIMUM_STRUCTURED_CHARACTERS:
        return source_blocks(text)
    if syntax is TextSyntax.PYTHON:
        try:
            return _python_blocks(text, target_characters)
        except (tokenize.TokenError, SyntaxError):
            # The tokenizer refuses what Python would refuse — an unclosed bracket or string,
            # inconsistent indentation, more nesting than the interpreter allows — and a file
            # Python would not run is still a file a student can ask about.
            return source_blocks(text)
    if syntax is TextSyntax.MARKDOWN:
        return _markdown_blocks(text)
    return source_blocks(text)


def source_blocks(text: str) -> tuple[ParsedBlock, ...]:
    """Blank-line blocks that keep their indentation: each runs from a line after a blank
    one to the next such line, the blank lines between them included."""
    lines = _LINE.findall(text)
    starts = [
        index
        for index, line in enumerate(lines)
        if line.strip() and (index == 0 or not lines[index - 1].strip())
    ]
    return _slices(lines, [(start, BlockKind.PREFORMATTED) for start in starts])


@dataclass(frozen=True, slots=True)
class _Statement:
    """One logical line of Python: where it starts and how deep it is indented."""

    row: int
    """Zero-based, as an index into the file's lines."""
    column: int
    depth: int
    decorator: bool


def _python_blocks(text: str, target: int) -> tuple[ParsedBlock, ...]:
    lines = _LINE.findall(text)
    statements: list[_Statement] = []
    comments: dict[int, int] = {}
    depth = 0
    at_line_start = True
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        kind = token.type
        if kind == tokenize.INDENT:
            depth += 1
        elif kind == tokenize.DEDENT:
            depth -= 1
        elif kind == tokenize.NEWLINE:
            at_line_start = True
        elif kind == tokenize.COMMENT:
            if at_line_start:
                comments[token.start[0] - 1] = token.start[1]
        elif kind in (tokenize.NL, tokenize.ENDMARKER):
            continue
        elif at_line_start:
            statements.append(
                _Statement(
                    row=token.start[0] - 1,
                    column=token.start[1],
                    depth=depth,
                    decorator=kind == tokenize.OP and token.string == "@",
                )
            )
            at_line_start = False

    # Row 0 opens the file whatever follows it: a module's opening comment or shebang, set off
    # from the first statement by a blank line, is a block of its own rather than lost.
    starts: list[int] = [0]
    _units(lines, statements, comments, 0, len(statements), 0, len(lines), target, starts)
    return _slices(lines, [(start, BlockKind.PREFORMATTED) for start in sorted(set(starts))])


def _units(
    lines: Sequence[str],
    statements: Sequence[_Statement],
    comments: dict[int, int],
    first: int,
    last: int,
    floor: int,
    stop: int,
    target: int,
    starts: list[int],
) -> None:
    """Record where each unit among `statements[first:last]` starts, dividing the long ones.

    A unit is one statement at the shallowest depth of the range together with everything
    indented under it, and with the decorators above a definition and the comments written
    directly over it at its own column — the lines a reader takes as part of it. The range
    occupies rows `floor` to `stop`: `floor` is the first row a unit may claim, so a comment
    is never lifted out of the header above, and `stop` is where the last unit ends.
    """
    if first >= last:
        return
    depth = min(statement.depth for statement in statements[first:last])
    heads = [
        index
        for index in range(first, last)
        if statements[index].depth == depth
        and not (
            index > first
            and statements[index - 1].depth == depth
            and statements[index - 1].decorator
        )
    ]
    rows = [_lifted(statements[index], comments, floor) for index in heads]
    starts.extend(rows)
    ends = [*rows[1:], stop]
    for head, row, end, following in zip(heads, rows, ends, [*heads[1:], last], strict=True):
        size = sum(len(line) for line in lines[row:end])
        body = next(
            (index for index in range(head + 1, following) if statements[index].depth > depth),
            None,
        )
        if size > target and body is not None:
            # Longer than a chunk: the header is a unit of its own and so is each statement of
            # the body, and the packer puts as many of them together as one chunk holds.
            _units(lines, statements, comments, body, following, row + 1, end, target, starts)


def _lifted(statement: _Statement, comments: dict[int, int], floor: int) -> int:
    """`statement`'s first row, moved up over the comment lines directly above it at its own
    column — a comment written over a definition is about that definition."""
    row = statement.row
    while row - 1 >= floor and comments.get(row - 1) == statement.column:
        row -= 1
    return row


def _markdown_blocks(text: str) -> tuple[ParsedBlock, ...]:
    # Constructed per call rather than shared: a parser instance holds mutable rule state,
    # and extraction runs on worker threads.
    parser = MarkdownIt("commonmark").disable(["inline", "text_join"])
    lines = _MARKDOWN_LINE.findall(text)
    kinds: dict[int, BlockKind] = {}
    for token in parser.parse(text):
        if token.level != 0 or token.map is None or token.map[0] in kinds:
            continue
        if token.type == "heading_open":
            kinds[token.map[0]] = BlockKind.HEADING
        elif token.type == "paragraph_open":
            kinds[token.map[0]] = BlockKind.TEXT
        else:
            kinds[token.map[0]] = BlockKind.PREFORMATTED
    starts = sorted(kinds.items())
    first_content = next((index for index, line in enumerate(lines) if line.strip()), None)
    if first_content is not None and (not starts or first_content < starts[0][0]):
        # Lines no token claims — link reference definitions, which CommonMark consumes
        # without emitting a block — still belong to the file.
        starts.insert(0, (first_content, BlockKind.PREFORMATTED))
    return _slices(lines, starts)


def _slices(
    lines: Sequence[str], starts: Sequence[tuple[int, BlockKind]]
) -> tuple[ParsedBlock, ...]:
    """The blocks that begin at each start and run to the next — exact text, nothing dropped
    but the blank lines before the first."""
    blocks: list[ParsedBlock] = []
    for (start, kind), following in zip(
        starts, [*(start for start, _ in starts[1:]), len(lines)], strict=True
    ):
        body = "".join(lines[start:following])
        if body.strip():
            blocks.append(ParsedBlock(text=body, kind=kind))
    return tuple(blocks)


__all__ = [
    "MARKDOWN_MIME",
    "MAXIMUM_STRUCTURED_CHARACTERS",
    "SOURCE_MIME",
    "source_blocks",
    "structured_blocks",
    "syntax_for",
]
