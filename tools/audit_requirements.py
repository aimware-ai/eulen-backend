"""The dependency audit's input: every locked pin, with no environment marker (#98).

`uv export` keeps each line's environment marker, and pip-audit evaluates it against the
machine it runs on. A line whose marker is false there is skipped, silently, `--strict` or not.
CI audits on Linux, so a pin locked only for macOS or Windows was never read — which is how
PYSEC-2026-3929 and PYSEC-2026-4174 against macOS `transformers` 5.8.1 went unreported while
Linux locked 5.16.1. This writes the export back out without markers, so every pin is audited
whatever platform it is locked for.

pip-audit also refuses one package pinned twice in a file, and a package can be locked at one
build per platform (`torch==2.14.1` for macOS, `torch==2.14.1+cpu` everywhere else). So the
k-th distinct pin of each package goes to the k-th file: `<prefix>-1.txt` holds every package
once, and `<prefix>-2.txt` onwards hold the other builds. A line this cannot read fails the run
instead of being dropped, because a dropped line is the silent skip this exists to close.

Standard library only: the audit job installs nothing but `uv`.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

PIN = re.compile(r"(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)==(?P<version>\S+)(?: ; .+)?")


class UnreadableExportError(ValueError):
    """The export holds a line that is not one pinned requirement, or no requirement at all."""


def split(export: str) -> list[list[str]]:
    """Every distinct pin in `export`, markers removed, each package at most once per file."""
    files: list[list[str]] = []
    written: dict[str, set[str]] = {}
    for number, line in enumerate(export.splitlines(), start=1):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        pin = PIN.fullmatch(text)
        if pin is None:
            raise UnreadableExportError(f"line {number} is not a pinned requirement: {line!r}")
        name = re.sub(r"[-_.]+", "-", pin["name"]).lower()
        versions = written.setdefault(name, set())
        if pin["version"] in versions:
            continue
        versions.add(pin["version"])
        if len(versions) > len(files):
            files.append([])
        files[len(versions) - 1].append(f"{name}=={pin['version']}")
    if not files:
        raise UnreadableExportError("the export pins no requirement")
    return files


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 2:
        print(f"usage: python tools/{Path(__file__).name} EXPORT PREFIX", file=sys.stderr)  # noqa: T201
        return 2
    export, prefix = Path(arguments[0]), arguments[1]
    try:
        files = split(export.read_text(encoding="utf-8"))
    except UnreadableExportError as error:
        print(f"{export}: {error}", file=sys.stderr)  # noqa: T201
        return 1
    for index, pins in enumerate(files, start=1):
        Path(f"{prefix}-{index}.txt").write_text(
            "".join(f"{pin}\n" for pin in pins), encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
