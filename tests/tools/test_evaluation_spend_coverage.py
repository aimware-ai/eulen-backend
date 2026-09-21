"""Every evaluation tool that grades with the model files what it spent (§32.72, §18.9 Group D).

**Why this is a repository-wide check rather than four per-tool assertions.** §18.9's register
is only a measurement if *every* run of an activity reaches it; one grading campaign whose
`usage` went into a local variable named `_usage` understates
`paper_retrieval_comparison` by that whole campaign, and nothing downstream can tell the
difference between spend that was never recorded and spend that never happened. Four tools call
`grade_batch` — `paper_retrieval_comparison` itself, `free_stack_retrieval`,
`free_stack_translation` and `free_stack_doaj` — and three of them discarded its usage. A test
written against those three names would pass the day a fifth is added.

So the rule is stated over the call site instead: a `grade_batch` result is a measurement of
real provider spend, and a caller that binds it to a throwaway has lost it. The same rule covers
`tools/spend.py`'s recorder — a module that grades and never records is a module whose spend
exists only in its own report.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.conftest import REPOSITORY_ROOT

GRADER = "grade_batch"
"""The one shared function that puts a batch of candidates in front of the model."""

TOOLS = REPOSITORY_ROOT / "tools"


def _modules_that_grade() -> list[Path]:
    """Every tool whose source calls the shared grader."""
    found = [path for path in sorted(TOOLS.glob("*.py")) if f"{GRADER}(" in path.read_text("utf-8")]
    # A rename that emptied this list would turn the whole file into a vacuous pass.
    assert found, f"no tool calls {GRADER}; the rule below is no longer checking anything"
    return found


def _grader_bindings(tree: ast.AST) -> list[tuple[int, str | None]]:
    """Where each `await grade_batch(...)` put its usage, by line.

    `None` means the call's result was not unpacked into two names at all, which is its own
    failure: the usage is the second element and there is nowhere for it to have gone.
    """
    bindings: list[tuple[int, str | None]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Await):
            continue
        call = node.value.value
        if not isinstance(call, ast.Call):
            continue
        name = call.func.id if isinstance(call.func, ast.Name) else None
        if name != GRADER:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Tuple) or len(target.elts) != 2:
            bindings.append((node.lineno, None))
            continue
        usage = target.elts[1]
        bindings.append((node.lineno, usage.id if isinstance(usage, ast.Name) else None))
    return bindings


def _recorded_names(tree: ast.AST) -> set[str]:
    """Every name passed as the first positional argument to some `.record(...)`."""
    recorded: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "record"
            and node.args
            and isinstance(node.args[0], ast.Name)
        ):
            recorded.add(node.args[0].id)
    return recorded


@pytest.mark.parametrize("path", _modules_that_grade(), ids=lambda path: path.name)
def test_every_graded_batch_records_what_the_provider_billed(path: Path) -> None:
    """A grading call is real Group D spend, so its usage reaches §25.2's stream.

    The failure this pins is not hypothetical: `free_stack_retrieval`, `free_stack_translation`
    and `free_stack_doaj` each wrote `marks, _usage = await grade_batch(...)`, so three full
    grading campaigns against the configured provider were invisible to
    `CostLedgerStream.activity_totals` — present in their own JSON reports and nowhere in the
    register those reports are supposed to be checkable against.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    recorded = _recorded_names(tree)

    for line, usage in _grader_bindings(tree):
        assert usage is not None, (
            f"{path.name}:{line} does not bind {GRADER}'s usage. It is the second element of "
            "the result and it is what the provider billed."
        )
        assert usage in recorded, (
            f"{path.name}:{line} binds {GRADER}'s usage to {usage!r} and never records it. "
            "§18.9 Group D spend that reaches only a run report is not in the register."
        )


@pytest.mark.parametrize("path", _modules_that_grade(), ids=lambda path: path.name)
def test_every_grading_tool_declares_the_activity_its_spend_belongs_to(path: Path) -> None:
    """§32.72's dimension is what makes the spend summable once it is recorded.

    A recorder built without one cannot exist — `DevelopmentSpend` refuses `product` — so what
    is checked here is that the module names a member at all rather than which: the grader is
    shared, the query set is shared, and `paper_retrieval_comparison` is the member §18.9's
    register declares for all of it.
    """
    source = path.read_text(encoding="utf-8")
    assert "Activity." in source, (
        f"{path.name} grades with the model but names no `activity`. Group D spend with no "
        "activity is spend that cannot be summed apart from the product's."
    )
