"""The fingerprint of every piece of free-stack evidence, so none is rewritten unseen (C4).

```
uv run python -m tools.free_stack_manifest write
uv run python -m tools.free_stack_manifest check
```

**Two groups, kept apart on purpose.**

- `v1` — the tuning campaign's evidence (`free-stack-*-v1.*`, the probes, the DOAJ record, the
  translation terms, every `eval/launch/free_stack_*.json`, the tuning query set). It is what six
  committed decisions rest on, and v2 changes none of it: the v2 schema lives in its own directory
  with its own readers precisely so that a v1 row keeps the meaning it was recorded with. Its
  fingerprints here are the proof — a v1 file whose bytes changed fails `check` by name, and the
  only way to make it pass is to regenerate the manifest, which is a visible diff in review.
- `v2` — the held-out campaign and its close-out: the query sets (held-out, and the sealed
  confirmation set) and their freezes, the pre-registrations and the deviations log, and everything
  under `eval/papers/free-stack-v2/`, `eval/launch/free-stack-v2/` and
  `eval/launch/free-stack-v3/`. Here the manifest is what makes the evidence a *set*: a reader can
  tell that the report was computed from exactly these calls and these grades, not from a file that
  has since been appended to.

**Text files are fingerprinted with line endings normalised** (the rule `tools.paths.fingerprint`
follows, for the reason it gives: a Windows checkout of the same commit must have the same
identity), and **binary files by their bytes**. The compressed pool is written with a zero timestamp
so its bytes are a function of its content.

**Nothing here is a timestamp or a path outside the repository**, so the manifest itself is
reproducible from the files it lists.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from tools.paths import REPOSITORY_ROOT

MANIFEST: Final = REPOSITORY_ROOT / "eval/papers/free-stack-v2/MANIFEST.json"

V1_PATTERNS: Final[tuple[str, ...]] = (
    "eval/websearch/queries-v1.json",
    "eval/papers/free-stack-*-v1.*",
    "eval/papers/free-stack-probes.json",
    "eval/papers/free-stack-doaj.json",
    "eval/papers/free-stack-translation-terms.json",
    "eval/papers/FREE_STACK_PREREGISTRATION.md",
    "eval/papers/grades-v1.jsonl",
    "eval/launch/free_stack_*.json",
)
V2_PATTERNS: Final[tuple[str, ...]] = (
    "eval/websearch/queries-v2.json",
    "eval/websearch/queries-v2.freeze.json",
    "eval/websearch/queries-v3.json",
    "eval/websearch/queries-v3.freeze.json",
    "eval/papers/FREE_STACK_HELDOUT_PREREGISTRATION.md",
    "eval/papers/FREE_STACK_CORE_S2_PREREGISTRATION.md",
    "eval/papers/FREE_STACK_CORE_S2_DEVIATIONS.md",
    "eval/papers/FREE_STACK_ENRICHMENT_PREREGISTRATION.md",
    "eval/papers/FREE_STACK_ENRICHMENT_DEVIATIONS.md",
    "eval/papers/free-stack-v2/*.json*",
    "eval/papers/free-stack-v2/*.gz",
    "eval/papers/free-stack-v2/aborted/*.jsonl",
    "eval/launch/free-stack-v2/*.json",
    "eval/launch/free-stack-v3/*.json",
)
EXCLUDED: Final[frozenset[str]] = frozenset({"eval/papers/free-stack-v2/MANIFEST.json"})

BINARY: Final[frozenset[str]] = frozenset({".gz"})


def fingerprint_of(path: Path) -> dict[str, Any]:
    """`{sha256, bytes, lines}` for one file; `lines` only for text."""
    raw = path.read_bytes()
    if path.suffix in BINARY:
        return {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
    normal = raw.replace(b"\r\n", b"\n")
    return {
        "sha256": hashlib.sha256(normal).hexdigest(),
        "bytes": len(normal),
        "lines": sum(1 for line in normal.splitlines() if line.strip()),
    }


def listed(root: Path, patterns: tuple[str, ...]) -> list[str]:
    """The repository-relative paths the patterns match, sorted, excluding the manifest itself."""
    found = {
        path.relative_to(root).as_posix()
        for pattern in patterns
        for path in root.glob(pattern)
        if path.is_file()
    }
    return sorted(found - EXCLUDED)


def build(root: Path | None = None) -> dict[str, Any]:
    """The manifest of the evidence under `root` (the repository, read at call time, by default)."""
    root = root if root is not None else REPOSITORY_ROOT
    return {
        "_what": (
            "Fingerprints of the free academic stack's evidence. `v1` is the tuning campaign's and "
            "is not changed by v2; `v2` is the held-out campaign's. Regenerate with "
            "`python -m tools.free_stack_manifest write` and review the diff."
        ),
        "v1": {name: fingerprint_of(root / name) for name in listed(root, V1_PATTERNS)},
        "v2": {name: fingerprint_of(root / name) for name in listed(root, V2_PATTERNS)},
    }


def verify(recorded: Mapping[str, Any], root: Path | None = None) -> list[str]:
    """Every way `root` differs from a recorded manifest, as sentences a reviewer can act on."""
    problems: list[str] = []
    current = build(root)
    for group in ("v1", "v2"):
        held = recorded.get(group, {})
        now = current[group]
        for name in sorted(set(held) | set(now)):
            if name not in now:
                problems.append(f"{group}: {name} is in the manifest and no longer exists")
            elif name not in held:
                problems.append(f"{group}: {name} exists and is not in the manifest")
            elif held[name] != now[name]:
                problems.append(f"{group}: {name} changed since the manifest was written")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["write", "check"])
    arguments = parser.parse_args(argv)

    if arguments.command == "write":
        MANIFEST.parent.mkdir(parents=True, exist_ok=True)
        MANIFEST.write_text(
            json.dumps(build(), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        print(f"wrote {MANIFEST}")  # noqa: T201 — this is a CLI
        return 0

    problems = verify(json.loads(MANIFEST.read_text(encoding="utf-8")))
    for problem in problems:
        print(problem)  # noqa: T201 — this is a CLI
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
