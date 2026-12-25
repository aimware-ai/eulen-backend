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
    steps: list[dict[str, Any]] = _jobs()["workflow-security"]["steps"]
    name = "Audit the workflows and composite actions"
    return next(step for step in steps if step.get("name") == name)


def test_the_scanner_is_pinned_to_an_exact_version_and_reads_offline() -> None:
    command = " ".join(str(_step()["run"]).split())

    assert 'uvx --from "zizmor==1.31.1" zizmor' in command
    assert "--offline" in command
    assert "--persona=regular" in command
    assert "--no-exit-codes" not in command, "a finding must fail the job"


def test_the_scanner_loads_no_configuration_the_reviewed_tree_supplies() -> None:
    """A `zizmor.yml` in the tree is attacker-controlled input to the gate.

    zizmor discovers its configuration from the scanned paths, so a pull request could add
    one that disables audits and have the gate pass over its own changes. `--no-config`
    reads none of it; ignore comments are honoured from the source instead, which is what
    the seven calibrated suppressions rely on.
    """
    command = " ".join(str(_step()["run"]).split())

    assert "--no-config" in command


def test_the_gate_publishes_nothing_and_needs_no_credential() -> None:
    job = _jobs()["workflow-security"]

    assert "environment" not in job, "it reads YAML; it needs no secret and no environment"
    assert "secrets." not in str(_step())


def test_build_cannot_run_without_the_workflow_gate() -> None:
    assert "workflow-security" in _jobs()["build"]["needs"]


SUPPRESSION = re.compile(r"#\s*zizmor: ignore\[(\w+)\]")

ACCEPTED_AUDITS = {"artipacked"}
"""The only audit id the calibration accepted a suppression for: a checkout whose token must
persist because the job commits its evidence to a branch of its own. A suppression for any
other audit is a new decision, and it has to be made deliberately rather than inherited."""


def test_no_configuration_file_could_disable_an_audit_from_inside_the_tree() -> None:
    """`--no-config` is what makes this safe, but a config file in the tree is still a trap
    for anyone who runs zizmor by hand: they would audit under settings the code supplied."""
    configs = [
        path.relative_to(ROOT)
        for path in ROOT.rglob("zizmor.y*ml")
        if path.is_file() and ".git" not in path.parts
    ]

    assert configs == []


def test_every_suppression_is_one_the_calibration_approved_and_states_a_reason() -> None:
    """A suppression is a decision. Each names an audit the calibration accepted, and the
    comment block above it says why the finding is not a defect — never a bare marker."""
    offenders: list[str] = []
    for path in sorted((ROOT / ".github").rglob("*.y*ml")):
        lines = path.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            found = SUPPRESSION.search(line)
            if found is None:
                continue
            above = [text.strip() for text in lines[max(0, index - 4) : index] if text.strip()]
            reasoning = " ".join(text.lstrip("# ").strip() for text in above)
            if found.group(1) not in ACCEPTED_AUDITS or len(reasoning.split()) < 8:
                offenders.append(f"{path.relative_to(ROOT)}:{index + 1}")

    assert offenders == []
