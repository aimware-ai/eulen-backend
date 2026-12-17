"""A path a document names is a file in the repository, or the document says it is not (§8.8).

Eleven references named files that do not exist: a proposed design whose six modules were never
written, and a calibration tool two documents cite after it was removed. A reader follows a path
in a document expecting to land on the thing it describes, so one that leads nowhere has to say
why. The three kinds that are legitimately absent are *removed* (the document is a record of the
removal), *not built* (a specification that has not been adopted) and *not tracked* (an output a
command writes and git ignores); each is declared below with its reason, and nothing else may be.

The check is the allow-list's mirror image as well: an entry whose path now exists, or that no
document names any more, fails, so a declaration cannot outlive the reference it excuses.
"""

from __future__ import annotations

import itertools
import re
import subprocess
from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[2]

EVALUATIONS: Final = "docs/evaluations/"
"""Each directory under it evaluates someone else's repository or product, and cites that
source's own files."""

VENDORED: Final = "vendors/"
"""Vendored services, whose documents name paths relative to their own directory."""

NAMED_ROOTS: Final = ("eulen", "tools", "tests", "eval", "config", "deploy", "economics")
"""The top-level directories of this repository that a document names files under."""

PATH: Final = re.compile(
    r"(?<![\w/.\-@:~])"
    rf"((?:{'|'.join(NAMED_ROOTS)})/[\w\-./{{}},]*[\w}}]\.(?:py|md|jsonl?|toml|ya?ml|sql|sh|txt))"
    r"(?![\w/])"
)

REMOVED: Final = "removed; the document that names it says so"
NOT_BUILT: Final = "a proposed specification, marked [OPEN] and not built, in its own document"
NOT_TRACKED: Final = "written by a command and ignored by git"

JUDGE_AGREEMENT_OWED: Final = (
    "written by `tools.judge_validation agree` only when the Arabic judge is validated on the "
    "committed answers; archived with the 2026-10-22 answers on the 2026-12-12 regeneration"
)

WHILE_DECLARED: Final = (
    "written only while a module is reconciled, and absent since the hold record of 2026-12-15 "
    "measured every module it does not defer"
)

LADDER: Final = "EULEN_PROVIDER_LADDER_ARCHITECTURE.md"

DECLARED_ABSENT: Final[dict[tuple[str, str], str]] = {
    ("EULEN_BACKEND_ARCHITECTURE.md", "eval/economics/holds/reconciled.json"): WHILE_DECLARED,
    ("OPERATIONS.md", "eval/economics/holds/reconciled.json"): WHILE_DECLARED,
    ("EULEN_BACKEND_ARCHITECTURE.md", "eulen/knowledge/external/providers/elicit.py"): REMOVED,
    ("OPERATIONS.md", "tools/aux_calibration.py"): REMOVED,
    ("eval/economics/REPORT.md", "tools/aux_calibration.py"): REMOVED,
    ("MERGE_RECONCILIATION.md", "tests/tools/test_aux_calibration.py"): REMOVED,
    (
        "MERGE_RECONCILIATION.md",
        "tests/eulen/workspace/test_export_charging.py",
    ): "removed in the merge the document records, and never on main",
    (LADDER, "eulen/inference/lanes.py"): NOT_BUILT,
    (LADDER, "eulen/inference/health.py"): NOT_BUILT,
    (LADDER, "eulen/inference/ladder.py"): NOT_BUILT,
    (LADDER, "eulen/inference/adapters/deepseek.py"): NOT_BUILT,
    (LADDER, "eulen/inference/adapters/deepinfra.py"): NOT_BUILT,
    (LADDER, "eulen/inference/adapters/openrouter.py"): NOT_BUILT,
    ("ITEM_6_FINAL_REPORT.md", "eval/papers/raw-v1.jsonl"): NOT_TRACKED,
    ("OPERATIONS.md", "eval/papers/raw-v1.jsonl"): NOT_TRACKED,
    (
        "eval/memory/PREREGISTRATION.md",
        "eval/memory/v2.freeze.json",
    ): "written once, before the held-out set is first read, which has not happened",
    ("OPERATIONS.md", "eval/gold/v2/judge_agreement.json"): JUDGE_AGREEMENT_OWED,
    (
        "eval/gold/v2/validation/archive-2026-10-20/audit/preregistration.md",
        "eval/gold/v2/judge_agreement.json",
    ): JUDGE_AGREEMENT_OWED,
}
"""Every (document, path) pair that is named and absent, and why that is right."""


def _tracked() -> frozenset[str]:
    listed = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    return frozenset(line for line in listed.splitlines() if line)


def _expand(token: str) -> list[str]:
    """`a/{b,c}.py` as `a/b.py` and `a/c.py`; a token with an unbalanced brace names nothing."""
    opening = token.find("{")
    if opening < 0:
        return [token]
    closing = token.find("}", opening)
    if closing < 0:
        return []
    head, tail = token[:opening], token[closing + 1 :]
    return list(
        itertools.chain.from_iterable(
            _expand(f"{head}{option}{tail}") for option in token[opening + 1 : closing].split(",")
        )
    )


def _documents(tracked: frozenset[str]) -> list[str]:
    """This repository's own markdown: not the evaluations of other repositories, and not the
    verbatim copies pinned from elsewhere (each has a `.provenance.md` beside it)."""
    pinned = {
        name.removesuffix(".provenance.md") + ".md" for name in tracked if "provenance" in name
    }
    return sorted(
        name
        for name in tracked
        if name.endswith(".md")
        and not name.endswith(".provenance.md")
        and name not in pinned
        and not name.startswith((EVALUATIONS, VENDORED))
    )


def _unresolved() -> set[tuple[str, str]]:
    tracked = _tracked()
    directories = {parent for name in tracked for parent in map(str, Path(name).parents)}
    found: set[tuple[str, str]] = set()
    for document in _documents(tracked):
        text = (ROOT / document).read_text(encoding="utf-8")
        for token in PATH.findall(text):
            for path in _expand(token):
                if path not in tracked and path not in directories:
                    found.add((document, path))
    return found


def test_every_path_a_document_names_exists_or_says_it_does_not() -> None:
    undeclared = sorted(_unresolved() - set(DECLARED_ABSENT))

    assert not undeclared, (
        "these documents name a file that is not in the repository; correct the path, or "
        f"declare it absent with a reason in DECLARED_ABSENT: {undeclared}"
    )


def test_no_declaration_outlives_the_reference_it_excuses() -> None:
    stale = sorted(set(DECLARED_ABSENT) - _unresolved())

    assert not stale, f"these are declared absent but are present, or no longer named: {stale}"
