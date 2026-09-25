"""How an evidence record names the file it was computed from."""

from __future__ import annotations

from pathlib import Path

from tools.paths import REPOSITORY_ROOT, fingerprint, recorded


def test_a_repository_file_is_named_relative_with_forward_slashes() -> None:
    assert recorded(REPOSITORY_ROOT / "eval" / "papers" / "grades-v1.jsonl") == (
        "eval/papers/grades-v1.jsonl"
    )


def test_a_file_outside_the_repository_keeps_its_absolute_name(tmp_path: Path) -> None:
    outside = tmp_path / "capture.json"
    assert recorded(outside) == outside.resolve().as_posix()
    assert "\\" not in recorded(outside)


def test_a_fingerprint_pins_content_across_line_endings(tmp_path: Path) -> None:
    unix = tmp_path / "unix.jsonl"
    windows = tmp_path / "windows.jsonl"
    unix.write_bytes(b'{"a": 1}\n{"a": 2}\n\n')
    windows.write_bytes(b'{"a": 1}\r\n{"a": 2}\r\n\r\n')

    pinned = fingerprint(unix)

    assert pinned["lines"] == 2
    assert pinned["sha256"] == fingerprint(windows)["sha256"]
    assert pinned["path"] == unix.resolve().as_posix()
