"""§32.67: no vendor may become the platform Eulen is built into.

That decision is cheap to preserve at design time and expensive to recover afterwards — a
schema using vendor extensions, or a `users` table keyed to a provider's subject, cannot
be moved without a migration touching every foreign key in the database. It is also the
kind of decision that erodes by accident, one convenient import at a time, and every one
of those conveniences works perfectly right up until the day the provider has to change.

So it is asserted rather than intended, in two ways:

- **Against a real database.** The migration set applies to, and rolls back from, a
  Postgres instance carrying nothing but `pgvector` — which is what the local instance
  and the CI service container both are. `alembic upgrade head` succeeding there is the
  whole of "portable to Railway Postgres, or to any managed Postgres offering pgvector".
- **Against the source tree.** Each of §32.67's named prohibitions — vendor client
  libraries, PostgREST, database functions standing in for application logic, RLS, and
  vendor-specific extensions — is a grep away from being reintroduced, so each has an
  assertion of its own.

The source-tree checks are deliberately literal. A cleverer check that inferred intent
would be one nobody trusts when it fires.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from sqlalchemy import text

from eulen.data.engine import Database
from tests.conftest import REPOSITORY_ROOT

MIGRATIONS = REPOSITORY_ROOT / "eulen" / "data" / "migrations"
BACKEND_PACKAGES = ("eulen", "config", "tools")

PERMITTED_EXTENSIONS = frozenset({"plpgsql", "vector"})
"""Everything this schema may require of a Postgres instance.

`plpgsql` is installed in every Postgres by default and is not something the schema asks
for. `vector` is created by the first migration. A third entry is a portability decision:
it narrows the set of hosts Eulen can run on, and §4.1 permits exactly one addition to
standard PostgreSQL.
"""

FORBIDDEN_IN_MIGRATIONS = {
    "CREATE FUNCTION": "a database function standing in for application logic (§32.67)",
    "CREATE OR REPLACE FUNCTION": "a database function standing in for application logic (§32.67)",
    "CREATE TRIGGER": "behaviour in the database that the application's tests never run",
    "CREATE POLICY": "RLS is not the authorization boundary (§32.21)",
    "ENABLE ROW LEVEL SECURITY": "RLS is not the authorization boundary (§32.21)",
    "pg_net": "a Supabase-proprietary extension (§4.1)",
    "pg_cron": "scheduling lives in Postgres rows and a dispatcher, never cron (§32.8)",
    "postgrest": "PostgREST is used for nothing (§4.1)",
    "auth.uid": "a Supabase-owned function reaching into Eulen's schema (§32.67)",
}
"""Text that must never appear in a migration, and why.

Each is something that works, that is convenient, and that quietly makes the schema
unmovable or moves the security boundary somewhere the test suite does not run.
"""

FORBIDDEN_IMPORTS = (
    "supabase",
    "postgrest",
    "gotrue",
    "storage3",
    "realtime",
)
"""Vendor client libraries that must not appear anywhere in the backend (§32.3, §32.67).

All database access goes through the application's own typed models over a direct
Postgres connection. A second, untyped access path beside the primary one would make
transactional invariants — the outbox written in its causing transaction (§23.3) —
impossible to express, quite apart from the portability cost.
"""


def _migration_sources() -> list[Path]:
    return sorted(MIGRATIONS.rglob("*.py"))


def _executable_strings(path: Path) -> list[str]:
    """Every string literal in a module except its docstrings.

    Migrations reach the database through string literals — `op.execute("...")`, a table
    name, a `sa.text(...)` — so those are what a prohibition has to be checked against.
    Docstrings are excluded because a migration that *explains* why it does not create a
    trigger is not creating one, and a check that could not tell the difference would
    turn the honest documentation of a decision into a violation of it.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    docstrings = {
        ast.get_docstring(node, clean=False)
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
    }
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value not in docstrings
    ]


def _backend_sources() -> list[Path]:
    return sorted(
        path for package in BACKEND_PACKAGES for path in (REPOSITORY_ROOT / package).rglob("*.py")
    )


# --------------------------------------------------------------- the source tree ---


def test_there_are_migrations_to_check() -> None:
    """A guard on the two parametrised checks below, both of which pass vacuously
    against an empty migration set."""
    assert _migration_sources()


