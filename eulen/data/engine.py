"""The async Postgres connection: engine, sessions, and the readiness probe (§4.1).

SQLAlchemy 2.x async over `asyncpg`, against a direct Postgres connection. No vendor
client library and no PostgREST surface appears anywhere in this backend (§32.3), so
this module is the *only* way a query reaches the database, and moving the database is a
`DATABASE_URL` change (§32.67).

**The connection string is normalised rather than dictated**, which is what makes that
last sentence true in practice. A managed Postgres host hands you whatever it hands you:
Railway and Heroku-style platforms emit `postgres://`, most others emit `postgresql://`,
and Supabase appends `?sslmode=require`. None of those is what SQLAlchemy needs to
select an async driver, and `sslmode` is a libpq parameter that `asyncpg` does not
accept at all. Requiring an operator to hand-edit the string their platform generated
would put a manual transformation between "the provider changed" and "the backend
works" — the exact cost §32.67 exists to avoid. So the driver is imposed here and
`sslmode` is translated to the connect argument `asyncpg` does understand.
"""

from __future__ import annotations

import logging
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, Final
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from config.base import AppSettings

logger = logging.getLogger(__name__)

DRIVER: Final = "postgresql+asyncpg"
"""The one driver this backend talks to Postgres through (§32.3)."""

_AFTER_COMMIT: Final = "eulen.after_commit"
"""Where a `Database.session()` keeps the callbacks `after_commit` registered on it."""


def after_commit(session: AsyncSession, callback: Callable[[], Awaitable[None]]) -> bool:
    """Run `callback` once `session`'s transaction has committed, never if it rolls back.

    For what reports a change outside the database — an append-only event sink, say — and so
    must not claim a change the transaction then failed to keep. Returns `False`, running
    nothing, for a session `Database.session()` did not open: there is no commit here to wait
    for, and the caller decides what that means for it.
    """
    pending = session.info.get(_AFTER_COMMIT)
    if pending is None:
        return False
    pending.append(callback)
    return True


_POSTGRES_SCHEMES: Final = frozenset({"postgres", "postgresql"})
"""Bare schemes a managed host may emit. Anything after a `+` is a driver selection,
which this module overrides rather than honours — the application is async throughout,
so a synchronous driver in the URL is a configuration mistake, not a choice."""

_SSL_REQUIRED_MODES: Final = frozenset({"require", "verify-ca", "verify-full"})
"""libpq `sslmode` values that mean "encrypt the connection".

`verify-ca` and `verify-full` additionally demand certificate validation, which is what
`ssl.create_default_context()` already performs; `require` alone does not, but asking for
more verification than the platform's URL requested has never yet been the failure mode
worth optimising for.
"""

POOL_SIZE: Final = 5
"""Connections held open per process.

Deliberately modest. §30.1 scales the `api` role horizontally and runs `worker` and
`scheduler` beside it, so the number that matters to a managed Postgres instance is
pool size times process count, not pool size. A large per-process pool is how a
horizontally-scaled application exhausts its database's connection limit during the
deploy that doubles its replicas.
"""

POOL_MAX_OVERFLOW: Final = 5
"""Extra connections a process may open under burst, returned to nothing when idle."""

POOL_RECYCLE_SECONDS: Final = 1800
"""Age at which a pooled connection is replaced rather than reused.

Managed Postgres hosts and the proxies in front of them close idle connections without
telling the client. `pool_pre_ping` below catches one that has already died; recycling
avoids handing out connections old enough to be at risk in the first place.
"""


class DatabaseNotConfiguredError(RuntimeError):
    """A query was attempted with no `DATABASE_URL` set.

    Reachable only in `local` and `test`, where every dependency is optional so a fresh
    checkout runs (§30.3). Production narrows `database_url` to required and exits
    during settings construction, so this can never be the production failure.
    """

    def __init__(self) -> None:
        super().__init__(
            "DATABASE_URL is not set, so there is no database to query. Set it in the "
            "environment, or run only the paths that do not need one."
        )


class UnsupportedDatabaseUrlError(ValueError):
    """`DATABASE_URL` does not name a Postgres database.

    The schema is Postgres-and-pgvector by decision (§4.1), so a URL for anything else
    is a configuration error that must surface at startup rather than as a syntax error
    on the first query that uses a Postgres-specific type.
    """

    def __init__(self, scheme: str) -> None:
        self.scheme = scheme
        super().__init__(
            f"DATABASE_URL has scheme {scheme!r}, and this backend runs on PostgreSQL "
            "with pgvector. Expected a postgres:// or postgresql:// URL."
        )


