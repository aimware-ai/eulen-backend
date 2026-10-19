"""The text route's structure-aware read: Python and Markdown along their own structure, and
every source file with its indentation (`source.py`; `cocoindex/EVALUATION.md` F1).

Two properties carry the module. **A unit of the file's structure that fits a chunk is kept
whole**, because a definition split across two chunks is quotable from neither and retrieved
as half of itself. **Every block is an exact slice of the file**, because a Python body
re-indented to column zero or a YAML key moved to the top level says something else — the
defect the blank-line reader had, which stripped the first line of every block.
"""

from __future__ import annotations

import ast
import re

import pytest

from eulen.chat.attachment_context import reassemble
from eulen.knowledge.ingestion import chunking, source
from eulen.knowledge.ingestion.parsers import BlockKind, TextSyntax
from eulen.knowledge.ingestion.plain import NotebookParser, TextParser
from eulen.knowledge.ingestion.registry import by_mime
from eulen.knowledge.ingestion.source import (
    MARKDOWN_MIME,
    SOURCE_MIME,
    source_blocks,
    structured_blocks,
    syntax_for,
)
from tests.eulen.knowledge.ingestion.conftest import notebook

TARGET = chunking.DEFAULT_CHARACTERS


def _blocks(text: str, syntax: TextSyntax) -> list[str]:
    return [block.text for block in structured_blocks(text, syntax, target_characters=TARGET)]


def _round_trip(text: str, syntax: TextSyntax) -> str:
    document = TextParser().parse_text(text.encode(), syntax=syntax)
    return reassemble([(piece.text, piece.carried) for piece in chunking.chunk(document)])


# ------------------------------------------------------------------ which structure ---


@pytest.mark.parametrize(
    ("mime", "filename", "syntax"),
    [
        ("text/markdown", "notes.md", TextSyntax.MARKDOWN),
        ("text/markdown", None, TextSyntax.MARKDOWN),
        ("text/x-source", "solver.py", TextSyntax.PYTHON),
        ("text/x-source", "SOLVER.PY ", TextSyntax.PYTHON),
        ("text/x-source", "config.yaml", TextSyntax.SOURCE),
        ("text/x-source", "main.go", TextSyntax.SOURCE),
        ("text/x-source", None, TextSyntax.SOURCE),
        ("text/plain", "essay.py", TextSyntax.PROSE),
        ("text/plain", "essay.txt", TextSyntax.PROSE),
    ],
)
def test_the_structure_comes_from_the_verified_type_and_then_the_name(
    mime: str, filename: str | None, syntax: TextSyntax
) -> None:
    """The sniffed type decides; the name only tells Python from the other languages that
    share `text/x-source`, and a `.py` name on a file sniffed as plain text decides nothing."""
    assert syntax_for(mime, filename) is syntax


def test_the_types_named_here_are_the_registrys_own() -> None:
    markdown, code = by_mime(MARKDOWN_MIME), by_mime(SOURCE_MIME)

    assert markdown is not None and ".md" in markdown.extensions
    assert code is not None and ".py" in code.extensions


# ------------------------------------------------------------------------- Python ---


MODULE = '''#!/usr/bin/env python3
"""A module."""

import os


# The helper the rest leans on.
def helper(value):
    total = value

    return total + 1


@decorator
def decorated(value):
    first = value

    return first
'''


def test_a_function_holding_a_blank_line_is_one_block() -> None:
    blocks = _blocks(MODULE, TextSyntax.PYTHON)

    assert any(
        block.startswith("# The helper") and "    return total + 1" in block for block in blocks
    )
    assert any(block.startswith("@decorator") and "    return first" in block for block in blocks)


def test_the_blocks_laid_end_to_end_are_the_file() -> None:
    assert "".join(_blocks(MODULE, TextSyntax.PYTHON)) == MODULE


def test_every_block_is_preformatted() -> None:
    blocks = structured_blocks(MODULE, TextSyntax.PYTHON, target_characters=TARGET)

    assert {block.kind for block in blocks} == {BlockKind.PREFORMATTED}


