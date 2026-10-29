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

**The second half of this file is the same rule for spend that is not tokens.** Several
harnesses buy pages and vendor requests rather than tokens, and for as long as §25.2 could hold
only a `usage` block they reported that spend in their own JSON and the register showed a zero.
Now that a vendor call is a first-class cost row there is no longer any excuse, so a tool that
names a paid vendor is required to record against it — stated over the vendor names rather than
over a list of tools, for the same reason.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Final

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


# ---------------------------------------------------------- vendor spend, not tokens ---

PAID_VENDOR_TOOLS: Final[Mapping[str, frozenset[str]]] = MappingProxyType(
    {
        "ocr_bakeoff.py": frozenset({"azure_document_intelligence"}),
        "websearch_provider.py": frozenset({"brave", "tavily"}),
        "exa_websearch_arm.py": frozenset({"exa", "brave"}),
        "exa_jordan_probe.py": frozenset({"exa"}),
        "paper_retrieval_comparison.py": frozenset({"exa", "firecrawl"}),
    }
)
"""The harnesses that buy something other than tokens, and from whom.

Listed by hand rather than derived from the source, because deriving it would make the test
agree with the code by construction — the failure being guarded against is a tool that stops
recording, and a scan that read the tool to decide what the tool should do could not see it.
Each of these five spent real money and reported it only in its own run report until §25.2
learned to hold a vendor call.
"""


RECORDER_MODULE: Final = "spend.py"
"""Where `record_vendor` is *defined*, and therefore the one file whose mention of it proves
nothing. Counting the definition as a call is how this check would silently go vacuous."""


def _records_a_vendor_call(path: Path) -> bool:
    """Whether this file calls `.record_vendor(...)` on something.

    An AST walk rather than a substring, because the substring is in `tools/spend.py` by
    definition — a check that included the recorder's own source would report every tool that
    imports it as compliant, which is every tool.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "record_vendor"
        for node in ast.walk(tree)
    )


def _tool_closure(name: str) -> list[Path]:
    """A tool's own file, plus every `tools/*.py` it imports from except the recorder itself.

    **The closure rather than the file, because one of these harnesses records through
    another.** `exa_websearch_arm` reuses `websearch_provider.discover` unchanged — that is the
    whole point of it, so its numbers sit on the axis that closed §33.1 item 7 — and hands it
    the recorder. Requiring the call in every file would fail that tool for doing the right
    thing; including `tools/spend.py` would pass every tool for importing it.
    """
    own = TOOLS / name
    files = [own]
    for node in ast.walk(ast.parse(own.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("tools."):
            sibling = TOOLS / f"{(node.module or '').split('.', 1)[1]}.py"
            if sibling.exists() and sibling.name != RECORDER_MODULE:
                files.append(sibling)
    return files


@pytest.mark.parametrize("name", sorted(PAID_VENDOR_TOOLS), ids=lambda name: name)
def test_every_tool_that_buys_vendor_calls_records_them(name: str) -> None:
    """A harness that reaches a paid vendor files what it bought (§18.9 Group D).

    Three things have to be true. The tool builds a recorder for an activity, the vendor spend
    reaches `record_vendor` somewhere on its own code path, and it names the activity that
    spend belongs to. A tool with the recorder and not the call is a tool whose spend lands
    nowhere; a tool with the call and no activity is a tool whose spend cannot be summed apart
    from the product's. All five of these used to have neither.
    """
    own = (TOOLS / name).read_text(encoding="utf-8")

    assert "recorder(" in own or "spend_recorder(" in own, (
        f"{name} buys vendor calls and builds no recorder for them. §18.9 Group D spend that "
        "reaches only a run report is not in the register, and a zero there reads as free."
    )
    assert any(_records_a_vendor_call(path) for path in _tool_closure(name)), (
        f"{name} builds a recorder and never files a vendor call with it, directly or through "
        "a tool it imports. A recorder nothing records to is a report line, not a register."
    )
    assert "Activity." in own, (
        f"{name} records vendor spend without naming an activity, so it cannot be summed "
        "apart from the product's."
    )


def test_the_vendors_those_tools_name_are_vendors_the_ledger_knows() -> None:
    """A harness paying somebody the ledger has no member for would file nothing.

    The names above are the ledger's wire values, which are also the pacing table's — one
    identity across the three places a vendor is named, so a join is possible and a typo is a
    failure here rather than a silently missing register line.
    """
    from eulen.accounts.pricing.vendors import Vendor

    named = {vendor for vendors in PAID_VENDOR_TOOLS.values() for vendor in vendors}
    assert named <= {vendor.value for vendor in Vendor}


# ------------------------------------------------ token spend outside `grade_batch` ---

MODEL_CALL_MARKERS: Final = (
    "chat/completions",
    "clients.model(",
    "chat.completions.create(",
    "MeasuredClient(",
)
"""What a tool's source contains when it calls the inference route itself.

The raw path, the shared SDK factory, an SDK call and Tier 2's measured client. A tool that
drives the product's own turn path instead (`gold_answers`, `thinking_effort`, `layout_ab`)
matches none of these, and correctly: its turns are metered like a student's and are
`product` spend by design.
"""

TOOL_MODULES_EXEMPT: Final = frozenset({"clients.py", RECORDER_MODULE})
"""The factory that builds the client, and the recorder itself. Neither calls anything."""


def _modules_that_call_the_model() -> list[Path]:
    found = [
        path
        for path in sorted(TOOLS.glob("*.py"))
        if path.name not in TOOL_MODULES_EXEMPT
        and any(marker in path.read_text(encoding="utf-8") for marker in MODEL_CALL_MARKERS)
    ]
    assert found, "no tool calls the model; the rule below is no longer checking anything"
    return found


@pytest.mark.parametrize("path", _modules_that_call_the_model(), ids=lambda path: path.name)
def test_every_tool_that_calls_the_model_files_what_it_spent(path: Path) -> None:
    """Token spend reaches the register whichever way a tool reaches the model (§32.72).

    `grade_batch` is one way in, and the rule above covers it. Two tools had others and filed
    nothing: `prefix_cache_layout` posted to the route itself, and `thinking_judge` called two
    judge models through its own client — the second with no Group D member to file under
    until the founder added `reasoning_effort_evaluation` on 2026-09-25. A rule stated over
    the call site catches the next one on the day it is written.
    """
    own = path.read_text(encoding="utf-8")
    tree = ast.parse(own)
    records = any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "record"
        for node in ast.walk(tree)
    )
    assert records or "record_tier2_spend(" in own, (
        f"{path.name} calls the model and never records its usage. §18.9 Group D spend that "
        "reaches only a run report is not in the register."
    )
    assert "Activity." in own or "record_tier2_spend(" in own, (
        f"{path.name} calls the model without naming the activity its spend belongs to."
    )
