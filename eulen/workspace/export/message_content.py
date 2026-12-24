"""An assistant's written report, as a document an export can render (§16.4).

§16.4 exports a Deep Research report, an agent task's study plan or practice questions, and
a Council synthesis to DOCX and PDF. Each is stored as the text the model wrote — Markdown,
because that is how a model organises a long answer — and each renderer takes Writer's
structured `DocContent`. This module is the one conversion between them.

**Parsed by `markdown-it-py`, CommonMark's reference-conformant parser, not by pattern
matching.** A heading, a nested list and a fenced block are exactly the structures a
hand-written splitter gets subtly wrong, and a report is the one artifact a student hands
in.

**Nothing the report said is dropped, and nothing it did not say is invented.** Every
inline this parser produces becomes runs: emphasis, code, link text *and its address*, an
image's alternative text, a table's cells, a formula's TeX, and a fenced block as the code it is.
The document is bounded — `DocContent` refuses a report larger than its schema allows — so
every bound is met by *splitting* to it rather than by refusing: a long paragraph becomes
consecutive paragraphs, a long list consecutive lists that continue each other's numbering,
an over-long heading the paragraph it is. A report whose export failed because of its own
size failed permanently, because the same text produces the same refusal.

**A citation becomes structure, and only a verified one.** The text carries §10.12's
`"quote" [n]` markers; each is lifted into a run carrying its `Citation`, so the renderers
number it and list its source the same way a Writer document's citations are listed. The
markers are read by the parser verification used (`citations.markers`), so a run of numbers,
`[2]–[4]`, is one marker naming several sources, and a bracket in code is the code's. Each is
matched to the message's stored, verified citations by the words it quotes, compared the way
verification compared them (`knowledge.text.comparable`) so a quotation the answer wrapped
across a line still matches, and by its number: two ingested copies of a paper carry the same
sentence, so the same words under two numbers are two sources. A marker with no verified row
left is dropped rather than printed — the quoted words stay, the claim of a source goes —
which is §10.12's own degradation (`citations.strip_all`) applied to the export, and so is one
in a heading, which has nowhere to carry a source.

**A reference list's labels take the export's numbers.** An answer may end with its own
numbered list — `[4] A. Author, "Title," …` — whose labels are the answer's passage numbers
(`citations.REFERENCE_LABEL`, kept by `citations.strip_bare` where they are proved). The export
numbers sources by first citation instead (`export/references.py`), so a label left as written
would name as [4] the source the body beside it cites as [1]. Each label whose number a
quotation in this answer carries is therefore rewritten to the number the renderer prints for
that quotation's source, and dropped where that source has no number here — the same
degradation its in-text marker got. A label no quotation carries is the report's own text and
stays as written.

**A diagram becomes a diagram.** A block fenced `mermaid` or `chart` — the format every
answer is taught (`eulen/inference/prompt.py`) — becomes a `DiagramBlock`, recognised by the
same rule chat uses (`diagrams.fence_format`, `diagrams.fence_closed`), so the export draws
what the student saw drawn and carries as source what they saw as source. A block the
answer never closed stays text: it was cut short, and drawing what survived would show a
different diagram than the one the answer meant.

**A formula is what is written between `$$` and `$$`, or `\\(` and `\\)`, or `\\[` and `\\]`**, the
rule chat typesets by (`eulen-frontend`'s `features/answer/math.ts`): a single dollar is a price.
Markdown reads `\\(` as an escaped bracket and a formula's own `\\,` as an escaped comma, so the
delimiters are made one kind first (`_one_delimiter`) and a formula is lifted out before
Markdown's escapes are read.
"""

from __future__ import annotations

import re
import uuid
from bisect import bisect_right
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from itertools import accumulate
from typing import Any, Final, Literal

from markdown_it import MarkdownIt
from markdown_it.rules_block import StateBlock
from markdown_it.rules_inline import StateInline
from markdown_it.token import Token
from mdit_py_plugins.dollarmath.index import math_block_dollar, math_inline_dollar

