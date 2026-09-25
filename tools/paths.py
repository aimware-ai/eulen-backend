"""Where the evaluation tools' files are, and how a record names one.

Every tool reads and writes under `eval/`, and resolves those paths from the repository
rather than from wherever the script was started. A record that names a file it was computed
from names it relative to the repository with forward slashes, so the same evidence names the
same file on every machine — never an absolute path, never the writer's platform separator.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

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
