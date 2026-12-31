"""The deployed image's system libraries, its dependency groups and its build step for Docling's
models (§27, §32.1, §32.18, §32.44, §32.89).

`nixpacks.toml` is shared by every Railway service, so the last two are **opt-in** and cannot
touch a service that did not ask: a build command that ran `python` unconditionally would fail
every service whose image lacks the ingestion group, and an install command that always named
`--group ingest` would put Docling, torch and the OCR SDK into every image that never parses an
upload. What `api` cannot do without the group is start at all in production: its OCR
extension is `REFUSES`, so an image with no Azure SDK exits in the lifespan rather than serving
a product with no attachments.

What only a build can say (that the file is one Nixpacks can build, and that the image's Python
loads the libraries) is CI's `Deployed image` job, which builds it and renders PDFs in it.
"""

from __future__ import annotations

import ast
import importlib
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import cast

import pytest

NIXPACKS = Path(__file__).resolve().parents[2] / "nixpacks.toml"
PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"
PACKAGE = Path(__file__).resolve().parents[2] / "eulen"
DISTRIBUTIONS = {"PIL": "pillow", "pi_heif": "pi-heif"}
"""What installs a module that is not named after its distribution."""
MODULE = "eulen.knowledge.ingestion.structural"
INGEST_GROUP = "ingest"


def _phases() -> dict[str, dict[str, object]]:
    return cast(
        dict[str, dict[str, object]],
        tomllib.loads(NIXPACKS.read_text(encoding="utf-8"))["phases"],
    )


def _build_commands() -> list[str]:
    phases = _phases()
    commands: list[str] = phases["build"]["cmds"]  # type: ignore[assignment]
    return [command for command in commands if command != "..."]


def _install_commands() -> list[str]:
    phases = _phases()
    commands: list[str] = phases["install"]["cmds"]  # type: ignore[assignment]
    return [command for command in commands if command != "..."]


def test_the_libraries_a_pdf_needs_are_nix_libraries_and_the_fonts_are_apt_files() -> None:
    """The image's Python is Nix's, and its loader does not look where `apt` puts a library: a
    PDF library declared under `aptPkgs` is installed and never found (2026-12-30). The defaults
    stay, because they are what numpy and pandas load."""
    setup = _phases()["setup"]
    libraries = cast(list[str], setup["nixLibs"])
    packages = cast(list[str], setup["aptPkgs"])

    assert libraries[0] == "..."
    assert {"glib", "pango", "harfbuzz", "fontconfig"} <= set(libraries)
    assert packages[0] == "..."
    assert {"fontconfig-config", "fonts-noto-core"} <= set(packages)
    assert [name for name in packages if name.startswith("lib")] == []


def test_the_build_phase_extends_nixpacks_defaults_and_adds_one_command() -> None:
    phases = tomllib.loads(NIXPACKS.read_text(encoding="utf-8"))["phases"]

    assert phases["build"]["cmds"][0] == "..."
    assert len(_build_commands()) == 1


def test_the_command_names_a_module_that_exists_and_can_be_run() -> None:
    (command,) = _build_commands()

    assert f"python -m {MODULE}" in command
    module = importlib.import_module(MODULE)
    assert callable(module.main)


@pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX shell on this machine")
def test_a_service_that_did_not_opt_in_runs_nothing(tmp_path: Path) -> None:
    """The guard is a shell `if` on the variable, so for a service without it the command is
    inert: it does not start Python, which such a service's build may not even have."""
    (command,) = _build_commands()
    marker = tmp_path / "ran"
    stubbed = command.replace(f"python -m {MODULE}", f"touch {marker.as_posix()}")

    unset = subprocess.run(
        ["sh", "-c", stubbed], env={"PATH": "/usr/bin:/bin"}, check=False, capture_output=True
    )
    assert unset.returncode == 0
    assert not marker.exists()

    empty = subprocess.run(
        ["sh", "-c", stubbed],
        env={"PATH": "/usr/bin:/bin", "DOCLING_ARTIFACTS_PATH": ""},
        check=False,
        capture_output=True,
    )
    assert empty.returncode == 0
    assert not marker.exists()

    opted_in = subprocess.run(
        ["sh", "-c", stubbed],
        env={"PATH": "/usr/bin:/bin", "DOCLING_ARTIFACTS_PATH": "/app/docling-models"},
        check=False,
        capture_output=True,
    )
    assert opted_in.returncode == 0
    assert marker.exists()


def test_the_install_phase_extends_nixpacks_defaults_and_adds_one_command() -> None:
    phases = _phases()

    assert phases["install"]["cmds"][0] == "..."  # type: ignore[index]
    assert len(_install_commands()) == 1