from eulen.knowledge import text as text_tools
from eulen.knowledge.citations import REFERENCE_LABEL, extract, markers
from eulen.knowledge.citations import Citation as AnswerCitation
from eulen.services import diagrams
from eulen.workspace.writer_content import (
    DIAGRAM_SPEC_CHARACTERS,
    MAX_CITATION_QUOTE,
    MAX_CODE_LANGUAGE,
    MAX_CODE_TEXT,
    MAX_DOC_BLOCKS,
    MAX_FORMULA,
    MAX_HEADING_TEXT,
    MAX_LIST_ITEMS,
    MAX_PARAGRAPH_RUNS,
    MAX_RUN_TEXT,
    MAX_TABLE_COLUMNS,
    MAX_TABLE_ROWS,
    BibliographyBlock,
    Block,
    Citation,
    CodeBlock,
    DiagramBlock,
    DocContent,
    HeadingBlock,
    ListBlock,
    MathBlock,
    ParagraphBlock,
    Row,
    Run,
    TableBlock,
    citations_in,
    link_destination,
    table_text,
)

RUN_CHARACTERS: Final = MAX_RUN_TEXT
"""`Run.text`'s own bound: longer text is split across runs rather than refused."""

_dollar_math: Final = math_inline_dollar(allow_double=True)


def _inline_formula(state: StateInline, silent: bool) -> bool:
    """`$$…$$` within a line. A single dollar is text, so prices are never read as a formula."""
    return state.src.startswith("$$", state.pos) and _dollar_math(state, silent)


_dollar_block: Final = math_block_dollar(allow_labels=False)