def normalise_database_url(url: str) -> tuple[str, dict[str, Any]]:
    """Return the URL rewritten onto `asyncpg`, and the connect arguments it implies.

    Two transformations, both of which exist so that the string a platform generated
    works unchanged:

    - **The scheme becomes `postgresql+asyncpg`**, whatever driver it named before.
    - **`sslmode` is removed and translated.** `asyncpg` rejects it as an unknown
      parameter; the equivalent it accepts is an `ssl` connect argument. `disable` and
      `allow`/`prefer` produce no argument, so an unencrypted local connection stays
      unencrypted rather than being silently upgraded into a failure against a server
      with no certificate.

    Every other query parameter is preserved untouched: a platform may legitimately pin
    an application name or a search path, and this function has no business editing
    parameters it was not written to understand.
    """
    parts = urlsplit(url)
    scheme = parts.scheme.split("+", 1)[0]
    if scheme not in _POSTGRES_SCHEMES:
        raise UnsupportedDatabaseUrlError(parts.scheme)

    connect_args: dict[str, Any] = {}
    retained: list[tuple[str, str]] = []
    for name, value in parse_qsl(parts.query, keep_blank_values=True):
        if name != "sslmode":
            retained.append((name, value))
            continue
        if value in _SSL_REQUIRED_MODES:
            connect_args["ssl"] = ssl.create_default_context()

    return urlunsplit(parts._replace(scheme=DRIVER, query=urlencode(retained))), connect_args


class Database:
    """The process's Postgres connection.

    Built once per process and shared, because a connection pool that is not shared is
    not a pool. Construction opens nothing: `create_async_engine` is lazy, so building
    this against an unreachable database is not itself an error — the first query is.
    That is the correct division for a service whose readiness endpoint has to be able
    to report an unreachable database rather than fail to start alongside it (§25.5).
    """

    def __init__(self, settings: AppSettings) -> None:
        self._engine: AsyncEngine | None = None
        self._sessions: async_sessionmaker[AsyncSession] | None = None
        if settings.database_url is None:
            return

        url, connect_args = normalise_database_url(settings.database_url)
        self._engine = create_async_engine(
            url,
            connect_args=connect_args,
            pool_size=POOL_SIZE,
            max_overflow=POOL_MAX_OVERFLOW,
            pool_recycle=POOL_RECYCLE_SECONDS,
            pool_pre_ping=True,
        )
        self._sessions = async_sessionmaker(
            self._engine,
            expire_on_commit=False,
        )

    @property
    def engine(self) -> AsyncEngine:
        """The engine. Raises rather than returning `None`, so callers are not written
        against an optional they cannot do anything useful with."""
        if self._engine is None:
            raise DatabaseNotConfiguredError
        return self._engine

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        """A session that commits on success and rolls back on any exception.

        Transaction scope is the block, not the request, and not the statement. §23.3
        requires an outbox event to be written in the same transaction as the change
        that caused it, and that is expressible only if the unit of work has an explicit
        boundary a caller can put two writes inside.
        """
        if self._sessions is None:
            raise DatabaseNotConfiguredError
        async with self._sessions() as session:
            session.info[_AFTER_COMMIT] = []
            try:
                yield session
            except Exception:
                await session.rollback()
                raise
            await session.commit()
            for callback in session.info.pop(_AFTER_COMMIT):
                try:
                    await callback()
                except Exception:
                    # The transaction is already durable; a callback that reports on it must
                    # not turn a committed change into an error its caller would retry.
                    logger.warning("An after-commit callback failed", exc_info=True)

    async def probe(self) -> None:
        """Readiness probe: take a connection from the pool and ask the server (§25.5).

        `SELECT 1` rather than an inspection of the pool's own state, because a pool can
        hold connections a restarted server has already forgotten. The probe must cross
        the wire or it is reporting on itself.
        """
        async with self.engine.connect() as connection:
            await connection.execute(text("SELECT 1"))

    async def dispose(self) -> None:
        """Close every pooled connection. Called at shutdown; safe when unconfigured."""
        if self._engine is not None:
            await self._engine.dispose()
