"""The Postgres connection: URL normalisation, unconfigured behaviour, and a real probe.

`normalise_database_url` is where §32.67's "the database moves on a connection string"
either holds or does not. A managed host emits the string it emits, and if the backend
only accepts one dialect of it then moving providers means hand-editing a URL — a manual
step between "the provider changed" and "the backend works", which is exactly the cost
that decision exists to remove. So every shape a host actually emits is asserted here.
"""

from __future__ import annotations

import ssl

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from config import Environment, load_settings
from eulen.data.engine import (
    DRIVER,
    Database,
    DatabaseNotConfiguredError,
    UnsupportedDatabaseUrlError,
    after_commit,
    normalise_database_url,
)

BARE = "postgresql://user:secret@host:5432/eulen"


@pytest.mark.parametrize(
    "supplied",
    [
        "postgres://user:secret@host:5432/eulen",
        "postgresql://user:secret@host:5432/eulen",
        "postgresql+psycopg://user:secret@host:5432/eulen",
        "postgresql+asyncpg://user:secret@host:5432/eulen",
    ],
    ids=["heroku-style", "standard", "sync-driver", "already-async"],
)
def test_every_scheme_a_host_emits_normalises_onto_asyncpg(supplied: str) -> None:
    """The driver is imposed, not read.

    `postgres://` is what Railway- and Heroku-style platforms emit, `postgresql://` is
    what most others do, and a URL naming a synchronous driver is a mistake rather than
    a choice — this application is async throughout, and honouring the request would
    produce a driver error on the first query instead of at startup.
    """
    url, _ = normalise_database_url(supplied)

    assert url.startswith(f"{DRIVER}://")
    assert url.endswith("@host:5432/eulen")


def test_sslmode_is_translated_rather_than_passed_through() -> None:
    """Supabase appends `?sslmode=require`, and `asyncpg` rejects it as unknown.

    Dropping it silently would downgrade an encrypted connection to an unencrypted one,
    which is worse than the crash. It is translated to the connect argument `asyncpg`
    does understand.
    """
    url, connect_args = normalise_database_url(f"{BARE}?sslmode=require")

    assert "sslmode" not in url
    assert isinstance(connect_args["ssl"], ssl.SSLContext)


@pytest.mark.parametrize("mode", ["verify-ca", "verify-full"])
def test_certificate_verifying_modes_also_produce_a_context(mode: str) -> None:
    _, connect_args = normalise_database_url(f"{BARE}?sslmode={mode}")

    assert isinstance(connect_args["ssl"], ssl.SSLContext)


@pytest.mark.parametrize("mode", ["disable", "allow", "prefer"])
def test_modes_that_do_not_require_tls_produce_no_context(mode: str) -> None:
    """A local Postgres with no certificate must stay reachable.

    Upgrading `prefer` to a required TLS context would turn a working local connection
    into a handshake failure, which is the opposite of a helpful default.
    """
    url, connect_args = normalise_database_url(f"{BARE}?sslmode={mode}")

    assert "sslmode" not in url
    assert connect_args == {}


def test_other_query_parameters_survive_untouched() -> None:
    """A platform may legitimately pin an application name or a search path, and this
    function has no business editing parameters it was not written to understand."""
    url, _ = normalise_database_url(f"{BARE}?application_name=eulen&sslmode=require")

    assert "application_name=eulen" in url


def test_a_non_postgres_url_is_refused_at_construction() -> None:
    """The schema is Postgres-and-pgvector by decision (§4.1).

    Refusing here means the failure names the variable. Accepting it means the failure
    is a syntax error on the first query using a Postgres-specific type, in whichever
    module happens to run first.
    """
    with pytest.raises(UnsupportedDatabaseUrlError) as raised:
        normalise_database_url("mysql://user:secret@host/eulen")

    assert raised.value.scheme == "mysql"


def test_an_unconfigured_database_is_built_but_refuses_to_be_used() -> None:
    """`local` and `test` make every dependency optional so a fresh checkout runs (§30.3).

    The object still constructs, because `/health/ready` has to be able to report the
    dependency as `not_configured` rather than the process failing to start beside it
    (§25.5).
    """
    database = Database(load_settings(Environment.TEST))

    with pytest.raises(DatabaseNotConfiguredError):
        _ = database.engine