@pytest.mark.parametrize("path", _migration_sources(), ids=lambda path: str(path.name))
@pytest.mark.parametrize("forbidden", sorted(FORBIDDEN_IN_MIGRATIONS))
def test_no_migration_reaches_for_a_vendor_or_a_database_side_boundary(
    path: Path, forbidden: str
) -> None:
    statements = "\n".join(_executable_strings(path))

    assert forbidden.lower() not in statements.lower(), (
        f"{path.name} contains {forbidden!r}: {FORBIDDEN_IN_MIGRATIONS[forbidden]}"
    )


@pytest.mark.parametrize("vendor", FORBIDDEN_IMPORTS)
def test_no_vendor_database_client_is_imported(vendor: str) -> None:
    """§32.3: all database access goes through this application's own typed models."""
    pattern = re.compile(rf"^\s*(?:import|from)\s+{vendor}\b", re.MULTILINE)

    offenders = [
        str(path.relative_to(REPOSITORY_ROOT))
        for path in _backend_sources()
        if pattern.search(path.read_text(encoding="utf-8"))
    ]

    assert not offenders, f"{vendor} is imported by {offenders}"


def test_the_dependency_manifest_names_no_vendor_client() -> None:
    """The import check above cannot fire for a package nobody has imported *yet*.

    A vendor client that is declared but unused is one import away from being used, and
    the pull request that adds the dependency is the cheapest place to notice.
    """
    manifest = (REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    declared = manifest.split("[tool.ruff]", 1)[0].lower()

    for vendor in FORBIDDEN_IMPORTS:
        assert f'"{vendor}' not in declared, f"{vendor} is a declared dependency"


# ------------------------------------------------------------- a real, plain Postgres ---


async def test_the_database_carries_only_standard_postgres_and_pgvector(
    database: Database,
) -> None:
    """The Phase 2 verification item, asked of the database the migrations just built.

    This is what makes "portable to Railway Postgres" a fact rather than a claim: the
    instance the suite ran against has no vendor extension installed, so nothing the
    schema needs can have come from one.
    """
    async with database.session() as session:
        result = await session.execute(text("SELECT extname FROM pg_extension"))
        installed = {str(row[0]) for row in result}

    assert installed <= PERMITTED_EXTENSIONS, (
        f"unexpected extensions installed: {sorted(installed - PERMITTED_EXTENSIONS)}"
    )


async def test_pgvector_is_present_and_works(database: Database) -> None:
    """§4.1's one addition to standard PostgreSQL, exercised rather than assumed.

    The extension being listed says the migration ran. Computing a distance says the
    module actually loaded — which on a host that ships `vector.control` without a
    matching library is a different question with a different answer.
    """
    async with database.session() as session:
        result = await session.execute(text("SELECT '[1,2,3]'::vector <-> '[3,2,1]'::vector"))

        assert result.scalar_one() == pytest.approx(2.8284271, rel=1e-6)


async def test_no_row_level_security_is_enabled_on_any_table(database: Database) -> None:
    """§32.21: authorization is application-code tenant filtering, tested per endpoint.

    RLS is ruled out twice over — a boundary the application's own tests never run
    through is a boundary nobody can trust, and policy SQL is a second thing that has to
    move with the schema. A policy switched on for one table would put half the boundary
    somewhere the endpoint tests cannot see it.
    """
    async with database.session() as session:
        result = await session.execute(
            text(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND rowsecurity = true"
            )
        )
        protected = [str(row[0]) for row in result]

    assert protected == [], f"row-level security is enabled on {protected}"


async def test_the_schema_defines_no_functions_or_triggers(database: Database) -> None:
    """§32.67: no database function used as application logic.

    Read from the built database rather than from the migration text, so a function
    introduced by any route — a migration, a manual change, a future ORM event — is
    caught rather than only the one spelling the source check knows.
    """
    async with database.session() as session:
        # Objects an extension owns are excluded: `CREATE EXTENSION vector` installs more
        # than a hundred functions into `public`, and they are pgvector's, not this
        # schema's. `pg_depend.deptype = 'e'` is what distinguishes the two, and using it
        # rather than a name pattern keeps the check honest if pgvector renames something.
        functions = await session.execute(
            text(
                "SELECT p.proname FROM pg_proc p "
                "JOIN pg_namespace n ON n.oid = p.pronamespace "
                "WHERE n.nspname = 'public' AND NOT EXISTS ("
                "  SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e'"
                ")"
            )
        )
        triggers = await session.execute(
            text("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal")
        )

    assert [str(row[0]) for row in functions] == []
    assert [str(row[0]) for row in triggers] == []
