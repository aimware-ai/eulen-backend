"""Alembic's entry point, wired for async SQLAlchemy and for this backend's logging.

Three departures from Alembic's stock template, each deliberate:

1. **No `logging.config.fileConfig` call.** The template's first act is to reconfigure
   the root logger from `alembic.ini`, which would replace the structured, redacted
   handler this process installs (§25.1) with a plain one. A migration that logs a
   connection string through an unredacted handler is exactly the failure redaction
   exists to prevent, and it would happen in the one context where the connection string
   is definitely in scope.

2. **The URL comes from `config/`, not from `alembic.ini`.** One configuration surface
   (§32.66), and no credential in source control.

3. **A caller may supply its own connection** through `config.attributes["connection"]`.
   That is what lets the test suite run the migration set inside a transaction against a
   database it created for the purpose, rather than shelling out and hoping the
   environment agrees.
"""

from __future__ import annotations

import asyncio
from typing import Any

from alembic import context
from sqlalchemy import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from config import get_settings
from eulen.data.base import Base
from eulen.data.engine import DatabaseNotConfiguredError, normalise_database_url

# Every model module must be imported before `Base.metadata` is read, or autogenerate
# will confidently propose dropping the tables it cannot see.
from eulen.data.scheduling import DueWork  # noqa: F401  (imported for its side effect)

config = context.config

target_metadata = Base.metadata


def _configuration() -> dict[str, Any]:
    """The engine configuration, built from the settings surface."""
    settings = get_settings()
    if settings.database_url is None:
        raise DatabaseNotConfiguredError
    url, connect_args = normalise_database_url(settings.database_url)
    return {"sqlalchemy.url": url, "sqlalchemy.connect_args": connect_args}


def run_migrations_offline() -> None:
    """Emit SQL to stdout instead of executing it (`alembic upgrade --sql`).

    Useful for review of a migration against a production schema before it runs, which
    is the point at which expand-migrate-contract (§30.4) is easiest to check.
    """
    context.configure(
        url=_configuration()["sqlalchemy.url"],
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def _run(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def _run_async_migrations() -> None:
    engine = async_engine_from_config(_configuration(), prefix="sqlalchemy.")
    try:
        async with engine.connect() as connection:
            await connection.run_sync(_run)
            await connection.commit()
    finally:
        await engine.dispose()


def run_migrations_online() -> None:
    """Run migrations against a real connection."""
    supplied = config.attributes.get("connection")
    if supplied is not None:
        _run(supplied)
        return
    asyncio.run(_run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
