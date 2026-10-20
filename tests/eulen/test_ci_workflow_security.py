"""`zizmor` as a gate, and the suppressions it is asked to honour.

The workflows and the composite action are code that runs with a token beside credentials, and
until this job existed nothing checked their shape: the pins, the `permissions:` blocks and the
absence of `pull_request_target` were correct by convention and unverified. A gate whose findings
move with the scanner's version is not one whose pass means anything, and a suppression written
without a reason is a decision nobody is asked to revisit — so what is asserted here is the pinned
version, the offline mode, that `build` cannot run without the gate, and that every suppression in
the tree states what it suppresses and why.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"


def _jobs() -> dict[str, Any]:
    jobs: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    return jobs


def _step() -> dict[str, Any]:
    steps = _jobs()["workflow-security"]["steps"]
    name = "Audit the workflows and composite actions"
    return next(step for step in steps if step.get("name") == name)


def test_the_scanner_is_pinned_to_an_exact_version_and_reads_offline() -> None:
    command = " ".join(str(_step()["run"]).split())

    assert 'uvx --from "zizmor==1.31.1" zizmor' in command
    assert "--offline" in command
    assert "--persona=regular" in command
    assert "--no-exit-codes" not in command, "a finding must fail the job"


def test_the_gate_publishes_nothing_and_needs_no_credential() -> None:
    job = _jobs()["workflow-security"]

    assert "environment" not in job, "it reads YAML; it needs no secret and no environment"
    assert "secrets." not in str(_step())


def test_build_cannot_run_without_the_workflow_gate() -> None:
    assert "workflow-security" in _jobs()["build"]["needs"]


SUPPRESSION = re.compile(r"#\s*zizmor: ignore\[(\w+)\]")


def test_every_suppression_states_its_audit_and_carries_a_reason() -> None:
    """A suppression is a decision. Each names the audit it silences, and the comment block
    above it says why the finding is not a defect — never a bare marker."""
    offenders: list[str] = []
    for path in sorted((ROOT / ".github").rglob("*.yml")):
        lines = path.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            found = SUPPRESSION.search(line)
            if found is None:
                continue
            above = [text.strip() for text in lines[max(0, index - 4) : index] if text.strip()]
            reasoning = " ".join(text.lstrip("# ").strip() for text in above)
            if len(reasoning.split()) < 8:
                offenders.append(f"{path.relative_to(ROOT)}:{index + 1}")

    assert offenders == []
