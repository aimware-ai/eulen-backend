"""Where the evaluation tools' files are, and how a record names one.

Every tool reads and writes under `eval/`, and resolves those paths from the repository
rather than from wherever the script was started. A record that names a file it was computed
from names it relative to the repository with forward slashes, so the same evidence names the
same file on every machine — never an absolute path, never the writer's platform separator.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Final

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent


def recorded(path: Path) -> str:
    """`path` as an evidence record names it.

    Relative to the repository where it is inside it; a file outside the repository — one a
    caller pointed a tool at explicitly — keeps its absolute POSIX form, since there is no
    shorter name that still identifies it.
    """
    resolved = path.resolve()
    if resolved.is_relative_to(REPOSITORY_ROOT):
        return resolved.relative_to(REPOSITORY_ROOT).as_posix()
    return resolved.as_posix()


def fingerprint(path: Path) -> dict[str, Any]:
    """An input as a record names it *and pins it*: its path, its digest and its line count.

    For inputs that other runs keep appending to. `eval/papers/free-stack-grades-v1.jsonl` is
    the canonical grades file every free-stack experiment grades into, so a record computed
    from it on one day is not recomputable from it on the next — and a path alone does not say
    which state of the file produced the figures. The digest does, and `git log` finds it.

    Taken over LF-normalised content, because a Windows checkout carries CRLF line endings: a
    digest of the raw bytes would name the same committed file differently on two machines.
    """
    data = path.read_bytes().replace(b"\r\n", b"\n")
    return {
        "path": recorded(path),
        "sha256": hashlib.sha256(data).hexdigest(),
        "lines": sum(1 for line in data.splitlines() if line.strip()),
    }