def _method(index: int) -> str:
    return (
        f"    # Method {index}.\n"
        f"    @property\n"
        f"    def method_{index}(self):\n"
        f"        first = {index}\n\n"
        f"        return first * {index}\n\n"
    )


CLASS = "class Large:\n    '''Several chunks long.'''\n\n" + "".join(
    _method(index) for index in range(40)
)


def test_a_definition_longer_than_a_chunk_is_divided_at_its_members() -> None:
    """Its header is a unit and so is each member; each member, its decorator and the comment
    written over it included, is still whole."""
    assert len(CLASS) > TARGET

    blocks = _blocks(CLASS, TextSyntax.PYTHON)

    assert blocks[0].startswith("class Large:")
    for index in range(40):
        assert _method(index) in blocks, f"method {index} was divided"
    assert "".join(blocks) == CLASS


def test_a_definition_that_fits_is_never_divided() -> None:
    blocks = _blocks(CLASS[:900], TextSyntax.PYTHON)

    assert blocks == [CLASS[:900]]


def test_every_definition_that_fits_a_chunk_lands_whole_in_one() -> None:
    """The F1 measurement, on a module whose functions each hold a blank line — the shape the
    blank-line reader divided between chunks. Each half of a body is longer than the overlap
    budget, so a carry cannot happen to reunite a function the reader split."""
    module = "".join(
        f"def function_{index}(argument):\n"
        + "".join(f"    first_{line} = argument + {line}  # the first half\n" for line in range(5))
        + "\n"
        + "".join(f"    second_{line} = first_{line} * 2  # the second half\n" for line in range(4))
        + f"    return second_{index % 4}\n\n\n"
        for index in range(80)
    )
    lines = module.splitlines(keepends=True)
    definitions = [
        "".join(lines[node.lineno - 1 : node.end_lineno])
        for node in ast.walk(ast.parse(module))
        if isinstance(node, ast.FunctionDef)
    ]

    def whole(syntax: TextSyntax) -> int:
        document = TextParser().parse_text(module.encode(), syntax=syntax)
        bodies = [re.sub(r"\s+", "", piece.text) for piece in chunking.chunk(document)]
        return sum(any(re.sub(r"\s+", "", unit) in body for body in bodies) for unit in definitions)

    assert whole(TextSyntax.PYTHON) == len(definitions)
    assert whole(TextSyntax.PROSE) < len(definitions)


def test_python_chunks_reassemble_to_the_exact_file() -> None:
    assert _round_trip(CLASS * 3, TextSyntax.PYTHON) == (CLASS * 3).rstrip()


def test_a_file_the_tokenizer_refuses_is_read_as_indented_source() -> None:
    """A file Python would not run is still a file a student can ask about."""
    broken = 'def unfinished(value):\n    first = value\n\n    return """never closed\n'

    blocks = _blocks(broken, TextSyntax.PYTHON)

    assert blocks == [block.text for block in source_blocks(broken)]
    assert any(block.startswith("    return") for block in blocks)


def test_nesting_past_the_interpreters_limits_is_read_rather_than_refused() -> None:
    deep = (
        "value = "
        + "(" * 300
        + ")" * 300
        + "\n"
        + "".join("    " * level + f"if x{level}:\n" for level in range(120))
    )

    assert "".join(_blocks(deep, TextSyntax.PYTHON)) == deep