async def test_an_unconfigured_database_refuses_a_session() -> None:
    database = Database(load_settings(Environment.TEST))

    with pytest.raises(DatabaseNotConfiguredError):
        async with database.session():
            pass  # pragma: no cover — the context manager raises before the body runs.


async def test_disposing_an_unconfigured_database_is_harmless() -> None:
    """Shutdown must not depend on whether startup found a database."""
    await Database(load_settings(Environment.TEST)).dispose()


async def test_the_probe_crosses_the_wire(database: Database) -> None:
    """Readiness asks the server, not the pool.

    A pool can hold connections a restarted server has already forgotten, so a probe
    that inspected pool state would report `ok` for a database that is gone.
    """
    await database.probe()


async def test_a_session_commits_on_success(database: Database) -> None:
    async with database.session() as session:
        await session.execute(
            text("INSERT INTO due_work (id, kind, next_run_at) VALUES (:id, :kind, now())"),
            {"id": "11111111-1111-1111-1111-111111111111", "kind": "commit-probe"},
        )

    async with database.session() as session:
        assert await _count(session, "commit-probe") == 1


async def test_a_session_rolls_back_when_the_body_raises(database: Database) -> None:
    """The unit of work is the block. §23.3 requires an outbox event and the change that
    caused it to share a transaction, which is only expressible if a failure anywhere in
    the block discards all of it."""

    class DeliberateError(RuntimeError):
        pass

    with pytest.raises(DeliberateError):
        async with database.session() as session:
            await session.execute(
                text("INSERT INTO due_work (id, kind, next_run_at) VALUES (:id, :kind, now())"),
                {"id": "22222222-2222-2222-2222-222222222222", "kind": "rollback-probe"},
            )
            raise DeliberateError

    async with database.session() as session:
        assert await _count(session, "rollback-probe") == 0


async def test_an_after_commit_callback_runs_once_the_block_has_committed(
    database: Database,
) -> None:
    """What lets a report outside the database — an event sink — wait for the change it
    reports: run after the commit, seeing the committed row, and only once."""
    seen: list[int] = []

    async with database.session() as session:
        await session.execute(
            text("INSERT INTO due_work (id, kind, next_run_at) VALUES (:id, :kind, now())"),
            {"id": "33333333-3333-3333-3333-333333333333", "kind": "after-commit-probe"},
        )

        async def report() -> None:
            async with database.session() as reader:
                seen.append(await _count(reader, "after-commit-probe"))

        assert after_commit(session, report) is True
        assert seen == []

    assert seen == [1]


async def test_an_after_commit_callback_never_runs_for_a_rolled_back_block(
    database: Database,
) -> None:
    ran: list[bool] = []

    async def report() -> None:
        ran.append(True)

    with pytest.raises(RuntimeError):
        async with database.session() as session:
            after_commit(session, report)
            raise RuntimeError("the block failed")

    assert ran == []


async def test_a_failing_after_commit_callback_does_not_fail_the_committed_block(
    database: Database,
) -> None:
    """The change is already durable; reporting it failing must not look to the caller like
    the change failing, which a retry would then repeat. Later callbacks still run."""
    ran: list[str] = []

    async def broken() -> None:
        raise ConnectionError("the sink is unreachable")

    async def later() -> None:
        ran.append("later")

    async with database.session() as session:
        await session.execute(
            text("INSERT INTO due_work (id, kind, next_run_at) VALUES (:id, :kind, now())"),
            {"id": "44444444-4444-4444-4444-444444444444", "kind": "after-commit-failure"},
        )
        after_commit(session, broken)
        after_commit(session, later)

    assert ran == ["later"]
    async with database.session() as session:
        assert await _count(session, "after-commit-failure") == 1


async def test_a_session_the_database_did_not_open_has_no_after_commit(
    database: Database,
) -> None:
    """Refused rather than queued: nothing would ever run it."""

    async def report() -> None:
        raise AssertionError("never called")

    async with AsyncSession(database.engine) as session:
        assert after_commit(session, report) is False


async def _count(session: AsyncSession, kind: str) -> int:
    result = await session.execute(
        text("SELECT count(*) FROM due_work WHERE kind = :kind"), {"kind": kind}
    )
    return int(result.scalar_one())
