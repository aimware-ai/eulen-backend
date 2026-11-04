"""The directory tree is §1's functional-area boundary, and stays that way.

Phase 1's deliverable here is a boundary, not code: eleven packages, one per functional
area, so a reader can see the architecture in `ls`. That only stays true if something
checks it — a package added without a decision, or an area quietly folded into
another, is exactly the drift these assertions exist to catch.

The one package that is neither is the platform-services tier (`EULEN_MODULAR_MONOLITH.md`
§3.4, D1): the code two or more blocks need and no block owns. It is listed on its own
below rather than folded into either set, so a thirteenth package still cannot arrive
without a decision.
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
domain code, and the dependency direction for both is one-way. The `layers` contract holds
that for every module `grimp` sees, and
`test_the_files_no_contract_sees_depend_on_no_functional_area` below for the files it cannot.

A third entry is an architecture change, not a convenience: §1's boundary is eleven
functional areas, and anything else claiming to be cross-cutting has to earn it by being
something every one of them uses.
"""

PLATFORM_SERVICES = ("services",)
"""The one package that is not a functional area and not cross-cutting (§3.4, D1).

It is the tier between the kernel and the blocks: the code two or more blocks need and no
block owns. Unlike `observability` and `data` it imports the kernel freely, so it is not
cross-cutting; unlike the eleven it is not a §1 area. What it may hold is decided by its
admission rule, held by the `layers` contract and by `tests/eulen/test_services.py`.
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
    """A thirteenth package is an architecture change, and must not arrive by accident."""
    assert _packages() == {*FUNCTIONAL_AREAS, *CROSS_CUTTING, *PLATFORM_SERVICES}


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


ALEMBIC_ENV = EULEN / "data" / "migrations" / "env.py"
"""The one file inside a cross-cutting package that imports functional areas, and why.

Alembic's entry point is a *migration harness*, not part of the storage layer's runtime.
Autogenerate reads `Base.metadata`, which only knows about model modules something has
imported — so a model whose module this file does not import is a table Alembic
confidently proposes **dropping**. The import is therefore a requirement of the tool,
and the exclusion below is narrow to exactly this file rather than to the directory.

`test_the_migration_environment_imports_every_mapped_model` is the other half: the
exclusion is only safe because something asserts the imports are *complete*.
"""


def _outside_the_import_graph(path: Path) -> bool:
    """Whether `grimp`, and with it every import contract, never sees `path`.

    `grimp` builds its graph from regular packages, so a module is in it only when every
    directory from its own up to `eulen/` has an `__init__.py`. `eulen/data/migrations/` has
    none (FD5(a), `EULEN_MODULAR_MONOLITH.md` §2.5), so neither `env.py` nor any migration
    beneath it is in the graph.
    """
    directory = path.parent
    while directory != EULEN:
        if not (directory / "__init__.py").exists():
            return True
        directory = directory.parent
    return False


def test_the_files_no_contract_sees_depend_on_no_functional_area() -> None:
    """The one-way rule for the cross-cutting files that the `layers` contract cannot hold.

    Every area may log and store, and neither the logging layer nor the storage layer knows
    any area exists. For every module `grimp` sees, the `layers` contract holds that more
    strictly than reading import statements can, indirect imports included, so D8
    (`EULEN_MODULAR_MONOLITH.md` §7) retired the older check that read those modules. This test
    reads the rest. Today that is the migrations under `eulen/data/migrations/versions/`, which
    import nothing an area owns, so that each still means what it did on the day it ran. `env.py`
    is excluded, and its own two tests below hold it.
    """
    paths = [
        path
        for package in CROSS_CUTTING
        for path in sorted((EULEN / package).rglob("*.py"))
        if path != ALEMBIC_ENV and _outside_the_import_graph(path)
    ]
    assert paths, "every cross-cutting file is in the import graph now, so this test can go"

    offenders = [
        f"{path.name} imports {module}"
        for path in paths
        for module in sorted(_imported_modules(path))
        if any(module.startswith(f"eulen.{area}") for area in FUNCTIONAL_AREAS)
    ]

    assert not offenders, offenders


def _listed_in_the_migration_environment() -> set[str]:
    """The class names in `env.py`'s `MAPPED_MODELS`, read from the source.

    Parsed rather than imported: `env.py` runs migrations as an import side effect and
    reads `alembic.context`, which only exists while Alembic is driving it. Reading the
    source is also the more honest check — what matters is what the file *says*, since
    that is what Alembic will execute.
    """
    tree = ast.parse(ALEMBIC_ENV.read_text(encoding="utf-8"), filename=str(ALEMBIC_ENV))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Tuple):
            continue
        if any(
            isinstance(target, ast.Name) and target.id == "MAPPED_MODELS" for target in node.targets
        ):
            return {element.id for element in node.value.elts if isinstance(element, ast.Name)}
    raise AssertionError("env.py declares no MAPPED_MODELS tuple")


def test_the_migration_environment_imports_every_mapped_model() -> None:
    """What makes the exclusion above safe rather than a hole.

    A model module missing from `env.py` is not an import error and not a test failure
    anywhere else — it is a table Alembic proposes **dropping** on the next
    autogenerate, discovered either by reading a generated migration very carefully or
    by losing a table.

    Every application module is imported first, so `Base.metadata` is the complete
    schema rather than whatever this test happened to pull in — otherwise the assertion
    would compare `env.py`'s list against a subset of itself.
    """
    import pkgutil

    import eulen
    from eulen.data.base import Base

    for module in pkgutil.walk_packages(eulen.__path__, f"{eulen.__name__}."):
        if ".migrations" in module.name:
            continue
        importlib.import_module(module.name)

    listed = _listed_in_the_migration_environment()
    covered = {
        mapper.class_.__tablename__
        for mapper in Base.registry.mappers
        if mapper.class_.__name__ in listed
    }

    assert covered == set(Base.metadata.tables), (
        "every mapped table's model must appear in env.py's MAPPED_MODELS"
    )


MIGRATION_KERNEL_NAMES: dict[str, frozenset[str]] = {
    "eulen.data.base": frozenset({"Base"}),
    "eulen.data.engine": frozenset({"DatabaseNotConfiguredError", "normalise_database_url"}),
}
"""What `env.py` may take from the application besides models: the declarative base, and the
two URL helpers it connects with. Anything else it imported would reach past the composition
root's one purpose."""


