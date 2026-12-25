"""The text route's structure-aware read: Python and Markdown along their own structure, and
every source file with its indentation (`source.py`; `docs/evaluations/cocoindex/EVALUATION.md` F1).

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
        ("text/x-source", "main.go", TextSyntax.GO),
        ("text/x-source", "lib.RS", TextSyntax.RUST),
        ("text/x-source", "app.tsx", TextSyntax.SCRIPT),
        ("text/x-source", "Main.kt", TextSyntax.JVM),
        ("text/x-source", "vector.hpp", TextSyntax.C_LIKE),
        ("text/x-source", "Program.cs", TextSyntax.C_LIKE),
        ("text/x-source", "index.php", TextSyntax.PHP),
        ("text/x-source", "site.css", TextSyntax.CSS),
        ("text/x-source", "deploy.sh", TextSyntax.SOURCE),
        ("text/x-source", "data.json", TextSyntax.SOURCE),
        ("text/x-source", "README", TextSyntax.SOURCE),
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


@pytest.mark.parametrize("syntax", [syntax for syntax in TextSyntax if syntax != "prose"])
def test_a_blank_file_has_no_blocks(syntax: TextSyntax) -> None:
    assert _blocks("", syntax) == _blocks(" \n\n", syntax) == []


def test_a_notebook_with_nothing_in_it_has_no_blocks() -> None:
    assert NotebookParser().parse(b'{"cells": []}').blocks == ()


def test_prose_is_not_a_structure_to_follow() -> None:
    with pytest.raises(ValueError, match="prose"):
        structured_blocks("words", TextSyntax.PROSE, target_characters=TARGET)


# ------------------------------------------------------------- the bracket languages ---


SAMPLES: dict[TextSyntax, str] = {
    TextSyntax.C_LIKE: (
        "#include <stdio.h>\n\n"
        "/* Opens { but is a comment. */\n"
        "int close(void) {\n"
        "    char brace = '}';\n\n"
        '    return puts("} not a bracket");  // nor this }\n'
        "}\n\n"
        "int next(void) {\n    return 1;\n}\n"
    ),
    TextSyntax.RUST: (
        "fn longest<'a>(left: &'a str, right: &'a str) -> &'a str {\n"
        '    let raw = r#"} "quoted" {"#;\n\n'
        "    if left.len() > right.len() { left } else { right }\n"
        "}\n\n"
        "fn next() -> char {\n    '{'\n}\n"
    ),
    TextSyntax.GO: (
        "package main\n\n"
        "func pattern() string {\n"
        "\traw := `} not a bracket {`\n\n"
        "\treturn raw\n"
        "}\n\n"
        "func next() int {\n\treturn 1\n}\n"
    ),
    TextSyntax.JVM: (
        "class Shapes {\n"
        "    String block() {\n"
        '        String text = """\n            } a text block {\n            """;\n\n'
        "        return text;\n"
        "    }\n"
        "}\n\n"
        "class Next {\n}\n"
    ),
    TextSyntax.SCRIPT: (
        "function match(value) {\n"
        "  const opener = /[{(]/;\n\n"
        "  return `${value} }` + '}' + \"{\";\n"
        "}\n\n"
        "const next = () => {\n  return 1;\n};\n"
    ),
    TextSyntax.PHP: (
        "<?php\n\n"
        "function render($x) {\n"
        "    # a comment holding {\n\n"
        "    return '}' . \"{\";\n"
        "}\n\n"
        "function next() {\n    return 1;\n}\n"
    ),
    TextSyntax.CSS: (
        '.quote::after {\n  content: "}";\n\n  color: red;\n}\n\n'
        "/* { */\n.next {\n  margin: 0;\n}\n"
    ),
}
"""One file per family: a first unit holding a blank line and brackets inside strings and
comments of every kind that family has, then a second unit."""


@pytest.mark.parametrize("syntax", list(SAMPLES))
def test_a_bracketed_unit_holding_a_blank_line_is_one_block(syntax: TextSyntax) -> None:
    """A blank line inside a function is not a boundary, and a bracket inside a string, a
    comment, a character literal, a raw string, a text block or a regex literal does not
    move the depth — so the first unit ends where its own brace closes."""
    text = SAMPLES[syntax]

    blocks = structured_blocks(text, syntax, target_characters=TARGET)

    first = next(block.text for block in blocks if "\n\n" in block.text.strip("\n"))
    assert first.rstrip().endswith(("}", "};"))
    assert {block.kind for block in blocks} == {BlockKind.PREFORMATTED}
    assert "".join(block.text for block in blocks) == text
    assert len(blocks) >= 2


@pytest.mark.parametrize("syntax", list(SAMPLES))
def test_bracketed_chunks_reassemble_to_the_exact_file(syntax: TextSyntax) -> None:
    text = SAMPLES[syntax] * 40

    assert _round_trip(text, syntax) == text.rstrip()


def _go_method(index: int) -> str:
    return (
        f"\t// Method {index} scales the value.\n"
        f"\tfunc (s *Service) Scale{index}(value int) int {{\n"
        f"\t\tfirst := value * {index}\n\n"
        f"\t\treturn first + {index}\n"
        f"\t}}\n\n"
    )


def test_a_bracketed_unit_longer_than_a_chunk_is_divided_at_its_members() -> None:
    """The bracket languages' version of a Python class divided at its methods: the outer
    unit is too long for a chunk, so it is divided one level inside it, and every member —
    the comment written over it included — is still whole."""
    text = "type Service struct {\n" + "".join(_go_method(index) for index in range(40)) + "}\n"
    assert len(text) > TARGET

    blocks = [
        block.text for block in structured_blocks(text, TextSyntax.GO, target_characters=TARGET)
    ]

    for index in range(40):
        assert _go_method(index) in blocks, f"member {index} was divided"
    assert "".join(blocks) == text


def test_every_bracketed_definition_that_fits_lands_whole_in_one_chunk() -> None:
    """The measurement behind §32.99, on a file whose functions each hold a blank line and
    whose halves are each longer than the overlap budget. Their lengths vary, so a chunk
    boundary falls inside a function as often as between two."""
    text = "".join(
        f"func step{index}(value int) int {{\n"
        + "".join(
            f"\tfirst{line} := value + {line} // the first half\n" for line in range(4 + index % 3)
        )
        + "\n"
        + "".join(
            f"\tsecond{line} := first{line} * 2 // the second half\n"
            for line in range(4 + index % 4)
        )
        + f"\treturn second{index % 4}\n}}\n\n"
        for index in range(60)
    )
    units = [unit + "}" for unit in text.split("}\n\n") if unit.strip()]

    def whole(syntax: TextSyntax) -> int:
        document = TextParser().parse_text(text.encode(), syntax=syntax)
        bodies = [re.sub(r"\s+", "", piece.text) for piece in chunking.chunk(document)]
        return sum(any(re.sub(r"\s+", "", unit) in body for body in bodies) for unit in units)

    assert whole(TextSyntax.GO) == len(units)
    assert whole(TextSyntax.SOURCE) < len(units)


def test_a_long_expression_with_no_statement_inside_it_stays_one_block() -> None:
    """The bracket that opened deepest closes in the middle of a line, so nothing at the level
    the division would follow begins a statement."""
    terms = "".join(f"  value{index} +\n" for index in range(200))
    text = f"register(name, (\n{terms}  last) * scale,\n  options);\n"
    assert len(text) > TARGET

    assert _blocks(text, TextSyntax.SCRIPT) == [text]


def test_brackets_that_do_not_balance_are_read_as_indented_source() -> None:
    unbalanced = "int broken(void) {\n    if (x) {\n\n    return 1;\n}\n"

    blocks = _blocks(unbalanced, TextSyntax.C_LIKE)

    assert blocks == [block.text for block in source_blocks(unbalanced)]


@pytest.mark.parametrize(
    ("syntax", "text"),
    [
        (TextSyntax.SCRIPT, "x = /[" * 170_000),
        (TextSyntax.C_LIKE, "/* a\n" * 200_000),
        (TextSyntax.RUST, 'r#"' * 330_000),
        (TextSyntax.JVM, '"""' * 330_000),
        (TextSyntax.C_LIKE, "{\n" * 250_000 + "}\n" * 250_000),
    ],
    ids=["regex-bait", "unterminated-comments", "raw-string-bait", "text-block-bait", "nesting"],
)
def test_a_megabyte_built_to_stall_a_lexer_is_read_in_linear_time(
    syntax: TextSyntax, text: str
) -> None:
    """Every lexer pattern is possessive and always matches once started, so nothing is
    retried: a regex-literal pattern that could fail used to rescan the line from every `/`
    (a 1 MiB line timed out), and a repeated group kept a backtracking stack the size of the
    match. Nesting deeper than `MAXIMUM_DESCENT` stops being followed instead of recursing."""
    import time

    started = time.perf_counter()
    blocks = structured_blocks(text, syntax, target_characters=TARGET)
    elapsed = time.perf_counter() - started

    assert "".join(block.text for block in blocks) == text
    assert elapsed < 30
