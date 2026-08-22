"""Shared fixtures.

Two of these are autouse and both exist to stop one test's state reaching another:

- `isolated_environment` removes every declared variable from `os.environ` before each
  test. Without it the suite's result would depend on the developer's own shell -- a
  machine with `DATABASE_URL` exported would silently pass a test asserting that an
  unset variable falls back, which is precisely the assertion that must not be faked.
- `isolated_registry` empties the health registry, which is process-wide by design
  (§25.5) and would otherwise carry registrations between cases.

**The real-dependency fixtures below are the other half of that.** §29.3 requires
Postgres and Redis to be real services rather than stubs, and the Phase 2 verification
adds object storage to that list. Since `isolated_environment` strips exactly the
variables those services are addressed by, the ambient environment is captured once at
import time -- before any fixture runs -- and handed back explicitly to the tests that
need it. A test therefore cannot reach a real service by accident, only on purpose.

**A missing service skips rather than fails, and coverage is what stops that being a
hole.** A developer without a database gets a readable partial run; CI configures all
three, so a skip there would take the `eulen/data` modules' coverage below the floor
`pyproject.toml` enforces and fail the build. The guard against silently testing nothing
is therefore a real gate, not a promise.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import MappingProxyType
from urllib.parse import urlsplit, urlunsplit

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import create_async_engine

from config import ENVIRONMENT_VARIABLE, Environment, load_settings
from config.base import AppSettings
from eulen.data.engine import Database, normalise_database_url
from eulen.data.objects import ObjectStorage
from eulen.data.redis import RedisConnection
from eulen.main import create_app
from eulen.observability.health import registry

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent

AMBIENT_ENVIRONMENT = MappingProxyType(dict(os.environ))
"""The environment as it was before any fixture touched it.

Captured at import time deliberately: `isolated_environment` is autouse, so by the time
a test body runs there is no `DATABASE_URL` left to read. Read-only, so a test cannot
edit what the next one sees.
"""

_DECLARED_VARIABLES = tuple(name.upper() for name in AppSettings.model_fields)

_OBJECT_STORAGE_VARIABLES = (
    "OBJECT_STORAGE_ENDPOINT",
    "OBJECT_STORAGE_ACCESS_KEY_ID",
    "OBJECT_STORAGE_SECRET_ACCESS_KEY",
    "OBJECT_STORAGE_BUCKET",
)


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove every variable the backend declares, plus the profile selector."""
    for name in (*_DECLARED_VARIABLES, ENVIRONMENT_VARIABLE):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def isolated_registry() -> Iterator[None]:
    """Empty the process-wide dependency registry around each test."""
    registry.clear()
    yield
    registry.clear()


@pytest.fixture
def settings() -> AppSettings:
    """Settings for the `test` profile, built from a cleaned environment."""
    return load_settings(Environment.TEST)


@pytest.fixture
def client(settings: AppSettings) -> Iterator[TestClient]:
    """A client against an application built from the `test` profile."""
    with TestClient(create_app(settings)) as test_client:
        yield test_client


# ------------------------------------------------------------------ real Postgres ---


def _alembic_config() -> AlembicConfig:
    return AlembicConfig(str(REPOSITORY_ROOT / "alembic.ini"))


def _upgrade(connection: Connection) -> None:
    config = _alembic_config()
    config.attributes["connection"] = connection
    command.upgrade(config, "head")


