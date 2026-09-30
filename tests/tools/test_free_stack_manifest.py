"""No free-stack evidence is rewritten unseen (C4).

The committed manifest is checked against the committed files — which is the guard itself — and the
guard is shown to work on a directory whose files are then edited, removed and added.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools import free_stack_manifest as manifest


def tree(root: Path) -> None:
    for name, text in {
        "eval/websearch/queries-v1.json": '{"queries": []}\n',
        "eval/papers/free-stack-raw-v1.jsonl": "{}\n{}\n",
        "eval/launch/free_stack_ndcg.json": "{}\n",
        "eval/websearch/queries-v2.json": '{"queries": []}\n',
        "eval/papers/free-stack-v2/calls-heldout.jsonl": "{}\n",
        "eval/papers/free-stack-v2/scratch/texts-heldout.jsonl": "{}\n",
        "eval/launch/free-stack-v2/heldout.json": "{}\n",
    }.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    pool = root / "eval/papers/free-stack-v2/works-heldout.jsonl.gz"
    pool.write_bytes(b"\x1f\x8b\x08\x00\x00\x00\x00\x00binary\r\n\r\n")


def test_the_committed_manifest_describes_the_committed_evidence() -> None:
    """The guard: a v1 file that changed, or a v2 file that was appended to, fails here by name."""
    recorded = json.loads(manifest.MANIFEST.read_text(encoding="utf-8"))

    assert manifest.verify(recorded) == []


def test_the_manifest_keeps_the_tuning_evidence_apart_from_the_held_out() -> None:
    recorded = json.loads(manifest.MANIFEST.read_text(encoding="utf-8"))

    assert "eval/papers/free-stack-raw-v1.jsonl" in recorded["v1"]
    assert "eval/websearch/queries-v1.json" in recorded["v1"]
    assert "eval/websearch/queries-v2.json" in recorded["v2"]
    assert not set(recorded["v1"]) & set(recorded["v2"])
    assert all("scratch" not in name for name in (*recorded["v1"], *recorded["v2"]))


def test_a_fingerprint_ignores_line_endings_in_text_and_not_in_binary(tmp_path: Path) -> None:
    lf, crlf = tmp_path / "a.json", tmp_path / "b.json"
    lf.write_bytes(b'{"a": 1}\n{"b": 2}\n')
    crlf.write_bytes(b'{"a": 1}\r\n{"b": 2}\r\n')
    binary_a, binary_b = tmp_path / "a.gz", tmp_path / "b.gz"
    binary_a.write_bytes(b"\x00\r\n\x01")
    binary_b.write_bytes(b"\x00\n\x01")

    assert manifest.fingerprint_of(lf) == manifest.fingerprint_of(crlf)
    assert manifest.fingerprint_of(lf)["lines"] == 2
    assert manifest.fingerprint_of(binary_a) != manifest.fingerprint_of(binary_b)
    assert "lines" not in manifest.fingerprint_of(binary_a)


def test_a_fresh_manifest_verifies_clean_and_names_every_kind_of_drift(tmp_path: Path) -> None:
    tree(tmp_path)
    recorded = manifest.build(tmp_path)
    assert manifest.verify(recorded, tmp_path) == []
    assert "eval/papers/free-stack-v2/scratch/texts-heldout.jsonl" not in recorded["v2"]

    (tmp_path / "eval/papers/free-stack-raw-v1.jsonl").write_text("{}\n{}\n{}\n", encoding="utf-8")
    (tmp_path / "eval/launch/free-stack-v2/heldout.json").unlink()
    (tmp_path / "eval/papers/free-stack-v2/calls-tuning.jsonl").write_text("{}\n", encoding="utf-8")

    problems = manifest.verify(recorded, tmp_path)

    assert problems == [
        "v1: eval/papers/free-stack-raw-v1.jsonl changed since the manifest was written",
        "v2: eval/launch/free-stack-v2/heldout.json is in the manifest and no longer exists",
        "v2: eval/papers/free-stack-v2/calls-tuning.jsonl exists and is not in the manifest",
    ]


def test_the_manifest_does_not_list_itself(tmp_path: Path) -> None:
    tree(tmp_path)
    (tmp_path / "eval/papers/free-stack-v2/MANIFEST.json").write_text("{}", encoding="utf-8")

    assert "eval/papers/free-stack-v2/MANIFEST.json" not in manifest.build(tmp_path)["v2"]


def test_the_command_line_writes_and_then_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tree(tmp_path)
    monkeypatch.setattr(manifest, "MANIFEST", tmp_path / "eval/papers/free-stack-v2/MANIFEST.json")
    monkeypatch.setattr(manifest, "REPOSITORY_ROOT", tmp_path)

    assert manifest.main(["write"]) == 0
    assert manifest.main(["check"]) == 0

    (tmp_path / "eval/papers/free-stack-raw-v1.jsonl").write_text("{}\n", encoding="utf-8")
    assert manifest.main(["check"]) == 1
    assert "free-stack-raw-v1.jsonl changed" in capsys.readouterr().out
