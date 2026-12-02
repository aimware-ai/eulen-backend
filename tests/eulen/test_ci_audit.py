"""The dependency audit and the licence gate, as `ci.yml` wires them.

Both are gates whose failure mode is silence: an audit that gained an exception for something that
ships, or that skipped a package it could not check, still exits 0 and reads as coverage. What is
asserted here is the shape that keeps a pass meaning something — the deployed set carries no
exception, the exceptions that exist are dated, nothing the scanner cannot read is skipped — and
that `build` cannot run without it.
"""

from __future__ import annotations

import tomllib
from collections import defaultdict
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"


def _jobs() -> dict[str, Any]:
    jobs: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    return jobs


def _step(job: str, name: str) -> dict[str, Any]:
    return next(step for step in _jobs()[job]["steps"] if step.get("name") == name)


def _command(job: str, name: str) -> str:
    """The step's script on one line, with the shell's `\\` line continuations removed."""
    return " ".join(str(_step(job, name)["run"]).replace("\\\n", " ").split())


def test_the_deployed_set_is_audited_with_no_exception() -> None:
    command = _command("audit", "pip-audit the deployed set")

    assert '"$RUNNER_TEMP"/audit-deployed-*.txt' in command
    assert "--ignore-vuln" not in command


def test_the_deployed_set_is_what_the_images_install() -> None:
    """`nixpacks.toml` names the install the parsing images run; the export must be the same
    one, not a guess. The Procfile names the variable a service sets to receive it."""
    nixpacks = (ROOT / "nixpacks.toml").read_text(encoding="utf-8")
    procfile = (ROOT / "Procfile").read_text(encoding="utf-8")
    export = _command("audit", "Export the deployed set and every group")

    assert "EULEN_INGEST_GROUP" in nixpacks
    assert "--no-dev --group ingest" in nixpacks
    assert "EULEN_INGEST_GROUP=1" in procfile
    assert "--no-dev --group ingest" in export
    assert "export-deployed.txt" in export


def test_both_audits_read_every_platforms_pins_not_the_runners() -> None:
    """#98: a marker false on the Linux runner made pip-audit skip the line, so both exports go
    through `tools/audit_requirements.py`, and each audit loops over every file it writes."""
    export = _command("audit", "Export the deployed set and every group")

    for name, audit in (
        ("deployed", "pip-audit the deployed set"),
        ("all-groups", "pip-audit every dependency group"),
    ):
        assert (
            "python tools/audit_requirements.py "
            f'"$RUNNER_TEMP/export-{name}.txt" "$RUNNER_TEMP/audit-{name}"'
        ) in export, name
        command = _command("audit", audit)
        assert command.startswith(f'for requirements in "$RUNNER_TEMP"/audit-{name}-*.txt; do')
        assert '--requirement "$requirements"' in command, name


def test_the_lock_pins_one_release_of_each_package_on_every_platform() -> None:
    """#98's other half: the lock forked `transformers` into 5.8.1 for macOS and 5.16.1 for
    everywhere else, and the macOS release carried two advisories nobody saw. A fork like that
    is a release this project runs somewhere without having chosen it, so it fails here and is
    unified or decided. Two builds of one release are not a fork: the local label after `+`
    names a build (`torch 2.14.1` for macOS, `2.14.1+cpu` from the CPU index elsewhere)."""
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    releases: dict[str, set[str]] = defaultdict(set)
    for package in lock["package"]:
        releases[package["name"]].add(package["version"].split("+")[0])

    assert {name: sorted(seen) for name, seen in releases.items() if len(seen) > 1} == {}


def test_both_audits_read_every_package_and_use_the_pinned_scanner() -> None:
    """`--strict` makes a package the scanner cannot read a failure instead of a skipped line,
    and OSV is the source that reads the CPU PyTorch wheels the default one cannot see."""
    for name in ("pip-audit the deployed set", "pip-audit every dependency group"):
        command = _command("audit", name)

        assert 'pip-audit==2.10.1" pip-audit' in command, name
        assert "--strict" in command, name
        assert "-s osv" in command, name
        assert "--no-deps --disable-pip" in command, name


def test_neither_audit_carries_an_exception() -> None:
    """Every dependency group fails on any finding too, since 2026-11-16: the last two accepted
    advisories were resolved rather than renewed (`test_the_two_resolved_advisories_stay_so`)."""
    command = _command("audit", "pip-audit every dependency group")

    assert "--ignore-vuln" not in command


def test_the_two_resolved_advisories_stay_so() -> None:
    """`ragas` at the release that fixes GHSA-95ww-475f-pr4f, and `diskcache` — GHSA-w8v5-vhqr-4h9v,
    with no fixed release — excluded from resolution, so the lock has nothing it applies to."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    versions = {package["name"]: package["version"] for package in lock["package"]}

    assert "diskcache" in project["tool"]["uv"]["exclude-dependencies"]
    assert "diskcache" not in versions
    assert tuple(int(part) for part in versions["ragas"].split(".")[:3]) >= (0, 4, 4)


def test_build_cannot_run_without_the_audit() -> None:
    assert "audit" in _jobs()["build"]["needs"]


def test_the_licence_gate_runs_after_everything_is_installed() -> None:
    """The gate reads installed metadata, so it is only as wide as the environment it runs in."""
    names = [step.get("name") for step in _jobs()["lint"]["steps"]]

    assert names.index("Licences") > names.index("Install dependencies")
    assert "--all-groups" in _command("lint", "Install dependencies")
    assert _command("lint", "Licences").endswith("python -m tools.licences")
