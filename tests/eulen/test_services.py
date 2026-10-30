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
A need is a package among §1's eleven (`test_package_layout.FUNCTIONAL_AREAS`) that imports the
module. The process roles and the registry compose every package and are not blocks.

**One amendment, the founder's of 2026-10-30.** An admitted service that imports a module is
one of that module's needs too: the diagram renderer is on the tier because three blocks need
it, and the XML-safe text rule it draws a chart's labels with is needed by it and by
`workspace`'s export writers — one definition beneath both, which only the tier can hold. The
service counts only when it stands on two block needs of its own, so two tier modules cannot
admit each other, and a module never needs itself.

The surface fills as B4 and B5 move modules in, and each module added to the contract's
`ignore_imports` is admitted and checked in the same commit.
"""

from __future__ import annotations

import ast
import tomllib
from collections.abc import Iterator, Mapping, Set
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


def _imports() -> dict[str, set[str]]:
    """Every module under `eulen/`, by dotted name, mapped to what it imports."""
    return {
        ".".join(path.relative_to(REPOSITORY_ROOT).with_suffix("").parts).removesuffix(
            ".__init__"
        ): set(_imported(path))
        for path in EULEN.rglob("*.py")
    }


def _reaches(imported: Set[str], module: str) -> bool:
    return any(name == module or name.startswith(f"{module}.") for name in imported)


def _package(module: str) -> str:
    """The package directly under `eulen` that `module` belongs to; empty for `eulen` itself."""
    parts = module.split(".")
    return parts[1] if len(parts) > 1 else ""


def _blocks(module: str, imports: Mapping[str, Set[str]]) -> set[str]:
    """The §1 blocks that import `module` or anything beneath it."""
    return {
        _package(importer)
        for importer, imported in imports.items()
        if _package(importer) in FUNCTIONAL_AREAS and _reaches(imported, module)
    }


def needs(module: str, imports: Mapping[str, Set[str]], surface: Set[str]) -> set[str]:
    """What needs `module`: the blocks that import it, and each admitted service that does and
    is itself needed by two or more blocks (the 2026-10-30 amendment)."""
    services = {
        importer
        for importer, imported in imports.items()
        if importer in surface
        and importer != module
        and _reaches(imported, module)
        and len(_blocks(importer, imports)) >= 2
    }
    return _blocks(module, imports) | services


def test_every_admitted_service_has_two_or_more_needs() -> None:
    """The admission rule's first half (§3.4). A module on the frozen surface with fewer than two
    needs is one block's business that has not moved out of it."""
    imports = _imports()
    surface = set(_surface())
    underserved = {
        module: sorted(needs(module, imports, surface))
        for module in sorted(surface)
        if len(needs(module, imports, surface)) < 2
    }

    assert not underserved, underserved


def test_a_service_counts_as_a_need_only_on_two_block_needs_of_its_own() -> None:
    """The amendment cannot be used to admit two tier modules on each other's word: each of
    `a` and `b` is imported by one block and by the other, so neither stands on two blocks, and
    neither counts for the other. Once `b` gains a second block, it counts for `a`."""
    surface = {"eulen.services.a", "eulen.services.b"}
    imports = {
        "eulen.services.a": {"eulen.services.b"},
        "eulen.services.b": {"eulen.services.a"},
        "eulen.chat.turn": {"eulen.services.a"},
        "eulen.agent.router": {"eulen.services.b"},
    }

    assert needs("eulen.services.a", imports, surface) == {"chat"}
    assert needs("eulen.services.b", imports, surface) == {"agent"}

    imports["eulen.workspace.jobs"] = {"eulen.services.b"}

    assert needs("eulen.services.a", imports, surface) == {"chat", "eulen.services.b"}
    assert needs("eulen.services.b", imports, surface) == {"agent", "workspace"}
