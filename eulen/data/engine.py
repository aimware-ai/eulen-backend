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

**So is what Postgres cannot store.** A Python string can hold a NUL and half of a surrogate pair,
and a request, a model's answer and a parsed PDF have all been known to; Postgres refuses the whole
statement over either. Both are taken out of every value on its way through (`storable`), whatever
column or query it is for.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, Final
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from config.base import AppSettings

logger = logging.getLogger(__name__)

DRIVER: Final = "postgresql+asyncpg"
"""The one driver this backend talks to Postgres through (§32.3)."""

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

APART_POOL_SIZE: Final = 3
"""Connections kept beside those for `Database.apart`, whose transactions last milliseconds."""

QUEUED_SESSIONS: Final = 4
"""How many of a process's connections `Database.queued` may hold at once: fewer than half of its
ten, so that however many writers wait for each other, a turn that only reads is still served."""

QUEUED_FIRST_SESSIONS: Final = 2
"""Those `Database.queued_first` may hold beside them. Its writes are few, and with both kinds at
their most, four of the ten are still left."""

POOL_RECYCLE_SECONDS: Final = 1800
"""Age at which a pooled connection is replaced rather than reused.

Managed Postgres hosts and the proxies in front of them close idle connections without
telling the client. `pool_pre_ping` below catches one that has already died; recycling
avoids handing out connections old enough to be at risk in the first place.
"""


AFTER_COMMIT: Final = "after_commit"
"""Key under which `queue_after_commit` accumulates work on a session.

On `session.info`, which is the session's own dict and is not shared between sessions: two
units of work in the same process each get their own list, and neither can see the other's
effects."""

PostCommit = Callable[[], Awaitable[None]]


def queue_after_commit(session: AsyncSession, work: PostCommit) -> None:
    """Run `work` after this session's transaction commits, never before.

    The one place a caller is allowed to say "this must happen once the row is in". Used by
    the metering outbox (`eulen.accounts.movements`), where the effect is a write to Redis
    that must not outrun the Postgres row authorising it. Registering does nothing when the
    transaction rolls back, which is the entire point: the effect is removed together with
    its cause rather than being left behind one.

    Callers must therefore make `work` idempotent — a crash can still land between the
    commit and the callback — and the sweeper behind it must be able to finish the job on
    its own.
    """
    session.info.setdefault(AFTER_COMMIT, []).append(work)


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


_SURROGATE: Final = re.compile("[\ud800-\udfff]")


def storable(value: Any) -> Any:
    """`value` with every string in it one Postgres accepts: a NUL becomes a space, so the words
    around it stay two, and half of a surrogate pair, which stands for no character, goes."""
    if isinstance(value, str):
        if "\x00" in value:
            value = value.replace("\x00", " ")
        return value if value.isascii() else _SURROGATE.sub("", value)
    if isinstance(value, dict):
        return {storable(key): storable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [storable(item) for item in value]
    if isinstance(value, tuple):
        return tuple(storable(item) for item in value)
    return value


def _json(value: Any) -> str:
    """How a JSON column's value is written. JSON spells a NUL as an escape, which has to be found
    in the value; what else `storable` takes out it still finds in the text."""
    written = json.dumps(value, ensure_ascii=False)
    return json.dumps(storable(value), ensure_ascii=False) if "\\u0000" in written else written


def _storable_parameters(
    _connection: Any, _cursor: Any, statement: str, parameters: Any, _context: Any, _many: bool
) -> tuple[str, Any]:
    """Every statement's parameters, one row or many, as Postgres accepts them."""
    return statement, storable(parameters)


def _engine(url: str, connect_args: dict[str, Any], *, size: int, overflow: int) -> AsyncEngine:
    engine = create_async_engine(
        url,
        connect_args=connect_args,
        pool_size=size,
        max_overflow=overflow,
        pool_recycle=POOL_RECYCLE_SECONDS,
        pool_pre_ping=True,
        json_serializer=_json,
        # A failed statement's error otherwise quotes its values into the log: a student's
        # message, or their email address (§25.1).
        hide_parameters=True,
    )
    event.listen(engine.sync_engine, "before_cursor_execute", _storable_parameters, retval=True)
    return engine


@asynccontextmanager
async def _unit_of_work(engine: AsyncEngine | None) -> AsyncIterator[AsyncSession]:
    if engine is None:
        raise DatabaseNotConfiguredError
    async with AsyncSession(engine, expire_on_commit=False) as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        await session.commit()
        queued = session.info.pop(AFTER_COMMIT, None)
    if queued:
        for callback in queued:
            try:
                await callback()
            except Exception:
                logger.exception("A post-commit effect failed; its sweeper will retry it")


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
        self._apart: AsyncEngine | None = None
        self._queued = asyncio.Semaphore(QUEUED_SESSIONS)
        self._queued_first = asyncio.Semaphore(QUEUED_FIRST_SESSIONS)
        if settings.database_url is None:
            return

        url, connect_args = normalise_database_url(settings.database_url)
        self._engine = _engine(url, connect_args, size=POOL_SIZE, overflow=POOL_MAX_OVERFLOW)
        self._apart = _engine(url, connect_args, size=APART_POOL_SIZE, overflow=0)

    @property
    def engine(self) -> AsyncEngine:
        """The engine. Raises rather than returning `None`, so callers are not written
        against an optional they cannot do anything useful with."""
        if self._engine is None:
            raise DatabaseNotConfiguredError
        return self._engine

    def session(self) -> AbstractAsyncContextManager[AsyncSession]:
        """A session that commits on success and rolls back on any exception.

        Transaction scope is the block, not the request, and not the statement. §23.3
        requires an outbox event to be written in the same transaction as the change
        that caused it, and that is expressible only if the unit of work has an explicit
        boundary a caller can put two writes inside.

        **Work registered with `queue_after_commit` runs after this block**, in its own
        session, once the caller's transaction is durably committed. That is the seam the
        metering outbox (`eulen.accounts.movements`) hangs off: an economic effect must not
        reach Redis before the row authorising it is committed, or a rollback leaves the
        balance moved and the guard gone. Each callback is isolated — one that raises is
        logged and the rest still run — because a failed post-commit effect is a job for
        the sweeper, not a reason to abandon the others.
        """
        return _unit_of_work(self._engine)

    def apart(self) -> AbstractAsyncContextManager[AsyncSession]:
        """`session` on a connection of its own, for a transaction opened inside another.

        An admission commits while its caller still holds a transaction (`CreditService.reserve`).
        From one pool, as many such callers as it has connections would each wait for one that
        only another of them could give back, and the process would serve nobody until the waits
        timed out. Nothing opens a session of either kind inside this one.
        """
        return _unit_of_work(self._apart)

    @asynccontextmanager
    async def queued(self) -> AsyncIterator[AsyncSession]:
        """`session` for a write that may wait a long time for another transaction's lock.

        At most `QUEUED_SESSIONS` of them hold a connection; the rest wait without one. One turn
        writes the papers of two sources and its web pages at the same time, and ten turns of that
        queueing on `corpus.lock_lexeme_statistics` held every connection the process had: web
        searches failed for want of one (2026-12-31).
        Nothing opens a second one inside the first.
        """
        async with self._queued, self.session() as session:
            yield session

    @asynccontextmanager
    async def queued_first(self) -> AsyncIterator[AsyncSession]:
        """`queued`, for a write that must not wait behind the ones queued there: a retraction,
        which a turn's papers would hold back for as long as they hold `queued`."""
        async with self._queued_first, self.session() as session:
            yield session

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
        for engine in (self._engine, self._apart):
            if engine is not None:
                await engine.dispose()
