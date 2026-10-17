"""The deployed image's build step for Docling's models (§32.88).

`nixpacks.toml` is shared by every Railway service, so what is asserted here is that the model
download is **opt-in** and cannot touch a service that did not ask: a build command that ran
`python` unconditionally would fail every service whose image lacks the ingestion group. The
invocation itself (that `python` resolves in Nixpacks' build phase) can only be confirmed by a
Railway build, and `OPERATIONS.md` says so.
"""

from __future__ import annotations

import importlib
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

NIXPACKS = Path(__file__).resolve().parents[2] / "nixpacks.toml"
MODULE = "eulen.knowledge.ingestion.structural"


def _build_commands() -> list[str]:
    phases = tomllib.loads(NIXPACKS.read_text(encoding="utf-8"))["phases"]
    return [command for command in phases["build"]["cmds"] if command != "..."]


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