def _block_formula(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    """`$$…$$` on its own. A line that starts in one formula and ends in another is a sentence."""
    line = state.src[state.bMarks[start] : state.eMarks[start]]
    return line.count("$$") <= 2 and _dollar_block(state, start, end, silent)


def _parser() -> MarkdownIt:
    """CommonMark, with the tables and formulas an answer is written with."""
    parser = MarkdownIt("commonmark").enable("table")
    parser.inline.ruler.before("escape", "math_inline", _inline_formula)
    parser.block.ruler.before("fence", "math_block", _block_formula)
    return parser


_PARSER: Final = _parser()

_WITHIN: Final = r"(?:(?!\n[ \t]*\n)[\s\S])+?"
"""Anything up to the end of the paragraph, which no formula or inline code crosses."""

_FORMULA: Final = r"(?:(?!\n[ \t]*\n|(?<!\\)\\[(\[])[\s\S])+?"
"""The same, up to where another bracketed formula opens."""

_DELIMITED: Final = re.compile(
    r"^ {0,3}(?P<fence>`{3,}|~{3,})[\s\S]*?(?:^ {0,3}(?P=fence)[`~]*[ \t]*$|\Z)"
    rf"|(?<!`)(?P<ticks>`+)(?!`){_WITHIN}(?<!`)(?P=ticks)(?!`)"
    rf"|\$\${_WITHIN}\$\$"
    r"|\\\\"
    rf"|\\\((?P<inline>{_FORMULA})\\\)"
    rf"|\\\[(?P<display>{_FORMULA})\\\]",
    re.MULTILINE,
)
"""Code, `$$` formulas and an escaped backslash, each read past, and then the two bracketed
forms of a formula. The first alternative that matches wins, so a bracket in code is code."""

_FORMULA_SIGN: Final = re.compile(r"[\\^_={}+<>*/]|^\s*[A-Za-z]\s*$")
"""What tells `\\(x^2\\)` from an escaped bracket around words, `\\[see note\\]`, or a number."""


def _one_delimiter(text: str) -> str:
    """`text` with its bracketed formulas written between `$$`, at the same length."""

    def written(match: re.Match[str]) -> str:
        tex = match["inline"] or match["display"]
        if tex is None or "$$" in tex or _FORMULA_SIGN.search(tex) is None:
            return match[0]
        return f"$${tex}$$"

    return _DELIMITED.sub(written, text)


@dataclass(frozen=True, slots=True)
class StoredCitation:
    """One of the message's `message_citations` rows that verified."""

    quote: str
    chunk_id: uuid.UUID
    page: int | None


@dataclass(slots=True)
class _Verified:
    """The message's verified citations, each source of a quotation available to one number.

    Grouped by the comparable form of the quote — the form verification itself compared
    (`knowledge.text.comparable`, NFC and collapsed whitespace), so a quotation the answer
    wrapped over a line break still matches the row that checked out. Within a group the
    sources are handed out in the order they were supplied — the message's own citation order,
    as `chat.service` reads it — so the first number beside a quotation gets the first source
    stored for it. Two sources of one quote are told apart only by that order, which is why
    the caller reads them in one. A quotation repeated under the same number names the same
    source again, whether its writer stored the repeat or not (`chat.service.citation_markers`).
    """

    _available: dict[str, list[StoredCitation]] = field(default_factory=dict)
    _taken: dict[tuple[str, int], StoredCitation | None] = field(default_factory=dict)

    labels: frozenset[int] = frozenset()
    """The answer's passage numbers a quotation carries: the reference labels the export
    renumbers. Empty for an answer with no verified citation, whose numbers are all its own."""

    passages: dict[int, uuid.UUID] = field(default_factory=dict)
    """The source each of the answer's passage numbers turned out to name, as its markers were
    matched to their stored rows."""

    relabelled: bool = False
    """Whether any label was set aside for renumbering."""

    @classmethod
    def of(cls, citations: Sequence[StoredCitation], text: str = "") -> _Verified:
        available: dict[str, list[StoredCitation]] = {}
        for citation in citations:
            rows = available.setdefault(text_tools.comparable(citation.quote), [])
            if all(row.chunk_id != citation.chunk_id for row in rows):
                rows.append(citation)
        labels = frozenset(found.index for found in extract(text)) if citations else frozenset()
        return cls(_available=available, labels=labels)

    def take(self, citation: AnswerCitation) -> StoredCitation | None:
        """The stored citation `citation` was verified as, or `None` where none is left."""
        quote = text_tools.comparable(citation.quote)
        key = (quote, citation.index)
        if key not in self._taken:
            rows = self._available.get(quote)
            self._taken[key] = found = rows.pop(0) if rows else None
            if found is not None:
                self.passages.setdefault(citation.index, found.chunk_id)
        return self._taken[key]


@dataclass(frozen=True, slots=True)
class _Piece:
    """One stretch of an inline token's text, and the formatting it sits under."""

    text: str
    bold: bool
    italic: bool
    link: str | None
    breaks: bool = False
    """Whether this is a soft line break: a space as rendered, the start of a line as written."""
    literal: bool = False
    """Whether this is inline code or a formula, where a bracketed number is its own."""
    math: bool = False
    """Whether this is a formula's TeX."""


def document_from(text: str, citations: Sequence[StoredCitation]) -> DocContent:
    """`text`'s structure as blocks, its verified citations as citation runs."""
    text = _one_delimiter(text)
    verified = _Verified.of(citations, text)
    _, blocks = _blocks(_PARSER.parse(text), 0, verified, diagrams.markdown_lines(text))
    if verified.relabelled:
        # Numbered from the document as it will be bounded, because that is what the renderer
        # numbers; written before the bounding that is kept, so no label is cut by its splitting.
        blocks = _relabelled(blocks, _label_numbers(_bounded(blocks), verified.passages))
    return DocContent(blocks=tuple(_bounded(blocks)))


def _blocks(
    tokens: list[Token], index: int, verified: _Verified, lines: Sequence[str]
) -> tuple[int, list[Block]]:
    """The blocks from `index` to the end of the list item it stands in, or of the text."""
    blocks: list[Block] = []
    while index < len(tokens) and tokens[index].type != "list_item_close":
        token = tokens[index]
        if token.type == "heading_open":
            level = min(int(token.tag[1:]), 3)
            runs = _runs(tokens[index + 1], verified)
            heading = "".join(f"$${run.text}$$" if run.math else run.text for run in runs).strip()
            if len(heading) <= MAX_HEADING_TEXT:
                blocks.append(HeadingBlock(level=level, text=heading))
            else:
                # Not a heading any more, but every word of it — and a report is not failed
                # over the length of one of its own titles.
                blocks.extend(_paragraphs(runs))
            index += 3
        elif token.type == "paragraph_open":
            runs = _runs(tokens[index + 1], verified)
            if len(runs) == 1 and runs[0].math and runs[0].citation is None:
                blocks.append(MathBlock(tex=runs[0].text))
            else:
                blocks.extend(_paragraphs(runs))
            index += 3
        elif token.type in _LISTS:
            index, listed = _list(tokens, index, verified, lines)
            blocks.extend(listed)
        elif token.type == "table_open":
            index, table = _table(tokens, index, verified)
            blocks.extend(table)
        else:
            if token.type in _WHOLE:
                blocks.extend(_whole_blocks(token, lines))
            index += 1
    return index, blocks


def _list(
    tokens: list[Token], index: int, verified: _Verified, lines: Sequence[str]
) -> tuple[int, list[Block]]:
    """The list opening at `index`, and the index after it.

    `ListBlock` is one level deep and holds words alone. So what follows an item's words inside
    it — a list of its own, a table, a diagram — ends the list there and keeps its place, and the
    list goes on after it from the number it had reached. An item written as several paragraphs —
    a blank line between them — stays *one* item, its paragraphs joined by the line break that
    separated them, rather than becoming bullets the report never wrote.
    """
    kind = _LISTS[tokens[index].type]
    # `markdown-it` omits the attribute for a list beginning at 1, and `0.` is a real start that
    # is falsy — so absence is `None` and nothing else.
    declared = tokens[index].attrGet("start")
    number = int(declared) if declared is not None else 1
    blocks: list[Block] = []
    items: list[tuple[Run, ...]] = []
    index += 1
    while tokens[index].type == "list_item_open":
        words: list[Run] = []
        while tokens[index].type not in _AFTER_WORDS:
            if tokens[index].type == "inline" and (runs := _runs(tokens[index], verified)):
                words += [Run(text="\n"), *runs] if words else runs
            index += 1
        index, inside = _blocks(tokens, index, verified, lines)
        if not words and inside and isinstance(inside[0], MathBlock):
            # An item that opens with a formula is that formula, beside its number.
            words.append(Run(text=inside[0].tex, math=True))
            del inside[0]
        items.append(tuple(words))
        if inside:
            blocks += [*_lists(kind, items, start=number), *inside]
            number += len(items)
            items = []
        index += 1
    return index + 1, [*blocks, *_lists(kind, items, start=number)]


def editable(content: DocContent, *, diagram_max_characters: int) -> dict[str, Any]:
    """`content` in the form Writer accepts from a client, for `writer.create_document`.

    A diagram whose specification is not valid becomes its source, as the conversation shows it,
    rather than refusing the whole document. Dumped here, not by `writer_content.serialise`: that
    keeps only the fields a client sent, and a block built in code never set its `type`.
    """
    blocks: list[Block] = []
    for block in content.blocks:
        if isinstance(block, DiagramBlock):
            try:
                diagrams.validate(block.format, block.spec, max_characters=diagram_max_characters)
            except diagrams.DiagramValidationError:
                blocks.append(CodeBlock(language=block.format, text=block.spec))
                continue
        blocks.append(block)
    return DocContent(blocks=tuple(_bounded(blocks))).model_dump(mode="json", exclude_none=True)


def _table(tokens: list[Token], start: int, verified: _Verified) -> tuple[int, list[Block]]:
    """The table opening at `start`, and the index after it.

    Longer than a block holds, it goes on in another under the same header. Wider than one holds,
    it is kept as its words, a row to a line.
    """
    rows: list[list[tuple[Run, ...]]] = []
    index = start
    while tokens[index].type != "table_close":
        if tokens[index].type == "tr_open":
            rows.append([])
        elif tokens[index].type == "inline":
            rows[-1].append(_cell(_runs(tokens[index], verified)))
        index += 1
    header, *body = [tuple(row) for row in rows]
    if len(header) > MAX_TABLE_COLUMNS:
        text = "\n".join("\t".join("".join(r.text for r in cell) for cell in row) for row in rows)
        return index + 1, _paragraphs(_plain_runs(text))
    size = MAX_TABLE_ROWS - 1
    return index + 1, [
        TableBlock(rows=(header, *body[at : at + size])) for at in range(0, max(len(body), 1), size)
    ]


def _cell(runs: tuple[Run, ...]) -> tuple[Run, ...]:
    """`runs` as a cell, whose words are kept without their formatting past a cell's bound."""
    if len(runs) <= MAX_PARAGRAPH_RUNS:
        return runs
    return _plain_runs("".join(run.text for run in runs))


_WHOLE: Final = frozenset({"fence", "code_block", "html_block", "math_block"})
"""The tokens that are a whole block on their own."""

_LISTS: Final[Mapping[str, Literal["bullet_list", "numbered_list"]]] = {
    "bullet_list_open": "bullet_list",
    "ordered_list_open": "numbered_list",
}
"""The tokens that open a list, and the block each becomes."""

_AFTER_WORDS: Final = frozenset({*_WHOLE, *_LISTS, "table_open", "list_item_close"})
"""The tokens that end a list item's own words."""


def _whole_blocks(token: Token, lines: Sequence[str]) -> list[Block]:
    """A block written whole: a formula, a diagram, or code. Raw HTML is its text."""
    content = token.content.strip() if token.type == "math_block" else token.content.rstrip("\n")
    if not content:
        return []
    if token.type == "math_block":
        if len(content) <= MAX_FORMULA:
            return [MathBlock(tex=content)]
        return _code(content, "tex")
    if token.type == "html_block":
        return _paragraphs(_plain_runs(content))
    diagram_format = diagrams.fence_format(token.info) if token.type == "fence" else None
    if (
        diagram_format is not None
        and diagrams.fence_closed(token, lines)
        and len(content) <= DIAGRAM_SPEC_CHARACTERS
    ):
        return [DiagramBlock(format=diagram_format, spec=content)]
    language = next(iter(token.info.split()), "")
    return _code(content, language if len(language) <= MAX_CODE_LANGUAGE else "")


def _code(text: str, language: str) -> list[Block]:
    """`text` as code, in as many blocks as its length needs, each ending at a line's end where
    one is in reach."""
    blocks: list[Block] = []
    while text:
        end = len(text)
        if end > MAX_CODE_TEXT:
            end = text.rfind("\n", 1, MAX_CODE_TEXT) + 1 or MAX_CODE_TEXT
        blocks.append(CodeBlock(language=language or None, text=text[:end].removesuffix("\n")))
        text = text[end:]
    return blocks


def _inline_pieces(inline: Token) -> list[_Piece]:
    """`inline`'s children as text under the emphasis and link each sits in.

    Every child that carries text contributes it — a soft break as the space it renders
    as, alt text as the words a reader without the picture gets, raw inline HTML as the
    text the block form is also carried as. A link that shows nothing contributes its own
    address, so `[](https://…)` is a paragraph carrying a reference rather than no
    paragraph at all.
    """
    pieces: list[_Piece] = []
    bold = italic = False
    link: str | None = None
    unshown: str | None = None
    for child in inline.children or ():
        if child.type == "strong_open":
            bold = True
        elif child.type == "strong_close":
            bold = False
        elif child.type == "em_open":
            italic = True
        elif child.type == "em_close":
            italic = False
        elif child.type == "link_open":
            link = _address(child)
            unshown = link
        elif child.type == "link_close":
            if unshown is not None:
                pieces.append(_Piece(unshown, bold, italic, unshown))
            link = None
            unshown = None
        elif child.type == "text" or child.type == "code_inline" or child.type == "html_inline":
            if child.content:
                literal = child.type == "code_inline"
                pieces.append(_Piece(child.content, bold, italic, link, literal=literal))
                unshown = None
        elif child.type == "math_inline_double":
            tex = child.content.strip()
            if 0 < len(tex) <= MAX_FORMULA:
                pieces.append(_Piece(tex, bold, italic, None, literal=True, math=True))
            else:
                pieces.append(_Piece(f"$${child.content}$$", bold, italic, link, literal=True))
            unshown = None
        elif child.type == "softbreak":
            pieces.append(_Piece(" ", bold, italic, link, breaks=True))
            unshown = None
        elif child.type == "hardbreak":
            pieces.append(_Piece("\n", bold, italic, link))
            unshown = None
        elif child.type == "image":
            # The picture itself is not in the document model, so what survives is what a
            # reader without it gets: the alternative text, or the title, or — where the
            # report gave neither — the address the picture came from, so an image-only
            # paragraph is a reference rather than nothing at all.
            address = link_destination(_attribute(child, "src"))
            text = child.content or _attribute(child, "title") or address
            if text:
                pieces.append(_Piece(text, bold, italic, link or address))
                unshown = None
    return pieces


def _address(link: Token) -> str | None:
    """A `link_open`'s destination, or `None` where it has none."""
    return _attribute(link, "href")


def _attribute(token: Token, name: str) -> str | None:
    """`token`'s attribute `name` as text, or `None` where it has none."""
    value = token.attrGet(name)
    return str(value) if value else None


def _runs(inline: Token, verified: _Verified) -> tuple[Run, ...]:
    """An inline token's text as runs: emphasis and links kept, citation markers lifted."""
    pieces = _inline_pieces(inline)
    ends = list(accumulate(len(piece.text) for piece in pieces))
    prose = _prose(pieces)
    labels = deque(_labels(prose, verified.labels))
    runs: list[Run] = []
    for start, end, stored in _cited_spans(prose, verified):
        opening = len(runs)
        cursor = start
        while labels and labels[0][1] <= end:
            label_start, label_end, number = labels.popleft()
            if label_start < cursor:
                continue
            runs.extend(_runs_between(pieces, ends, cursor, label_start))
            written = _runs_between(pieces, ends, label_start, label_end)[0]
            runs.append(written.model_copy(update={"text": _LABEL_SLOT.format(number)}))
            verified.relabelled = True
            cursor = label_end
        runs.extend(_runs_between(pieces, ends, cursor, end))
        citations = [citation for row in stored if (citation := _citation(row)) is not None]
        if citations and len(runs) > opening:
            runs[-1] = runs[-1].model_copy(update={"citation": citations[0]})
            # A run cites one source, so the others a marker names follow it, each on a space:
            # the editor drops a run with no text, and its source with it.
            runs.extend(Run(text=" ", citation=citation) for citation in citations[1:])
    return tuple(_merged(runs))


def _prose(pieces: Sequence[_Piece]) -> str:
    """The pieces' joined text as its numbers are read: a soft break the line break it was
    written as, and code and formulas blanked out, because a number in one is its own."""
    return "".join(
        "_" * len(piece.text) if piece.literal else "\n" if piece.breaks else piece.text
        for piece in pieces
    )


_LABEL_SLOT: Final = "\x00{:08d}\x00"
"""A reference label set aside until the document's numbering is known: the answer's passage
number between two NULs. A NUL cannot come from the report — CommonMark replaces it before
parsing — so nothing else in a run can be read as one; and the slot is never shorter than the
label that replaces it, so writing the label cannot push a run past its bound."""

_LABEL_SLOT_PATTERN: Final = re.compile("\x00(\\d+)\x00([^\\S\\n]*)")


def _labels(prose: str, wanted: frozenset[int]) -> list[tuple[int, int, int]]:
    """The reference labels in `prose` to renumber: `(start, end, number)`.

    Read as `citations.strip_bare` reads them — a number at the start of a line with an entry
    after it; a list item's own marker is already gone, so its label starts its text. Only a
    number in `wanted` is one of the answer's passage numbers.
    """
    return [
        (*match.span("label"), number)
        for match in REFERENCE_LABEL.finditer(prose)
        if (number := int(match.group("index"))) in wanted
    ]


def _label_numbers(blocks: Sequence[Block], passages: Mapping[int, uuid.UUID]) -> dict[int, int]:
    """The export's number for each of the answer's passage numbers, where its source is cited
    in `blocks` — numbered exactly as `export/references.collect` numbers the document."""
    order: dict[uuid.UUID, int] = {}
    for citation in citations_in(DocContent(blocks=tuple(blocks))):
        order.setdefault(citation.chunk_id, len(order) + 1)
    return {number: order[chunk_id] for number, chunk_id in passages.items() if chunk_id in order}


def _relabelled(blocks: Sequence[Block], numbers: Mapping[int, int]) -> list[Block]:
    """`blocks` with every label slot written: the export's number, or nothing — with the
    space after it — where its source has none."""

    def label(match: re.Match[str]) -> str:
        number = numbers.get(int(match.group(1)))
        return f"[{number}]{match.group(2)}" if number is not None else ""

    def written(runs: tuple[Run, ...]) -> tuple[Run, ...]:
        rewritten = tuple(
            run.model_copy(update={"text": _LABEL_SLOT_PATTERN.sub(label, run.text)})
            for run in runs
        )
        kept = tuple(run for run in rewritten if run.text or run.citation is not None)
        return kept or rewritten[:1]

    result: list[Block] = []
    for block in blocks:
        if isinstance(block, HeadingBlock):
            text = _LABEL_SLOT_PATTERN.sub(label, block.text)
            result.append(block.model_copy(update={"text": text}))
        elif isinstance(block, ParagraphBlock):
            result.append(block.model_copy(update={"runs": written(block.runs)}))
        elif isinstance(block, ListBlock):
            result.append(
                block.model_copy(update={"items": tuple(written(item) for item in block.items)})
            )
        elif isinstance(block, TableBlock):
            rows: tuple[Row, ...] = tuple(
                tuple(written(cell) for cell in row) for row in block.rows
            )
            result.append(block.model_copy(update={"rows": rows}))
        else:
            result.append(block)
    return result


def _cited_spans(prose: str, verified: _Verified) -> list[tuple[int, int, list[StoredCitation]]]:
    """`prose` as the spans that are kept, each with the sources of the quotation it ends in.

    **The marker itself is dropped, from every span.** The number a reader sees is printed
    by the renderer from the citation (`export/references.py`), so keeping the written one
    would number the source twice and disagree with the bibliography whenever the answer's
    own numbering is not the export's. A marker with nothing verified behind it is dropped
    the same way, and the words it quoted stay in the span before it.
    """
    spans: list[tuple[int, int, list[StoredCitation]]] = []
    cursor = 0
    for marker in markers(prose):
        found = [verified.take(citation) for citation in marker.citations]
        end = cursor + len(prose[cursor : marker.start].rstrip())
        spans.append((cursor, end, [stored for stored in found if stored is not None]))
        cursor = marker.end
    if cursor < len(prose):
        spans.append((cursor, len(prose), []))
    return spans


def _runs_between(pieces: Sequence[_Piece], ends: Sequence[int], start: int, end: int) -> list[Run]:
    """`pieces` as runs over the character range `[start, end)` of their joined text, in which
    each stops at its place in `ends`."""
    runs: list[Run] = []
    for index in range(bisect_right(ends, start), len(pieces)):
        piece = pieces[index]
        offset = ends[index] - len(piece.text)
        if offset >= end:
            break
        text = piece.text[max(start - offset, 0) : end - offset]
        runs.extend(
            Run(
                text=text[at : at + RUN_CHARACTERS],
                bold=piece.bold,
                italic=piece.italic,
                link=piece.link,
                math=piece.math,
            )
            for at in range(0, len(text), RUN_CHARACTERS)
        )
    return runs


def _citation(stored: StoredCitation) -> Citation | None:
    """`stored` as a run's citation, or `None` where the document's model cannot hold it.

    A quote longer than `Citation.quote` allows is a passage pasted whole rather than
    quoted, and refusing the export over it would cost the student the whole report. The
    words stay; the number goes — the same degradation an unverified marker gets.
    """
    if len(stored.quote) > MAX_CITATION_QUOTE:
        return None
    return Citation(chunk_id=stored.chunk_id, quote=stored.quote, page=stored.page)


def _merged(runs: Sequence[Run]) -> list[Run]:
    """Adjacent uncited runs with the same emphasis and link, joined — fewer runs, same
    document. Empty uncited runs are dropped: they carry nothing a renderer could print."""
    merged: list[Run] = []
    for run in runs:
        if not run.text and run.citation is None:
            continue
        previous = merged[-1] if merged else None
        if (
            previous is not None
            and previous.citation is None
            and run.citation is None
            and not (previous.math or run.math)
            and previous.link == run.link
            and (previous.bold, previous.italic) == (run.bold, run.italic)
            and len(previous.text) + len(run.text) <= RUN_CHARACTERS
        ):
            merged[-1] = Run(
                text=previous.text + run.text,
                bold=run.bold,
                italic=run.italic,
                link=run.link,
            )
        else:
            merged.append(run)
    return merged


def _plain_runs(text: str) -> tuple[Run, ...]:
    """`text` as runs no longer than `Run.text` allows, split before any is built — the
    model validates the bound on construction."""
    return tuple(
        Run(text=text[start : start + RUN_CHARACTERS])
        for start in range(0, len(text), RUN_CHARACTERS)
    )


def _paragraphs(runs: Sequence[Run]) -> list[Block]:
    """`runs` as paragraph blocks, split to the schema's run bound rather than refused."""
    return [
        ParagraphBlock(runs=tuple(runs[start : start + MAX_PARAGRAPH_RUNS]))
        for start in range(0, len(runs), MAX_PARAGRAPH_RUNS)
    ]


def _lists(
    kind: Literal["bullet_list", "numbered_list"],
    items: Sequence[tuple[Run, ...]],
    *,
    start: int,
) -> list[Block]:
    """`items` as list blocks, split to the schema's item bound.

    `start` carries the numbering across the split, so a two-hundred-and-first item
    continues the list rather than beginning a second one at 1. Bullets have no number.
    """
    return [
        ListBlock(
            type=kind,
            items=tuple(items[offset : offset + MAX_LIST_ITEMS]),
            start=start + offset if kind == "numbered_list" else 1,
        )
        for offset in range(0, len(items), MAX_LIST_ITEMS)
    ]


def _bounded(blocks: list[Block]) -> list[Block]:
    """`blocks` within `DocContent`'s bound, without losing a word of the report.

    A report can carry more blocks than the document model holds — one blank line per
    paragraph gets there — and refusing it is what used to make an export fail for good,
    since the same text produces the same refusal. Adjacent paragraphs are joined first,
    with the line break that separated them standing in for the paragraph break. If the
    document is still over, the surplus tail is carried as running text in place of the
    blocks it displaced: every word survives, and only the tail's structure is simplified.
    """
    if len(blocks) <= MAX_DOC_BLOCKS:
        return blocks
    merged: list[Block] = []
    for block in blocks:
        previous = merged[-1] if merged else None
        if (
            isinstance(block, ParagraphBlock)
            and isinstance(previous, ParagraphBlock)
            and len(previous.runs) + 1 + len(block.runs) <= MAX_PARAGRAPH_RUNS
        ):
            merged[-1] = ParagraphBlock(runs=(*previous.runs, Run(text="\n"), *block.runs))
        else:
            merged.append(block)
    if len(merged) <= MAX_DOC_BLOCKS:
        return merged
    # Keep as much structure as fits: the last `keep` blocks become running text, and the
    # largest split point that fits is the one worth taking. Prefix lengths make each
    # candidate's cost arithmetic rather than a rebuild of the tail.
    lengths = [0]
    for block in merged:
        lengths.append(lengths[-1] + len(_block_text(block)) + 1)
    for keep in range(len(merged), -1, -1):
        if keep + _paragraph_count(lengths[-1] - lengths[keep]) <= MAX_DOC_BLOCKS:
            return merged[:keep] + _paragraphs(_plain_runs(_text_of(merged[keep:])))
    # Reached only by text too large for the model to carry in any form — beyond every
    # paragraph the document could hold. Folded whole, it is the smallest this can be; the
    # document's own bound is then the honest refusal rather than a silent truncation.
    return _paragraphs(_plain_runs(_text_of(merged)))


def _paragraph_count(characters: int) -> int:
    """How many blocks `_paragraphs(_plain_runs(text))` makes of `text` this long."""
    runs = -(-characters // MAX_RUN_TEXT)
    return -(-runs // MAX_PARAGRAPH_RUNS)


def _text_of(blocks: Sequence[Block]) -> str:
    """`blocks` as the running text their structure is folded into, one line per block."""
    return "\n".join(_block_text(block) for block in blocks)


def _block_text(block: Block) -> str:
    """A block's text, for the running text its structure is folded into."""
    if isinstance(block, HeadingBlock):
        return block.text
    if isinstance(block, ParagraphBlock):
        return "".join(run.text for run in block.runs)
    if isinstance(block, ListBlock):
        return "\n".join("".join(run.text for run in item) for item in block.items)
    if isinstance(block, TableBlock):
        return table_text(block)
    if isinstance(block, CodeBlock):
        return block.text
    if isinstance(block, MathBlock):
        return block.tex
    if isinstance(block, BibliographyBlock):
        return "\n".join("".join(run.text for run in entry.runs) for entry in block.entries)
    return block.spec


__all__ = ["RUN_CHARACTERS", "StoredCitation", "document_from"]
