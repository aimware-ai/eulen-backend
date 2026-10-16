"""The `CLAUDE.md` / `AGENTS.md` copy invariant.

Every agent harness this repository is worked on with opens one of two filenames: Claude
Code reads `CLAUDE.md`, the AGENTS.md convention is read by the others. Both files
therefore have to carry the identical governing text whichever one is opened, and the
repository has maintained them as an exact copy — deliberately, and with no enforcement.
That is the gap this rule closes: an edit made to one file alone leaves the other stating
different instructions, silently, until somebody happens to open the other one. These are
the highest-precedence instructions the repository has, which is the one place the pair
cannot be left to attention.

`CLAUDE.md` is the canonical file — the name the rest of the repository cites — and
`AGENTS.md` is restored from it. The comparison runs over the *committed* content (LF
line endings), not the checkout's bytes, so a Windows checkout with CRLF does not read as
a divergence (§ `tools.paths.text_bytes`).

Run it directly (`uv run python -m tools.agent_instructions`), through `pre-commit`, or
in CI, which runs it in the lint job. `--sync` restores the copy; any positional
argument is the project root.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from tools.paths import text_bytes

CANONICAL: Final = Path("CLAUDE.md")
"""The file that is edited. `--sync` copies it onto the mirror."""

MIRROR: Final = Path("AGENTS.md")
"""The copy every non-Claude harness opens; never edited on its own."""


def divergence_message(base: Path) -> str | None:
    """Describe how the pair diverges, or return `None` when the two files are one.

    Existence is checked first: a missing file is a divergence too, and restoring it is
    the same `--sync` the message names.
    """
    canonical = base / CANONICAL
    mirror = base / MIRROR
    if not canonical.is_file():
        return f"{CANONICAL} is missing; it is the pair's canonical file"
    if not mirror.is_file():
        return (
            f"{MIRROR} is missing; run `uv run --frozen python -m tools.agent_instructions --sync`"
        )
    if text_bytes(canonical) != text_bytes(mirror):
        return (
            f"{MIRROR} has diverged from {CANONICAL}; the two are one document. "
            "Run `uv run --frozen python -m tools.agent_instructions --sync`."
        )
    return None


def sync(base: Path) -> int:
    """Restore the mirror from the canonical file, byte for byte. Returns an exit code."""
    canonical = base / CANONICAL
    if not canonical.is_file():
        print(f"{CANONICAL} is missing; it is the pair's canonical file", file=sys.stderr)  # noqa: T201
        return 1
    (base / MIRROR).write_bytes(canonical.read_bytes())
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point. `--sync` restores the copy; any positional argument is the project root."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    sync_requested = "--sync" in arguments
    roots = [argument for argument in arguments if argument != "--sync"]
    base = Path(roots[0]) if roots else Path.cwd()

    if sync_requested:
        return sync(base)

    divergence = divergence_message(base)
    if divergence is None:
        return 0
    # A lint rule's finding is its output, not a diagnostic, so it goes to stderr as a
    # plain line rather than through the structured logger (§25.1 governs the
    # application's log stream, not a developer tool's console).
    print(divergence, file=sys.stderr)  # noqa: T201
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
