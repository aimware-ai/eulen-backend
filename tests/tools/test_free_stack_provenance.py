"""What a run header pins, and what it must never contain (C4)."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path

import pytest

from config.base import AppSettings
from tools import free_stack_provenance as provenance


def keyed(settings: AppSettings) -> AppSettings:
    return settings.model_copy(
        update={
            "openalex_api_key": "openalex-secret-value",
            "springer_nature_api_key": None,
            "pubmed_api_key": "pubmed-secret-value",
            "core_api_key": "core-secret-value",
            "semantic_scholar_api_key": None,
            "crossref_contact_email": "person@example.org",
            "inference_api_key": "inference-secret-value",
        }
    )


def test_a_digest_does_not_depend_on_the_checkouts_line_endings() -> None:
    assert provenance.digest_text("a\nb\n") == provenance.digest_text("a\r\nb\r\n")
    assert provenance.digest_text("a\nb\n") != provenance.digest_text("a\nc\n")


def test_the_code_digest_moves_when_a_file_changes_or_is_renamed(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("one\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("two\n", encoding="utf-8")
    base = provenance.digest_files(["a.py", "b.py"], root=tmp_path)

    (tmp_path / "a.py").write_text("changed\n", encoding="utf-8")
    edited = provenance.digest_files(["a.py", "b.py"], root=tmp_path)
    (tmp_path / "a.py").write_text("one\n", encoding="utf-8")
    (tmp_path / "c.py").write_text("one\n", encoding="utf-8")
    renamed = provenance.digest_files(["c.py", "b.py"], root=tmp_path)

    assert len({base, edited, renamed}) == 3
    assert provenance.digest_files(["b.py", "a.py"], root=tmp_path) == base  # order-independent


def test_the_retrieval_code_it_pins_exists() -> None:
    """A path in the list that no longer exists would make every header raise."""
    assert len(provenance.digest_files(provenance.RETRIEVAL_CODE)) == 64


def test_git_is_none_where_git_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*_a: object, **_k: object) -> None:
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", missing)

    assert provenance.git("rev-parse", "HEAD") is None


def test_git_is_none_where_the_command_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing(*_a: object, **_k: object) -> None:
        raise subprocess.CalledProcessError(128, "git")

    monkeypatch.setattr(subprocess, "run", failing)

    assert provenance.git("status") is None


def test_the_header_records_the_run_without_a_single_credential(
    settings: AppSettings,
) -> None:
    configured = keyed(settings)

    header = provenance.header(
        "discover",
        split="heldout",
        network="developer-workstation",
        settings=configured,
        inputs={"queries": "abc"},
        now=datetime(2026, 9, 30, 12, tzinfo=UTC),
    )

    assert header["kind"] == "run" and header["stage"] == "discover"
    assert header["now_year"] == 2026
    assert header["network"] == "developer-workstation"
    assert header["settings"]["providers_configured"] == {
        "openalex": True,
        "springer": False,
        "pubmed": True,
        "core": True,
        "semanticscholar": False,
        "contact_email": True,
    }
    assert header["settings"]["providers_authenticated"] == ["core", "openalex", "pubmed"]
    assert len(header["retrieval_code_sha256"]) == 64
    assert len(header["run"]) == 12
    text = json.dumps(header)
    for secret in (
        "openalex-secret-value",
        "pubmed-secret-value",
        "core-secret-value",
        "inference-secret-value",
        "person@example.org",
    ):
        assert secret not in text


def test_two_runs_have_two_ids(settings: AppSettings) -> None:
    ids = {
        provenance.header("gate", split=None, network="n", settings=settings, inputs={})["run"]
        for _ in range(5)
    }

    assert len(ids) == 5


def test_a_missing_library_is_recorded_as_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    real = metadata.version

    def version(name: str) -> str:
        if name == "lxml":
            raise metadata.PackageNotFoundError(name)
        return real(name)

    monkeypatch.setattr(metadata, "version", version)

    versions = provenance.library_versions()

    assert versions["lxml"] == "absent"
    assert versions["httpx2"] != "absent"


def test_an_input_is_named_by_path_and_content(tmp_path: Path) -> None:
    path = tmp_path / "input.json"
    path.write_text('{"a": 1}\n', encoding="utf-8")

    named = provenance.input_digest(path)

    assert named.endswith(provenance.digest_text('{"a": 1}\n'))
    assert "@" in named