def test_the_install_command_installs_the_ingest_group_and_nothing_else() -> None:
    """The base install runs first (Nixpacks' default); this command adds the one group the
    parsing services need. `--no-dev` keeps the development tree out, and naming no other group
    keeps the bake-off's local engines out of every deployed image."""
    (command,) = _install_commands()

    assert "uv sync" in command
    assert "--frozen" in command
    assert f"--group {INGEST_GROUP}" in command
    assert "--no-dev" in command
    assert "--all-groups" not in command
    assert "bakeoff" not in command
    assert "dev" not in command.replace("--no-dev", "")


@pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX shell on this machine")
def test_the_ingest_install_runs_only_for_a_service_that_opts_in(tmp_path: Path) -> None:
    """`api`, `worker-long-running` and `ingest` set `EULEN_INGEST_GROUP`; every other service
    leaves it unset, so their build is the base set alone rather than a second install."""
    (command,) = _install_commands()
    marker = tmp_path / "installed"
    stubbed = command.replace(
        f"uv sync --frozen --no-dev --group {INGEST_GROUP}", f"touch {marker.as_posix()}"
    )

    unset = subprocess.run(
        ["sh", "-c", stubbed], env={"PATH": "/usr/bin:/bin"}, check=False, capture_output=True
    )
    assert unset.returncode == 0
    assert not marker.exists()

    empty = subprocess.run(
        ["sh", "-c", stubbed],
        env={"PATH": "/usr/bin:/bin", "EULEN_INGEST_GROUP": ""},
        check=False,
        capture_output=True,
    )
    assert empty.returncode == 0
    assert not marker.exists()

    opted_in = subprocess.run(
        ["sh", "-c", stubbed],
        env={"PATH": "/usr/bin:/bin", "EULEN_INGEST_GROUP": "1"},
        check=False,
        capture_output=True,
    )
    assert opted_in.returncode == 0
    assert marker.exists()


def _dependency_groups() -> dict[str, list[str]]:
    groups = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["dependency-groups"]
    return {
        name: [requirement for requirement in requirements if isinstance(requirement, str)]
        for name, requirements in groups.items()
    }


def _names(requirements: list[str]) -> set[str]:
    names: set[str] = set()
    for requirement in requirements:
        name = requirement.split()[0]
        for separator in ("[", ">", "=", "<", "!"):
            name = name.split(separator)[0]
        names.add(name)
    return names


def test_the_ingest_group_carries_the_ocr_sdk_and_the_document_parsers() -> None:
    """What the install phase buys: the API's OCR extension and the image routes it publishes,
    and the heavy parsers only the ingestion roles import."""
    names = _names(_dependency_groups()[INGEST_GROUP])

    assert {
        "azure-ai-documentintelligence",
        "docling",
        "docling-parse",
        "pdfplumber",
    } <= names


def test_the_base_set_does_not_carry_the_ingestion_group() -> None:
    """The split is real: a service that does not opt in does not receive these packages, which
    is why the install phase can be the only difference between the two images."""
    base = _names(tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["dependencies"])

    assert base.isdisjoint(
        {"azure-ai-documentintelligence", "docling", "docling-parse", "pdfplumber"}
    )


@pytest.mark.parametrize(
    ("module", "needed"),
    [
        ("knowledge/external/pdf.py", {"pypdf", "pypdfium2"}),
        ("chat/attachment_context.py", {"pillow"}),
        ("knowledge/ingestion/render.py", {"pillow", "pi-heif"}),
    ],
)
def test_the_base_set_carries_what_a_service_without_the_group_reads_with(
    module: str, needed: set[str]
) -> None:
    """`worker-interactive` and `worker-scheduled` read PDFs from the web, and `worker-interactive`
    shows the model an attached picture (`vision_image`, through `render.single_image`), with the
    base set alone. The libraries are imported inside functions, so a missing one is met only by
    the file that needs it: `pypdf` by an Arabic page, `pi-heif` by an iPhone's photograph."""
    imported = {
        name.split(".")[0]
        for node in ast.walk(ast.parse((PACKAGE / module).read_text(encoding="utf-8")))
        if isinstance(node, ast.Import | ast.ImportFrom)
        for name in (
            [node.module or ""]
            if isinstance(node, ast.ImportFrom)
            else [alias.name for alias in node.names]
        )
    }
    libraries = {
        DISTRIBUTIONS.get(name, name)
        for name in imported - sys.stdlib_module_names - {"eulen", "config"}
    }
    base = _names(tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["dependencies"])

    assert needed <= libraries
    assert libraries <= base