def test_reading_python_runs_none_of_it(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """§7.6's `READ_AS_TEXT_NEVER_EXECUTED`: the tokenizer lexes; nothing is imported or run."""
    marker = tmp_path / "ran"
    hostile = f"import os\nopen({str(marker)!r}, 'w').write('x')\nos.system('echo ran')\n"

    _blocks(hostile, TextSyntax.PYTHON)

    assert not marker.exists()


def test_a_file_past_the_structure_bound_is_read_as_indented_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(source, "MAXIMUM_STRUCTURED_CHARACTERS", 100)

    assert _blocks(MODULE, TextSyntax.PYTHON) == [block.text for block in source_blocks(MODULE)]


# ----------------------------------------------------------------------- Markdown ---


DOCUMENT = (
    "[ref]: https://example.org/a\n"
    "\n"
    "# Mitosis\n"
    "\n"
    "Cells divide in four phases.\n"
    "\n"
    "```python\n"
    "def phase(cell):\n"
    "\n"
    "    return cell.split()\n"
    "```\n"
    "\n"
    "- prophase\n"
    "  - chromatin condenses\n"
    "- metaphase\n"
)


def test_a_fenced_block_holding_a_blank_line_is_one_block() -> None:
    blocks = structured_blocks(DOCUMENT, TextSyntax.MARKDOWN, target_characters=TARGET)

    fences = [block for block in blocks if block.text.startswith("```python")]
    assert len(fences) == 1
    assert "    return cell.split()\n```" in fences[0].text
    assert fences[0].kind is BlockKind.PREFORMATTED


def test_markdown_blocks_carry_what_they_are() -> None:
    kinds = {
        block.text.split("\n", 1)[0]: block.kind
        for block in structured_blocks(DOCUMENT, TextSyntax.MARKDOWN, target_characters=TARGET)
    }

    assert kinds["# Mitosis"] is BlockKind.HEADING
    assert kinds["Cells divide in four phases."] is BlockKind.TEXT
    assert kinds["- prophase"] is BlockKind.PREFORMATTED


def test_lines_no_block_claims_still_belong_to_the_file() -> None:
    """A link reference definition emits no token, and is still text the student wrote."""
    assert "".join(_blocks(DOCUMENT, TextSyntax.MARKDOWN)) == DOCUMENT


def test_windows_line_ends_are_kept_exactly() -> None:
    crlf = DOCUMENT.replace("\n", "\r\n")

    assert "".join(_blocks(crlf, TextSyntax.MARKDOWN)) == crlf


def test_the_block_quote_that_aborts_tree_sitter_is_read() -> None:
    """`EVALUATION.md` F2 H1: 300 nested `>` abort the interpreter inside CocoIndex's parser.
    Here it is one block of text."""
    deep = ">" * 300 + " deep\n"

    assert _blocks(deep, TextSyntax.MARKDOWN) == [deep]


def test_inline_markup_costs_nothing_to_read() -> None:
    """Inline parsing is where `markdown-it-py` is super-linear (a run of `[` took 6 s at
    256 KiB) and boundaries never need it, so it is not run."""
    import time

    started = time.perf_counter()
    blocks = _blocks("[" * 1_000_000, TextSyntax.MARKDOWN)

    assert blocks == ["[" * 1_000_000]
    assert time.perf_counter() - started < 10


# --------------------------------------------- indentation: source, YAML, notebooks ---


YAML = "server:\n  port: 80\n\n  host: example\n  limits:\n    cpu: 2\n"


def test_a_yaml_key_after_a_blank_line_keeps_its_parent() -> None:
    """The reported defect: the blank-line reader stripped `  host` to `host`, moving it from
    `server` to the top level of the document."""
    assert _round_trip(YAML, TextSyntax.SOURCE) == YAML.rstrip()


def test_python_read_as_source_keeps_its_indentation() -> None:
    assert _round_trip(MODULE, TextSyntax.SOURCE) == MODULE.rstrip()


def test_a_notebook_cell_keeps_its_indentation() -> None:
    cell = "def step(value):\n    first = value\n\n    return first\n"
    document = NotebookParser().parse(notebook([("code", cell)], output_marker="BLOB"))

    rebuilt = reassemble([(piece.text, piece.carried) for piece in chunking.chunk(document)])

    assert rebuilt == cell.rstrip()


def test_prose_is_not_a_structure_to_follow() -> None:
    with pytest.raises(ValueError, match="prose"):
        structured_blocks("words", TextSyntax.PROSE, target_characters=TARGET)
