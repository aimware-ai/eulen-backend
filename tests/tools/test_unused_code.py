"""The §8.9 dead-code rule (`tools/unused_code.py`).

The rule is the only thing in this repository that reports a definition no caller reaches —
`ruff`'s `F` covers unused imports and locals and stops there — so a rule that quietly stopped
detecting, or that kept passing on an allowance whose definition had gone, would read as
coverage of a standard nothing was checking. These cover both directions: a dead definition is
reported, an allowance that matches one is honoured, and an allowance that no longer matches
one is reported too — which is what makes the allow-list a set of live claims rather than a
list of exemptions that outlive their reasons. `tools/model_experience`'s suite exists for the
same reason and states it the same way.

**Every case is built in `tmp_path` rather than run against the real tree**, so the assertions
are about the rule and not about today's contents of `eulen/`: a test that pinned the
repository's own findings would fail the moment somebody added a definition, which is the
gate's job rather than the suite's, and would pass for the wrong reason if the rule broke and
the tree happened to be clean.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

import pytest

from tools.unused_code import SCAN_ROOTS, Allowance, check

DEAD: Final = "def orphaned() -> int:\n    return 1\n"
"""One module-level definition, and nothing in the project that references it."""


def _project(
    root: Path, monkeypatch: pytest.MonkeyPatch, *, allowances: tuple[Allowance, ...]
) -> None:
    """A scan-root tree in `root` holding `DEAD`, with the rule's allow-list pinned.

    `ALLOWANCES` is the rule's own reading of this repository, so a case that needs one entry
    replaces it rather than appending to it: an allowance from the real list would be reported
    as stale here whatever the case was testing, and the assertions would be about the
    repository again.
    """
    for scanned in SCAN_ROOTS:
        (root / scanned).mkdir(parents=True, exist_ok=True)
    (root / SCAN_ROOTS[0] / "sample.py").write_text(DEAD, encoding="utf-8")
    monkeypatch.setattr("tools.unused_code.ALLOWANCES", allowances)


def test_a_dead_definition_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The rule's whole purpose, in the smallest project it can be asked about."""
    _project(tmp_path, monkeypatch, allowances=())

    found = check(tmp_path)

    assert len(found) == 1, found
    assert "orphaned" in found[0].message
    assert found[0].line == 1, "the line is what lets an editor jump to the definition"


def test_an_allowance_that_matches_suppresses_its_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An allowed name is not reported — the half of the mechanism that keeps the gate green."""
    _project(
        tmp_path,
        monkeypatch,
        allowances=(
            Allowance(
                path=f"{SCAN_ROOTS[0]}/sample.py",
                name="orphaned",
                kind="function",
                reason="a reference vulture cannot see, as the real entries each name",
            ),
        ),
    )

    assert check(tmp_path) == []


def test_an_allowance_that_no_longer_matches_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exemption that outlived its reason, which is the failure mode of every allow-list.

    Both directions at once: the definition nothing references is still reported, and the
    entry claiming to cover a different name is reported as no longer being a claim about
    this code.
    """
    _project(
        tmp_path,
        monkeypatch,
        allowances=(
            Allowance(
                path=f"{SCAN_ROOTS[0]}/sample.py",
                name="something_this_project_does_not_define",
                kind="function",
                reason="a name that was deleted, leaving the entry behind",
            ),
        ),
    )

    found = check(tmp_path)

    assert any("no longer matches a finding" in violation.message for violation in found), found
    assert any("orphaned" in violation.message for violation in found), found


def test_a_scan_root_that_moved_is_reported(tmp_path: Path) -> None:
    """A root that no longer exists would silently shrink what the rule covers.

    The same hole `tools/model_experience` closes for a declared glob that matches nothing: a
    rule enforcing less while still passing is worse than one that fails, because it reads as
    coverage. Asserted on an empty tree, where every declared root is missing — which is also
    the case that must not need the analyser installed to answer.
    """
    found = check(tmp_path)

    assert len(found) == len(SCAN_ROOTS), found
    assert all("scan root does not exist" in violation.message for violation in found), found