async def create_empty_database(admin_url: str, database_name: str) -> str:
    """Create an empty database beside the one `admin_url` names, and return its URL."""
    url, connect_args = normalise_database_url(admin_url)
    admin = create_async_engine(url, connect_args=connect_args, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{database_name}"'))
    finally:
        await admin.dispose()
    return with_database(url, database_name)


async def drop_database(admin_url: str, database_name: str) -> None:
    """Remove a database, disconnecting anything still attached to it."""
    url, connect_args = normalise_database_url(admin_url)
    admin = create_async_engine(url, connect_args=connect_args, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as connection:
            await connection.execute(
                text(f'DROP DATABASE IF EXISTS "{database_name}" WITH (FORCE)')
            )
    finally:
        await admin.dispose()


async def _create_and_migrate(admin_url: str, database_name: str) -> None:
    """Create a database and bring it to head."""
    _, connect_args = normalise_database_url(admin_url)
    target_url = await create_empty_database(admin_url, database_name)

    target = create_async_engine(target_url, connect_args=connect_args)
    try:
        async with target.begin() as connection:
            await connection.run_sync(_upgrade)
    finally:
        await target.dispose()


def with_database(url: str, database_name: str) -> str:
    """The same connection URL, pointed at a different database on the same server."""
    parts = urlsplit(url)
    return urlunsplit(parts._replace(path=f"/{database_name}"))


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    """A migrated, throwaway database, dropped when the session ends.

    A database of its own rather than the one `DATABASE_URL` names, so a test run can
    never truncate a developer's working data -- and so the migration set is proved to
    build a schema from nothing on every run, which is the only way `alembic upgrade`
    against an empty database stays a tested path rather than a remembered one.

    Synchronous, running its own event loop: a session-scoped async fixture would have to
    agree with every test's loop scope, and this needs to agree with nothing.
    """
    configured = AMBIENT_ENVIRONMENT.get("DATABASE_URL")
    if not configured:
        pytest.skip("DATABASE_URL is not set; skipping the tests that need real Postgres.")

    name = f"eulen_test_{uuid.uuid4().hex}"
    asyncio.run(_create_and_migrate(configured, name))
    normalised, _ = normalise_database_url(configured)
    try:
        yield with_database(normalised, name)
    finally:
        asyncio.run(drop_database(configured, name))


@pytest.fixture
def database_settings(postgres_url: str) -> AppSettings:
    """`test`-profile settings pointed at the throwaway database."""
    return load_settings(Environment.TEST).model_copy(update={"database_url": postgres_url})


@pytest.fixture
async def database(database_settings: AppSettings) -> AsyncIterator[Database]:
    """A connected `Database`, with every table emptied before the test runs.

    Truncation rather than a rolled-back transaction: the claiming test runs concurrent
    sessions against the same rows, and a shared outer transaction would serialise
    exactly the concurrency it exists to exercise.
    """
    connection = Database(database_settings)
    async with connection.session() as session:
        await session.execute(text("TRUNCATE TABLE due_work"))
    try:
        yield connection
    finally:
        await connection.dispose()


# --------------------------------------------------------------------- real Redis ---


@pytest.fixture(scope="session")
def redis_url() -> str:
    """The Redis the suite exercises, from the ambient environment."""
    configured = AMBIENT_ENVIRONMENT.get("REDIS_URL")
    if not configured:
        pytest.skip("REDIS_URL is not set; skipping the tests that need real Redis.")
    return configured


@pytest.fixture
def redis_settings_(redis_url: str) -> AppSettings:
    """`test`-profile settings pointed at the real Redis."""
    return load_settings(Environment.TEST).model_copy(update={"redis_url": redis_url})


@pytest.fixture
async def redis(redis_settings_: AppSettings) -> AsyncIterator[RedisConnection]:
    """A connected `RedisConnection`.

    Keys are namespaced per test by the tests themselves, and nothing here flushes: the
    development instance is shared with Track A's backend, and a suite that flushed it
    would take out another product's queue.
    """
    connection = RedisConnection(redis_settings_)
    try:
        yield connection
    finally:
        await connection.close()


# ------------------------------------------------------------ real object storage ---


@pytest.fixture(scope="session")
def object_storage_environment() -> dict[str, str]:
    """The four object-storage variables, from the ambient environment."""
    present = {
        name: AMBIENT_ENVIRONMENT[name]
        for name in _OBJECT_STORAGE_VARIABLES
        if AMBIENT_ENVIRONMENT.get(name)
    }
    if len(present) != len(_OBJECT_STORAGE_VARIABLES):
        pytest.skip("Object storage is not configured; skipping the tests that need a real bucket.")
    region = AMBIENT_ENVIRONMENT.get("OBJECT_STORAGE_REGION")
    if region:
        present["OBJECT_STORAGE_REGION"] = region
    return present


@pytest.fixture
def storage_settings(object_storage_environment: dict[str, str]) -> AppSettings:
    """`test`-profile settings pointed at the real bucket."""
    update = {name.lower(): value for name, value in object_storage_environment.items()}
    return load_settings(Environment.TEST).model_copy(update=update)


@pytest.fixture
def storage(storage_settings: AppSettings) -> ObjectStorage:
    """A configured `ObjectStorage` against the real private bucket."""
    return ObjectStorage(storage_settings)
