"""The platform-services tier's admission rule (`EULEN_MODULAR_MONOLITH.md` §3.4, D1).

**A service enters only if two or more blocks need it and it needs nothing from any block.** The
second half is the `layers` contract's: `services` sits beneath every block, so an import from it
into one is an upward import and fails `lint-imports`. The first half is not expressible as an
import contract — import-linter can forbid an edge but it cannot count callers — so this module
holds it against the source tree, which makes "two or more blocks need it" a property of the code
rather than a sentence in a document.

**What is counted.** The tier's frozen surface is the `services-surface` contract's
`ignore_imports`, read from `pyproject.toml` rather than restated here, so the two cannot drift:
adding a module there is the act of admitting a service, and it is checked in the same commit.
An importer is a package among §1's eleven (`test_package_layout.FUNCTIONAL_AREAS`). The process
roles and the registry compose every package and are not blocks; the tier importing itself is
not a block needing it.

The surface fills as B4 and B5 move modules in, and each module added to the contract's
`ignore_imports` is admitted and checked in the same commit.
"""

from __future__ import annotations

import ast
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Final

from tests.conftest import REPOSITORY_ROOT
from tests.eulen.test_package_layout import FUNCTIONAL_AREAS

EULEN: Final = REPOSITORY_ROOT / "eulen"
PYPROJECT: Final = REPOSITORY_ROOT / "pyproject.toml"


def _surface() -> tuple[str, ...]:
    """The modules the `services-surface` contract freezes, from its own `ignore_imports`."""
    configured = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    contracts = configured["tool"]["importlinter"]["contracts"]
    contract = next(entry for entry in contracts if entry["id"] == "services-surface")
    return tuple(line.split("->")[1].strip() for line in contract["ignore_imports"])


def _imported(path: Path) -> Iterator[str]:
    """Every module `path` imports, in both spellings that reach one: the module of a `from`
    import, and each name it takes from it or binds with `import`."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            yield node.module
            for alias in node.names:
                yield f"{node.module}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name


def _blocks_importing(module: str) -> set[str]:
    """The §1 blocks that import `module` or anything beneath it."""
    importers: set[str] = set()
    for path in EULEN.rglob("*.py"):
        block = path.relative_to(EULEN).parts[0].removesuffix(".py")
        if block not in FUNCTIONAL_AREAS:
            continue
        if any(
            imported == module or imported.startswith(f"{module}.") for imported in _imported(path)
        ):
            importers.add(block)
    return importers


def test_every_admitted_service_is_needed_by_two_or_more_blocks() -> None:
    """The admission rule's first half (§3.4). A module on the frozen surface with fewer than two
    block importers is one block's business that has not moved out of it."""
    underserved = {
        module: sorted(_blocks_importing(module))
        for module in _surface()
        if len(_blocks_importing(module)) < 2
    }

    assert not underserved, underserved
