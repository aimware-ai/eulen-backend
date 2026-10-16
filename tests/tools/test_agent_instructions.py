"""The `CLAUDE.md` / `AGENTS.md` copy invariant.

The rule exists so the two filenames harnesses read cannot state different instructions.
These cover the ways it could stop holding — a divergence, either file missing, a checkout
whose line endings differ from the blob — and the `--sync` path that restores the pair.
"""

from __future__ import annotations

from pathlib import Path

from tests.conftest import REPOSITORY_ROOT
from tools.agent_instructions import CANONICAL, MIRROR, divergence_message, main


def _pair(tmp_path: Path, canonical: str | None, mirror: str | None) -> Path:
    """A project whose instruction pair has exactly the bytes given (absent if `None`).

    Written as bytes rather than text: `write_text` rewrites `\\n` to the platform's line
    ending on Windows, which would make the CRLF test's input depend on the machine.
    """
    for name, content in ((CANONICAL, canonical), (MIRROR, mirror)):
        if content is not None:
            (tmp_path / name).write_bytes(content.encode())
    return tmp_path


def test_an_identical_pair_passes(tmp_path: Path) -> None:
    base = _pair(tmp_path, "one\n", "one\n")

    assert divergence_message(base) is None
    assert main([str(base)]) == 0


def test_a_diverged_pair_is_reported_with_the_remedy(tmp_path: Path) -> None:
    base = _pair(tmp_path, "one\n", "two\n")

    message = divergence_message(base)

    assert message is not None
    assert "diverged" in message
    assert "--sync" in message
    assert main([str(base)]) == 1


def test_a_missing_mirror_is_reported(tmp_path: Path) -> None:
    base = _pair(tmp_path, "one\n", None)

    message = divergence_message(base)

    assert message is not None
    assert MIRROR.name in message


def test_a_missing_canonical_cannot_be_synced_from(tmp_path: Path) -> None:
    base = _pair(tmp_path, None, "one\n")

    assert main([str(base), "--sync"]) == 1
    assert (base / MIRROR).read_bytes() == b"one\n", "a failed sync must leave the mirror alone"


def test_sync_restores_the_mirror_byte_for_byte(tmp_path: Path) -> None:
    base = _pair(tmp_path, "one\n", "two\n")

    assert main([str(base), "--sync"]) == 0
    assert (base / MIRROR).read_bytes() == (base / CANONICAL).read_bytes()
    assert divergence_message(base) is None
    assert main([str(base)]) == 0


def test_a_crlf_checkout_is_not_a_divergence(tmp_path: Path) -> None:
    """The comparison is over the committed content, not the checkout's line endings."""
    base = _pair(tmp_path, "one\n", "one\r\n")

    assert divergence_message(base) is None


def test_the_repository_pair_is_identical() -> None:
    """Active from the first commit that could edit one file of the pair alone."""
    assert divergence_message(REPOSITORY_ROOT) is None
