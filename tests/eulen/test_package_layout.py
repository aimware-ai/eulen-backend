"""The directory tree is §1's functional-area boundary, and stays that way.

Phase 1's deliverable here is a boundary, not code: eleven packages, one per functional
area, so a reader can see the architecture in `ls`. That only stays true if something
checks it — a twelfth package added without a decision, or an area quietly folded into
another, is exactly the drift these assertions exist to catch.
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

from tests.conftest import REPOSITORY_ROOT

FUNCTIONAL_AREAS = (
    "accounts",
    "chat",
    "inference",
    "knowledge",
    "memory",
    "agent",
    "workspace",
    "retention",
    "billing",
    "security",
    "analytics",
)
"""§1's eleven areas, in §1's order.

Names follow the architecture wherever it supplies one: `accounts` (§5.2), and `chat`,
`knowledge`, `agent` and `workspace` from §4.2's schema-domain grouping.
"""

CROSS_CUTTING = ("observability", "data")
"""Packages that are not functional areas.

Two, and each is a layer the eleven areas use rather than one of them. `observability`
is what they all emit through (§25). `data` is what they all store through (§4) —
Postgres, Redis and object storage, plus §24.4's one scheduling mechanism. Neither holds
domain code, and the dependency direction for both is one-way, which
`test_cross_cutting_packages_depend_on_no_functional_area` below holds them to.

A third entry is an architecture change, not a convenience: §1's boundary is eleven
functional areas, and anything else claiming to be cross-cutting has to earn it by being
something every one of them uses.
"""

EULEN = REPOSITORY_ROOT / "eulen"


def _packages() -> set[str]:
    return {
        entry.name
        for entry in EULEN.iterdir()
        if entry.is_dir() and (entry / "__init__.py").exists()
    }


def test_the_eleven_functional_areas_are_eleven() -> None:
    assert len(FUNCTIONAL_AREAS) == 11
    assert len(set(FUNCTIONAL_AREAS)) == 11


@pytest.mark.parametrize("area", FUNCTIONAL_AREAS)
def test_every_functional_area_is_a_package(area: str) -> None:
    assert (EULEN / area / "__init__.py").exists()


@pytest.mark.parametrize("area", FUNCTIONAL_AREAS)
def test_every_functional_area_states_what_it_owns(area: str) -> None:
    """A package whose boundary is undocumented is a boundary nobody can hold."""
    module = importlib.import_module(f"eulen.{area}")

    assert module.__doc__ is not None
    assert "§" in module.__doc__, "the docstring must cite the architecture sections it covers"


def test_no_package_exists_that_is_not_an_area_or_cross_cutting() -> None:
    """A twelfth package is an architecture change, and must not arrive by accident."""
    assert _packages() == {*FUNCTIONAL_AREAS, *CROSS_CUTTING}


def test_config_is_a_sibling_of_eulen_not_a_member() -> None:
    """`config/` holds settings only, never domain code, and is not part of the app tree."""
    assert (REPOSITORY_ROOT / "config" / "__init__.py").exists()
    assert not (EULEN / "config").exists()


def test_config_holds_only_the_four_profile_modules() -> None:
    modules = {path.stem for path in (REPOSITORY_ROOT / "config").glob("*.py")}

    assert modules == {"__init__", "base", "local", "test", "production"}


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)
    return imported


@pytest.mark.parametrize("package", CROSS_CUTTING)
def test_cross_cutting_packages_depend_on_no_functional_area(package: str) -> None:
    """The dependency direction is one-way: every area may log and store, and neither
    the logging layer nor the storage layer knows any area exists.

    A reversal here is what turns a cross-cutting layer into an extra participant in the
    domain, and it happens one convenient import at a time — a storage module reaching
    for an `accounts` type to annotate a column, a log helper importing a `chat` enum to
    format a field.
    """
    offenders: list[str] = []
    for path in sorted((EULEN / package).rglob("*.py")):
        for module in _imported_modules(path):
            if any(module.startswith(f"eulen.{area}") for area in FUNCTIONAL_AREAS):
                offenders.append(f"{path.name} imports {module}")

    assert not offenders, offenders