def _migration_environment_violations(source: str) -> tuple[list[str], set[str]]:
    """Each way `source` (an `env.py`) imports from `eulen` other than a mapped model, and the
    model names it imports.

    Read by AST, never imported, for the reason `_listed_in_the_migration_environment` gives.
    The modules it names are imported, to look each name up, which is no more than the
    completeness test above already does.
    """
    from eulen.data.base import Base

    tree = ast.parse(source)
    module_level = {id(node) for node in tree.body}
    violations: list[str] = []
    models: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "eulen" or alias.name.startswith("eulen."):
                    violations.append(
                        f"l.{node.lineno}: `import {alias.name}`; use `from … import`"
                    )
            continue
        if not isinstance(node, ast.ImportFrom):
            continue
        if node.level:
            violations.append(f"l.{node.lineno}: relative import; env.py imports absolutely")
            continue
        module = node.module or ""
        if module != "eulen" and not module.startswith("eulen."):
            continue
        if id(node) not in module_level:
            violations.append(f"l.{node.lineno}: {module} is imported below module level")
            continue
        if module in MIGRATION_KERNEL_NAMES:
            extra = {alias.name for alias in node.names} - MIGRATION_KERNEL_NAMES[module]
            violations.extend(
                f"l.{node.lineno}: {module}.{name} is not one of the names env.py may take from "
                "the kernel"
                for name in sorted(extra)
            )
            continue
        imported = importlib.import_module(module)
        for alias in node.names:
            value = getattr(imported, alias.name, None)
            if isinstance(value, type) and issubclass(value, Base) and hasattr(value, "__table__"):
                models.add(alias.asname or alias.name)
            else:
                violations.append(f"l.{node.lineno}: {module}.{alias.name} is not a mapped model")
    return violations, models


def test_the_migration_environment_imports_only_mapped_models() -> None:
    """The converse of the completeness test above: `env.py` is the composition root that sees
    every block's tables (FD5(a), `EULEN_MODULAR_MONOLITH.md` §2.5), and that is all it may be.

    It has no `__init__.py` above it, so `grimp` — and with it every import contract — never
    sees the file. This test is what keeps it from becoming a back door: every `eulen` import
    is a module-level, absolute `from … import`; from the kernel it takes only
    `MIGRATION_KERNEL_NAMES`; every other name it imports is a mapped model; and the models it
    imports are exactly `MAPPED_MODELS`.
    """
    violations, models = _migration_environment_violations(ALEMBIC_ENV.read_text(encoding="utf-8"))

    assert not violations, violations
    assert models == _listed_in_the_migration_environment(), (
        "env.py must import exactly the models it lists in MAPPED_MODELS"
    )
