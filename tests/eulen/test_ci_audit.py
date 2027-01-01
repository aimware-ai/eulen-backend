"""The dependency audit, the licence gate and the update bot.

All three fail in silence: an audit that gained an exception for something that ships, or that
skipped a package it could not check, still exits 0 and reads as coverage, and so does a weekly run
of the bot that proposes nothing. What is asserted here is the shape that keeps a pass meaning
something — the deployed set carries no exception, the exceptions that exist are dated, nothing the
scanner cannot read is skipped, the bot is told of every version this project rules out — and that
`build` cannot run without the audit.
"""

from __future__ import annotations

import importlib
import re
import tomllib
from collections import defaultdict
from importlib import metadata
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
REFUSAL = ROOT / "eulen" / "__init__.py"
"""Where Pillow's `ImageMath` is refused to every process (§32.129)."""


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


def test_no_source_of_eulens_or_of_a_package_declaring_pillow_names_image_math() -> None:
    """The exception holds only while this does. The division is inside `PIL.ImageMath`, which
    runs when something evaluates an expression with it and at no other time.

    What is read: Eulen's own Python files, and those of every installed distribution that
    declares Pillow, under an extra or not. What is not seen: a package that uses Pillow without
    declaring it, a compiled module, and a name built at run time; those are what the refusal
    below is for. The search is for the bytes, so a comment that names the module fails this
    too, on purpose: it is then read by a person. One file names it, to refuse it.
    """
    ours = [
        path
        for directory in ("eulen", "config", "tools", "economics", "vendors")
        for path in (ROOT / directory).rglob("*.py")
        if path != REFUSAL
    ]
    theirs = [
        Path(str(file.locate()))
        for distribution in metadata.distributions()
        if any(re.match(r"(?i)pillow(?![\w.-])", asked) for asked in distribution.requires or [])
        for file in distribution.files or []
        if file.suffix == ".py"
    ]

    assert theirs, "no installed package declares Pillow, so none was read"
    assert [str(path) for path in ours + theirs if b"ImageMath" in path.read_bytes()] == []


@pytest.mark.parametrize("module", ["PIL.ImageMath", "PIL._imagingmath"])
def test_no_process_of_eulens_can_import_image_math(module: str) -> None:
    """What the source search cannot see is refused instead: `eulen/__init__.py`, which every
    process of Eulen's imports first, stops the import of the module and of the compiled one
    it calls, so the division cannot run whoever asks for it. Pillow is installed here, so
    without the refusal both would import."""
    importlib.import_module("eulen")

    assert metadata.version("pillow")
    with pytest.raises(ImportError):
        importlib.import_module(module)


def test_the_refusal_lasts_exactly_as_long_as_the_exception() -> None:
    """They are removed together, when the lock moves to a fixed Pillow (§32.129). A refusal
    left behind after that is dead code, and it would give a package that comes to need the
    module an error that names no reason."""
    refused = b'sys.modules["PIL.ImageMath"] = None' in REFUSAL.read_bytes()

    assert refused == ("CVE-2026-137940" in DEPLOYED_ADVISORIES)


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


def test_every_group_carries_no_exception_of_its_own() -> None:
    """Every group holds the deployed set, so its one advisory (§32.129) is ignored there by the
    same ID, and nothing else is: `orjson`'s four, ignored from 2026-12-11, left with the package
    (§32.119)."""
    command = _command("audit", "pip-audit every dependency group")

    assert re.findall(r"--ignore-vuln (\S+)", command) == DEPLOYED_ADVISORIES


def test_the_resolved_advisories_stay_so() -> None:
    """`ragas` at the release that fixes GHSA-95ww-475f-pr4f, and the two packages with no fixed
    release — `diskcache` (GHSA-w8v5-vhqr-4h9v) and `orjson` (PYSEC-2026-4403 to -4406) — excluded
    from resolution, so the lock has nothing their advisories apply to."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    versions = {package["name"]: package["version"] for package in lock["package"]}

    assert project["tool"]["uv"]["exclude-dependencies"] == ["diskcache", "orjson"]
    assert "diskcache" not in versions
    assert "orjson" not in versions
    assert tuple(int(part) for part in versions["ragas"].split(".")[:3]) >= (0, 4, 4)


def test_the_exclusion_of_orjson_is_dated() -> None:
    """The update bot cannot see a package the lock does not hold, so nothing would prompt the
    exclusion's removal. It carries what the four ignores it replaced carried (§32.119): a review
    date and the condition that ends it, written beside it."""
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    note = re.sub(r"\n# ?", " ", text[: text.index("exclude-dependencies = ")])

    assert re.search(r"Review `orjson`'s exclusion by 20\d\d-\d\d-\d\d", note), "no review date"
    assert "remove it as soon as `orjson` publishes a fixed release" in note, "no end"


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
