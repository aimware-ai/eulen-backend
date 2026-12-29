"""The dependency audit, the licence gate and the update bot.

All three fail in silence: an audit that gained an exception for something that ships, or that
skipped a package it could not check, still exits 0 and reads as coverage, and so does a weekly run
of the bot that proposes nothing. What is asserted here is the shape that keeps a pass meaning
something — the deployed set carries no exception, the exceptions that exist are dated, nothing the
scanner cannot read is skipped, the bot is told of every version this project rules out — and that
`build` cannot run without the audit.
"""

from __future__ import annotations

import re
import tomllib
from collections import defaultdict
from importlib import metadata
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"


def _jobs() -> dict[str, Any]:
    jobs: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    return jobs


def _step(job: str, name: str) -> dict[str, Any]:
    steps: list[dict[str, Any]] = _jobs()[job]["steps"]
    return next(step for step in steps if step.get("name") == name)


def _command(job: str, name: str) -> str:
    """The step's script on one line, with the shell's `\\` line continuations removed."""
    return " ".join(str(_step(job, name)["run"]).replace("\\\n", " ").split())


DEPLOYED_ADVISORIES = ["CVE-2026-137940"]


def test_the_deployed_set_carries_only_its_dated_exception() -> None:
    """Accepted by the founders on 2026-12-22 (§32.129): Pillow's `ImageMath`, which Eulen does
    not run. It has its reason beside it, a review date and the condition that removes it."""
    command = _command("audit", "pip-audit the deployed set")
    text = WORKFLOW.read_text(encoding="utf-8")

    assert '"$RUNNER_TEMP"/audit-deployed-*.txt' in command
    assert re.findall(r"--ignore-vuln (\S+)", command) == DEPLOYED_ADVISORIES
    assert re.search(r"#   CVE-2026-137940  pillow ", text), "Pillow's has no reason beside it"
    assert re.search(r"Review it by 20\d\d-\d\d-\d\d", text), "no review date"


def test_nothing_installed_names_the_module_the_accepted_advisory_is_in() -> None:
    """The exception holds only while this does. The division is inside `PIL.ImageMath`, which
    runs when something evaluates an expression with it and at no other time: no module of
    Eulen's names it, and neither does any installed package that asks for Pillow."""
    ours = [
        path
        for directory in ("eulen", "config", "tools", "economics", "vendors")
        for path in (ROOT / directory).rglob("*.py")
    ]
    theirs = [
        Path(str(file.locate()))
        for distribution in metadata.distributions()
        if any(re.match(r"(?i)pillow(?![\w.-])", asked) for asked in distribution.requires or [])
        for file in distribution.files or []
        if file.suffix == ".py"
    ]

    assert theirs, "no installed package asks for Pillow, so none was read"
    assert [
        str(path)
        for path in ours + theirs
        if "ImageMath" in path.read_text(encoding="utf-8", errors="replace")
    ] == []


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


ORJSON_ADVISORIES = ["PYSEC-2026-4403", "PYSEC-2026-4404", "PYSEC-2026-4405", "PYSEC-2026-4406"]


def test_the_exceptions_are_the_four_orjson_advisories_and_each_is_dated() -> None:
    """Accepted by the founders on 2026-12-11 (§32.119): `orjson` has no fixed release and is
    reachable only from the development group. Each ignore needs its reason beside it, and the
    four need a review date and the condition that removes them. The deployed set's one (§32.129)
    follow, since every group holds the deployed set."""
    command = _command("audit", "pip-audit every dependency group")
    ignored = re.findall(r"--ignore-vuln (\S+)", command)
    text = WORKFLOW.read_text(encoding="utf-8")

    assert ignored == ORJSON_ADVISORIES + DEPLOYED_ADVISORIES
    for advisory in ORJSON_ADVISORIES:
        assert re.search(rf"#   {advisory}  orjson ", text), f"{advisory} has no reason beside it"
    assert re.search(r"Review all four by 20\d\d-\d\d-\d\d", text), "no review date"
    assert re.search(r"as soon as `orjson` publishes a\s+#\s+fixed release", text), "no end"


def _reachable(lock: dict[str, Any], roots: list[dict[str, Any]]) -> set[str]:
    """Every package a set of lock edges can install, on any platform: markers are not read, so
    the answer can only be wider than what one machine installs, never narrower. An edge that
    names no version follows every locked entry of that name (`torch` is locked twice)."""
    entries: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for package in lock["package"]:
        entries[package["name"]].append(package)
    visited: set[tuple[str, str, str]] = set()
    pending = list(roots)
    while pending:
        edge = pending.pop()
        for package in entries[edge["name"]]:
            if edge.get("version", package["version"]) != package["version"]:
                continue
            for extra in ["", *edge.get("extra", [])]:
                node = (package["name"], package["version"], extra)
                if node in visited:
                    continue
                visited.add(node)
                if extra:
                    pending.extend(package.get("optional-dependencies", {}).get(extra, []))
                else:
                    pending.extend(package.get("dependencies", []))
    return {name for name, _, _ in visited}


def test_orjson_is_reachable_from_the_development_group_only() -> None:
    """The exceptions hold only while this does: the deployed images install the base set and
    `ingest` (`test_the_deployed_set_is_what_the_images_install`), and neither reaches `orjson`."""
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    project = next(package for package in lock["package"] if package["name"] == "eulen-backend")
    groups = project["dev-dependencies"]

    deployed = _reachable(lock, project["dependencies"] + groups["ingest"])
    development = _reachable(lock, groups["dev"])

    assert "orjson" not in deployed
    assert "orjson" in development


def test_the_two_resolved_advisories_stay_so() -> None:
    """`ragas` at the release that fixes GHSA-95ww-475f-pr4f, and `diskcache` — GHSA-w8v5-vhqr-4h9v,
    with no fixed release — excluded from resolution, so the lock has nothing it applies to."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    versions = {package["name"]: package["version"] for package in lock["package"]}

    assert "diskcache" in project["tool"]["uv"]["exclude-dependencies"]
    assert "diskcache" not in versions
    assert tuple(int(part) for part in versions["ragas"].split(".")[:3]) >= (0, 4, 4)


def test_the_update_bot_is_told_of_every_version_this_project_rules_out() -> None:
    """It tries to lift a cap it is not told of, and one package can cost the week's whole batch
    in a run that is green: `sentry-sdk` 3 did from 2026-12-12, capped on 2026-11-23 in
    `pyproject.toml` alone."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    settings = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    python = next(bot for bot in settings["updates"] if bot["package-ecosystem"] == "uv")
    ignored = {entry["dependency-name"]: entry["versions"] for entry in python["ignore"]}

    capped = {
        cap[1]: [f">={cap[2]}"]
        for group in [project["project"]["dependencies"], *project["dependency-groups"].values()]
        for requirement in group
        if (cap := re.match(r"([\w-]+)[^;]*<([\d.]+)", requirement))
    }

    assert capped
    assert {name: ignored.get(name) for name in capped} == capped


def test_build_cannot_run_without_the_audit() -> None:
    assert "audit" in _jobs()["build"]["needs"]


def test_the_licence_gate_runs_after_everything_is_installed() -> None:
    """The gate reads installed metadata, so it is only as wide as the environment it runs in."""
    names = [step.get("name") for step in _jobs()["lint"]["steps"]]

    assert names.index("Licences") > names.index("Install dependencies")
    assert "--all-groups" in _command("lint", "Install dependencies")
    assert _command("lint", "Licences").endswith("python -m tools.licences")
