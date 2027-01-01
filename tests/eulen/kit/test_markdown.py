"""A Writer document as Markdown (§16.7): every block has a form, and its words stay words."""

from __future__ import annotations

from typing import Any

import pytest

from eulen.kit.markdown import written
from eulen.workspace.writer_content import DocContent


def _said(*blocks: dict[str, Any]) -> str:
    return written(DocContent.model_validate({"blocks": list(blocks)}))


def _paragraph(*runs: dict[str, Any]) -> dict[str, Any]:
    return {"type": "paragraph", "runs": list(runs)}


@pytest.mark.parametrize(
    ("block", "said"),
    [
        ({"type": "heading", "level": 2, "text": "الخلية *"}, "## الخلية \\*"),
        (
            _paragraph(
                {"text": "A "},
                {"text": "bold ", "bold": True},
                {"text": "word", "italic": True},
                {"text": "."},
            ),
            "A **bold** *word*.",
        ),
        (
            _paragraph({"text": "here", "link": "https://example.org/a_(b)"}),
            "[here](<https://example.org/a_(b)>)",
        ),
        (_paragraph({"text": "1. not a list"}), "1\\. not a list"),
        (_paragraph({"text": "2 * 3 [x] $5"}), "2 \\* 3 \\[x\\] \\$5"),
        ({"type": "bullet_list", "items": [[{"text": "a"}], [{"text": "b"}]]}, "- a\n- b"),
        (
            {"type": "numbered_list", "start": 3, "items": [[{"text": "a"}], [{"text": "b"}]]},
            "3. a\n4. b",
        ),
        (
            {
                "type": "table",
                "header": True,
                "rows": [[[{"text": "x"}], [{"text": "a|b"}]], [[{"text": "1"}], [{"text": "2"}]]],
            },
            "| x | a\\|b |\n| --- | --- |\n| 1 | 2 |",
        ),
        (
            {"type": "code", "language": "python", "text": "a = '```'"},
            "````python\na = '```'\n````",
        ),
        ({"type": "math", "tex": "x^2"}, "$$\nx^2\n$$"),
    ],
)
def test_a_block(block: dict[str, Any], said: str) -> None:
    assert _said(block) == said


def test_blocks_are_apart_and_an_empty_one_leaves_no_gap() -> None:
    first, last = _paragraph({"text": "One."}), _paragraph({"text": "Two."})
    assert _said(first, _paragraph({"text": " "}), last) == "One.\n\nTwo."
