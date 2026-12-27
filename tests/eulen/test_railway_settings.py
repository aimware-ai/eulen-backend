"""The settings each Railway service is given (`OPERATIONS.md` §1).

They live on the services and nowhere in the repository, so the table in the runbook is what an
operator sets and compares against. These tests hold it to the files it points at.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG_AS_CODE = {"railway.json", "railway.toml"}
NOT_OURS = {".git", ".venv", "node_modules"}


def _settings() -> dict[str, dict[str, str]]:
    """The table's rows by service name, each a mapping from column to cell."""
    runbook = (ROOT / "OPERATIONS.md").read_text(encoding="utf-8")
    _, _, below = runbook.partition("### The settings of each Railway service\n")
    section, _, _ = below.partition("\n### ")
    header, _, *rows = [
        [cell.strip() for cell in line.strip("|").split(" | ")]
        for line in section.splitlines()
        if line.startswith("|")
    ]
    return {row[0].strip("`"): dict(zip(header, row, strict=True)) for row in rows}


def _dockerfiles() -> dict[str, str]:
    """The Dockerfile each service that does not use Nixpacks builds, by service name."""
    return {
        service: row["Builder"].strip("`")
        for service, row in _settings().items()
        if row["Builder"] != "`NIXPACKS`"
    }


def test_no_config_as_code_file_exists() -> None:
    """Railway's builder reads a `railway.json` or `railway.toml` at the repository root for every
    service built from it, over the service's own settings: one written for `api` would silently
    give each worker, the scheduler, the identity service and the diagram browser `api`'s start
    command and migrations. Anywhere else, no new service reads it, so it would only mislead."""
    found = []
    for directory, subdirectories, files in os.walk(ROOT):
        subdirectories[:] = [name for name in subdirectories if name not in NOT_OURS]
        found += [Path(directory, name) for name in files if name.lower() in CONFIG_AS_CODE]

    assert found == []


def test_every_service_has_its_settings() -> None:
    procfile = (ROOT / "Procfile").read_text(encoding="utf-8")
    processes = set(re.findall(r"^([\w-]+): ", procfile, re.M))

    settings = _settings()

    assert set(settings) == processes | {"diagram-browser", "auth"}
    assert {name for name, row in settings.items() if row["Start command"] == "`Procfile`"} == (
        processes
    )


def test_only_the_api_migrates() -> None:
    """Two services migrating in one deploy would race on the same schema."""
    migrating = {name for name, row in _settings().items() if row["Pre-deploy command"] != "none"}

    assert migrating == {"api"}


def test_each_image_is_built_from_a_dockerfile_its_service_watches() -> None:
    dockerfiles = _dockerfiles()

    assert set(dockerfiles) == {"diagram-browser", "auth"}
    for service, dockerfile in dockerfiles.items():
        assert (ROOT / dockerfile).is_file()
        watched = _settings()[service]["Watch patterns"].strip("`")
        assert dockerfile.startswith(watched.removesuffix("**"))


def test_no_deployed_dockerfile_declares_a_volume() -> None:
    """Railway refuses to build a Dockerfile with a `VOLUME` instruction; the volume is attached to
    the service instead."""
    for dockerfile in _dockerfiles().values():
        text = (ROOT / dockerfile).read_text(encoding="utf-8")
        assert not re.search(r"^\s*VOLUME\b", text, re.M | re.I), dockerfile
