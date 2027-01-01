"""Shared fixtures.

Three of these are autouse and exist to stop one test's state reaching another:

- `isolated_environment` removes every declared variable from `os.environ` before each
  test. Without it the suite's result would depend on the developer's own shell -- a
  machine with `DATABASE_URL` exported would silently pass a test asserting that an
  unset variable falls back, which is precisely the assertion that must not be faked.
- `isolated_registry` empties the health registry, which is process-wide by design
  (§25.5) and would otherwise carry registrations between cases.
- `isolated_log_level` puts the process's log level back. An application built at `DEBUG` sets
  it for every test after it, and each library's debug lines then cost more than the work timed.

**The real-dependency fixtures below are the other half of that.** §29.3 requires
Postgres and Redis to be real services rather than stubs, and the Phase 2 verification
adds object storage to that list. Since `isolated_environment` strips exactly the
variables those services are addressed by, the ambient environment is captured once at
import time -- before any fixture runs -- and handed back explicitly to the tests that
need it. A test therefore cannot reach a real service by accident, only on purpose.

**A missing service skips on a developer's machine, which gives a readable partial run.** CI
starts Postgres and Redis as services. Object storage has to be given to the job that runs its
tests, so there its absence fails them (`object_storage_environment`).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import socket
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import parse_qs, urlsplit, urlunsplit

import httpx2
import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from arq import ArqRedis
from fastapi import FastAPI
from fastapi.testclient import TestClient
from redis.asyncio import ConnectionPool
from sqlalchemy import Connection, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from config import ENVIRONMENT_VARIABLE, Environment, load_settings
from config.base import AppSettings
from eulen.accounts import catalogue, consent
from eulen.accounts.dependencies import STATE_ATTRIBUTE, AccountsRuntime
from eulen.accounts.identity import IdentityVerificationError, VerifiedIdentity
from eulen.accounts.models import Consent, Course, Major, Programme, Role, University, User
from eulen.accounts.pricing.catalog import CATALOG_PATH, PriceCatalog, parse
from eulen.accounts.pricing.vendors import Vendor
from eulen.accounts.reference import normalise
from eulen.accounts.service import create_account
from eulen.accounts.subscriptions import (
    BillingInterval,
    Subscription,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    transition,
)
from eulen.data.base import Base
from eulen.data.engine import Database, normalise_database_url
from eulen.data.objects import ObjectStorage
from eulen.data.redis import KeyRole, RedisConnection, namespaced_key
from eulen.data.scheduling import DueWork
from eulen.main import create_app
from eulen.observability.health import registry
from eulen.security.ratelimit import SEGMENT as RATE_LIMIT_SEGMENT
from eulen.security.ratelimit import RateLimiter
from eulen.security.turnstile import TurnstileVerifier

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


@pytest.fixture(autouse=True)
def isolated_log_level() -> Iterator[None]:
    """Restore the root logger's level, which `configure_logging` sets, after each test."""
    root = logging.getLogger()
    level = root.level
    yield
    root.setLevel(level)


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


TRUNCATE_STATEMENT = "TRUNCATE TABLE {tables} RESTART IDENTITY CASCADE"
"""How every test starts: with an empty schema.

Built from `Base.metadata` rather than from a hand-kept list, so a phase that adds a
table cannot leave rows behind for the next test to trip over. `CASCADE` because the
tables reference each other -- truncating `users` without it fails on `user_identities`
-- and one statement rather than several so the order of the foreign keys does not
matter.
"""


async def truncate_all(database: Database) -> None:
    """Empty every mapped table."""
    tables = ", ".join(sorted(Base.metadata.tables))
    async with database.session() as session:
        await session.execute(text(TRUNCATE_STATEMENT.format(tables=tables)))


async def schedule_due_work(
    session: AsyncSession,
    kind: str,
    next_run_at: datetime,
    *,
    reference: str | None = None,
    owner_user_id: uuid.UUID | None = None,
) -> DueWork:
    """Insert one `due_work` row that becomes due at `next_run_at`, and flush it.

    A suite's way to set up a row with or without an idempotency key. Production inserts
    through `DueWorkRepository.ensure_scheduled`, which always has one, or builds the row where
    it needs more than the repository offers, so this lives here rather than as a repository
    method nothing in `eulen/` calls. Does not commit: the caller's transaction decides.
    """
    work = DueWork(
        kind=kind, reference=reference, owner_user_id=owner_user_id, next_run_at=next_run_at
    )
    session.add(work)
    await session.flush()
    return work


@pytest.fixture
async def database(database_settings: AppSettings) -> AsyncIterator[Database]:
    """A connected `Database`, with every table emptied before the test runs.

    Truncation rather than a rolled-back transaction: the claiming test runs concurrent
    sessions against the same rows, and a shared outer transaction would serialise
    exactly the concurrency it exists to exercise.
    """
    connection = Database(database_settings)
    await truncate_all(connection)
    try:
        yield connection
    finally:
        await connection.dispose()


@pytest.fixture
async def session(database: Database) -> AsyncIterator[AsyncSession]:
    """One transaction against the empty schema, committed when the test ends."""
    async with database.session() as open_session:
        yield open_session


LOCK_WAIT_TIMEOUT_SECONDS = 10.0


async def until_waiting_on_a_lock(database: Database, *, sessions: int = 1) -> None:
    """Return once `sessions` sessions in this database are blocked waiting on a lock.

    How a race test proves it staged the interleaving it claims to. Holding the first
    transaction open and starting the second is not enough on its own — the second might
    not have reached its conflicting write yet — so this asks Postgres rather than sleeping
    and hoping. Raises if nothing ever blocks: a race test whose race never happened would
    otherwise pass for the wrong reason.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + LOCK_WAIT_TIMEOUT_SECONDS
    while True:
        async with database.session() as probe:
            waiting = (
                await probe.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                    )
                )
            ).scalar_one()
        if waiting >= sessions:
            return
        if loop.time() > deadline:
            raise AssertionError("No session ever blocked on a lock; the race was not staged.")
        await asyncio.sleep(0.02)


# --------------------------------------------------------------------- real Redis ---


REDIS_DATABASES = 16
"""How many logical databases the Redis the suite runs against has: Redis's default
`databases 16`, which the CI service and the local stack both run with."""


def for_worker(url: str, worker: str) -> str:
    """The same Redis URL, pointed at the logical database this xdist worker owns.

    `master` -- no xdist, or the controller -- keeps the URL as configured. Worker `gwN` gets
    the configured database plus `N + 1` (the path's database, `0` when it names none), so
    no worker shares a keyspace with another or with a serial run. A `db` query parameter is
    refused rather than reconciled: redis-py and ARQ both let it override the path, so a URL
    carrying one has no single database to offset from.
    """
    if worker == "master":
        return url
    parts = urlsplit(url)
    if "db" in parse_qs(parts.query):
        raise ValueError(
            "REDIS_URL names its database in a `db` query parameter; name it in the path "
            "(`redis://host:port/N`) so each test worker can be given its own."
        )
    base = int(parts.path.lstrip("/") or 0)
    database = base + int(worker.removeprefix("gw")) + 1
    if database >= REDIS_DATABASES:
        raise ValueError(
            f"Test worker {worker} would use Redis database {database}, and the server has "
            f"{REDIS_DATABASES} (0-{REDIS_DATABASES - 1}). Run fewer workers, or point "
            "REDIS_URL at a lower database."
        )
    return urlunsplit(parts._replace(path=f"/{database}"))


@pytest.fixture(scope="session")
def redis_url(worker_id: str) -> str:
    """The Redis the suite exercises, from the ambient environment, one database per worker.

    Postgres is isolated per xdist worker by `postgres_url`'s database of its own; Redis is
    isolated the same way, by logical database. Without it every worker shares one keyspace,
    and state kept under fixed keys -- §6.4's rate-limit windows, which `clean_windows` empties
    before a test that another worker is spending at the same moment -- races across workers:
    the analytics route tests failed under `-n 4` in four runs of five that way. A logical
    database is a separate keyspace for everything the suite does in Redis (strings, hashes,
    streams, ARQ's queues and results); nothing in the application or the suite uses pub/sub,
    whose channels are the one thing shared across databases.

    Nothing is flushed, here or anywhere: the development instance may be shared, and a
    worker's database is its own only for the length of a run.
    """
    configured = AMBIENT_ENVIRONMENT.get("REDIS_URL")
    if not configured:
        pytest.skip("REDIS_URL is not set; skipping the tests that need real Redis.")
    return for_worker(configured, worker_id)


def unreachable_broker() -> ArqRedis:
    """A real ARQ pool pointed at a port nothing is listening on — an actual broker outage.

    Not a double that raises an exception of the test's choosing: a double is only as good
    as its author's guess about what arrives, and the guess `OSError` was wrong — `redis-py`
    wraps a refused or timed-out connection in `redis.exceptions.ConnectionError` /
    `TimeoutError`, neither an `OSError`, so every guard written against the double passed
    its test and failed in production. The port is reserved and released here, so nothing
    holds it when the pool dials it; the connect timeout keeps the failure quick.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return ArqRedis(
        connection_pool=ConnectionPool(
            host="127.0.0.1", port=port, socket_connect_timeout=1.0, socket_timeout=1.0
        )
    )


def unreachable_limiter() -> RateLimiter:
    """The real rate limiter over a Redis that is not there: port 1 is reserved and never served."""
    settings = load_settings(Environment.TEST).model_copy(
        update={"redis_url": "redis://127.0.0.1:1/0"}
    )
    return RateLimiter(RedisConnection(settings))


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
    """The four object-storage variables, from the ambient environment.

    Without them a test skips on a developer's machine and fails in CI, where a skip would read
    as a pass."""
    present = {
        name: AMBIENT_ENVIRONMENT[name]
        for name in _OBJECT_STORAGE_VARIABLES
        if AMBIENT_ENVIRONMENT.get(name)
    }
    if len(present) != len(_OBJECT_STORAGE_VARIABLES):
        if AMBIENT_ENVIRONMENT.get("CI"):
            pytest.fail("Object storage is not configured, and CI may not skip the tests of it.")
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


# ------------------------------------------------------------- the API under test ---


class StubIdentityProvider:
    """An `IdentityProvider` that maps opaque strings to identities (§5.2).

    The interface exists so that the provider is swappable, and this is the cheapest
    possible demonstration of that -- it is also what
    `tests/eulen/accounts/test_identity.py` uses to prove a *second* implementation
    resolves the same `users` row through `user_identities`.

    Real JWT verification is exercised separately, against real keys and a real JWKS
    document, in that same module. Threading a signed token through every route test
    would test the signature library once per route and the route not at all.
    """

    def __init__(self) -> None:
        self.identities: dict[str, VerifiedIdentity] = {}
        self.not_agreed: set[str] = set()
        """Subjects whose account starts, as a real one does, before consent (§5.7)."""

    def issue(
        self,
        token: str,
        *,
        provider: str = "stub",
        subject: str | None = None,
        email: str = "student@example.edu.jo",
        email_verified: bool = True,
        issued_at: datetime | None = None,
        picture_url: str | None = None,
        name: str | None = None,
        agreed: bool = True,
    ) -> VerifiedIdentity:
        """Register a token, issued now unless said otherwise, and return the identity it will
        resolve to. `agreed=False` leaves its account as a sign-up does, asked for consent."""
        identity = VerifiedIdentity(
            provider=provider,
            subject=subject if subject is not None else token,
            email=email,
            email_verified=email_verified,
            issued_at=issued_at if issued_at is not None else datetime.now(UTC),
            picture_url=picture_url,
            name=name,
        )
        self.identities[token] = identity
        if not agreed:
            self.not_agreed.add(identity.subject)
        return identity

    async def verify(self, token: str) -> VerifiedIdentity:
        try:
            return self.identities[token]
        except KeyError as error:
            raise IdentityVerificationError("unknown_stub_token") from error


def bearer(token: str) -> dict[str, str]:
    """The `Authorization` header for `token`."""
    return {"Authorization": f"Bearer {token}"}


async def owes_consent(database: Database, user_id: uuid.UUID) -> None:
    """Leave the account as one that accepted a version since replaced (§5.7)."""
    async with database.session() as session:
        await session.execute(
            update(Consent)
            .where(Consent.user_id == user_id)
            .values(version=consent.VERSION - timedelta(days=1))
        )


async def catalogue_course(
    database: Database,
    *,
    name_en: str = "Wave Mechanics",
    name_ar: str = "ميكانيكا الموجات",
    code: str | None = "WAV 210",
) -> uuid.UUID:
    """One course of a made-up curated university, as `accounts.catalogue.apply` leaves it —
    never the real catalogue, which only the founders supply. A new university per call."""
    async with database.session() as session:
        university = University(
            match_key=f"northfield {uuid.uuid4().hex}",
            canonical_name_en="Northfield University",
            canonical_name_ar="جامعة نورثفيلد",
            curated=True,
        )
        session.add(university)
        await session.flush()
        course = Course(
            university_id=university.id,
            code=code,
            name_en=name_en,
            name_ar=name_ar,
            match_key=normalise(name_en),
            search_key=catalogue.search_key(name_en, name_ar, code),
        )
        session.add(course)
        await session.flush()
        return course.id


async def become(database: Database, user_id: uuid.UUID | str, role: Role) -> None:
    """Make an existing account a `role`, as a finished setup leaves it but for the studies, which
    a test that needs them picks (`picked_studies`)."""
    async with database.session() as session:
        user = await session.get(User, uuid.UUID(str(user_id)))
        assert user is not None
        user.role = role
        user.country = "JO"


async def picked_studies(app: FastAPI, university: str, major: str | None = None) -> dict[str, str]:
    """A `PATCH /v1/me/profile` body picking `university` (and `major`, offered there) from the
    catalogue, as a student picks them. Made-up curated rows, named as given and made on first use,
    so a test that names the same university twice picks the same one."""
    database = getattr(app.state, STATE_ATTRIBUTE).database
    async with database.session() as session:
        chosen = await session.scalar(
            select(University).where(University.match_key == normalise(university))
        )
        if chosen is None:
            chosen = University(
                match_key=normalise(university),
                canonical_name_en=university,
                canonical_name_ar=university,
                curated=True,
            )
            session.add(chosen)
            await session.flush()
        # The one role that needs neither, so a body may name a university without a major (§5.4).
        body = {"country": "JO", "role": "researcher", "university_id": str(chosen.id)}
        if major is not None:
            offered = await session.scalar(select(Major).where(Major.match_key == normalise(major)))
            if offered is None:
                offered = Major(
                    match_key=normalise(major),
                    canonical_name_en=major,
                    canonical_name_ar=major,
                    curated=True,
                )
                session.add(offered)
                await session.flush()
            programme = await session.scalar(
                select(Programme).where(
                    Programme.university_id == chosen.id, Programme.major_id == offered.id
                )
            )
            if programme is None:
                session.add(Programme(university_id=chosen.id, major_id=offered.id))
            body["major_id"] = str(offered.id)
        return body


@pytest.fixture
def identity() -> StubIdentityProvider:
    """The identity provider the API fixture below authenticates through."""
    return StubIdentityProvider()


def turnstile_transport(*, succeeds: bool) -> httpx2.MockTransport:
    """A Turnstile verification endpoint answering `succeeds`, in Cloudflare's shape."""
    body: dict[str, object] = (
        {"success": True}
        if succeeds
        else {"success": False, "error-codes": ["invalid-input-response"]}
    )

    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=body)

    return httpx2.MockTransport(respond)


def set_turnstile(app: FastAPI, *, succeeds: bool) -> None:
    """Point a running application's Turnstile verifier at an endpoint answering `succeeds`.

    The default is a *passing* endpoint (see the `api` fixture), because a student who
    is challenged and answers is the ordinary path — and because §6.3's second rung is
    only reachable by signups that got past the first. A test asserting the refusal path
    calls this with `succeeds=False`.
    """
    runtime = getattr(app.state, STATE_ATTRIBUTE)
    assert isinstance(runtime, AccountsRuntime)
    setattr(
        app.state,
        STATE_ATTRIBUTE,
        replace(
            runtime,
            turnstile=TurnstileVerifier(
                httpx2.AsyncClient(transport=turnstile_transport(succeeds=succeeds)),
                "test-secret",
            ),
        ),
    )


STRIPE_WEBHOOK_SECRET = "whsec_test_secret_for_the_suite"
"""The signing secret the suite's application verifies webhooks against (§19.2).

A literal, and safely so: it is generated by nothing and reaches no Stripe account. What
it buys is that the webhook tests exercise the **real** verification path —
`stripe.Webhook.construct_event` over raw bytes — rather than a route with verification
disabled, which is the one part of that endpoint that must never be stubbed.
"""

ADMIN_API_SECRET = "admin-secret-for-the-suite"
"""The shared secret the machine-only seat-provisioning surface is signed with (§19.6)."""


def stripe_signature(
    payload: bytes,
    *,
    secret: str = STRIPE_WEBHOOK_SECRET,
    timestamp: int | None = None,
) -> str:
    """A `Stripe-Signature` header for `payload`, in Stripe's own scheme.

    HMAC-SHA256 over `f"{t}."` plus the **raw body bytes** — never a re-serialization,
    which could reorder keys and produce a different signature for identical content.
    Built here rather than mocked, so a change to the verification path fails loudly.
    """
    issued = int(time.time()) if timestamp is None else timestamp
    signed = hmac.new(
        secret.encode("utf-8"), f"{issued}.".encode() + payload, hashlib.sha256
    ).hexdigest()
    return f"t={issued},v1={signed}"


def admin_signature(
    body: bytes,
    *,
    method: str,
    target: str,
    secret: str = ADMIN_API_SECRET,
    timestamp: int | None = None,
) -> str:
    """An `X-Eulen-Admin-Signature` header over one exact request: its method, its path and
    query (`target`, as sent), and its body (`eulen.security.signed_requests`).

    Written out rather than imported from the signer, for the reason `stripe_signature` is:
    a route that passed because both halves were wrong in the same way would prove nothing.
    """
    issued = int(time.time()) if timestamp is None else timestamp
    signed = hmac.new(
        secret.encode("utf-8"),
        f"{issued}.{method.upper()} {target}.".encode() + body,
        hashlib.sha256,
    ).hexdigest()
    return f"t={issued},v1={signed}"


CATALOGUED_CHAT_MODEL = "deepseek-flash"
"""The chat model `eulen/accounts/pricing/catalog.toml` prices, which the suite's application
runs as."""


def catalog_pricing(vendor: Vendor, usd_per_1000: str) -> PriceCatalog:
    """The shipped catalog plus a `[[vendor]]` block for `vendor`.

    A price can only be *introduced*, never overridden: the catalog resolves a vendor by the
    latest `effective_from` at or before the instant being priced, and this block is dated
    2020-01-01, so a vendor the shipped file already prices keeps the shipped price. It was
    written for Firecrawl when that vendor had no contract price and its charging code still
    had to be reachable (§18.3); Firecrawl has been priced in the shipped catalog since
    2026-09-27, so passing it here is now inert.
    """
    entry = (
        "\n[[vendor]]\n"
        f'vendor = "{vendor.value}"\n'
        'effective_from = "2020-01-01T00:00:00Z"\n'
        f'usd_per_1000 = "{usd_per_1000}"\n'
        'source = "the test suite"\n'
        'evidence = "none: a test price"\n'
    )
    return parse(CATALOG_PATH.read_text(encoding="utf-8") + entry)


@pytest.fixture
def api_settings(postgres_url: str, redis_url: str) -> AppSettings:
    """`test`-profile settings pointed at the real Postgres and the real Redis.

    Both are real services rather than stubs (§29.3). The authorization dependency is
    not exercisable without either: it reads and writes `users` on the first request of
    every account, and it counts §6.4's rate limit in Redis so the limit holds across
    processes.

    The Stripe **webhook secret** and the admin secret are supplied; the Stripe **API
    key** deliberately is not. That split is the point: §29.3 exercises Stripe against
    recorded fixtures rather than a live sandbox in CI, so the suite verifies real
    signatures over real payloads while every outbound call to Stripe stays unreachable
    — a test that could reach the processor is a test that can charge someone.
    """
    return load_settings(Environment.TEST).model_copy(
        update={
            "database_url": postgres_url,
            "redis_url": redis_url,
            "stripe_webhook_secret": STRIPE_WEBHOOK_SECRET,
            "admin_api_secret": ADMIN_API_SECRET,
            # The catalogued chat model, as every deployment configures one: a turn's charge
            # is priced from it (`eulen.accounts.pricing`). No route is configured, so nothing
            # reaches a provider unless a test installs one.
            "inference_model": CATALOGUED_CHAT_MODEL,
        }
    )


@pytest.fixture
async def api_app(
    api_settings: AppSettings, identity: StubIdentityProvider, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[FastAPI]:
    """The real application, on an empty schema, authenticating through the stub.

    The runtime is swapped *after* the lifespan has built the real one, so what is
    replaced is exactly the two collaborators that reach a third party -- the identity
    provider and Turnstile. The database, the rate limiter and the correlation
    thresholds are the ones `create_app` assembled from settings, which is what makes
    these tests exercise the wiring rather than a rebuilt copy of it.

    The stub's request counts are emptied with the schema. Nearly every test signs in as the
    same subject, so a fast worker otherwise spends one minute's limit across several tests, and
    the next is refused with a `429`.

    An account agrees to the texts the moment it is made (`agreed`): the step every person takes
    after signing up, recorded as the application records it, so each test does not repeat it.
    """

    async def agreed(session: AsyncSession, *, subject: str, **signup: Any) -> User:
        user = await create_account(session, subject=subject, **signup)
        if subject not in identity.not_agreed:
            await consent.accept(session, user.id, language=user.preferred_language)
        return user

    monkeypatch.setattr("eulen.accounts.dependencies.create_account", agreed)
    database = Database(api_settings)
    try:
        await truncate_all(database)
    finally:
        await database.dispose()
    connection = RedisConnection(api_settings)
    try:
        counts = namespaced_key(KeyRole.CACHE, RATE_LIMIT_SEGMENT, "principal", "stub", "*")
        async for key in connection.client.scan_iter(match=counts):
            await connection.client.delete(key)
    finally:
        await connection.close()

    app = create_app(api_settings)
    async with app.router.lifespan_context(app):
        runtime = getattr(app.state, STATE_ATTRIBUTE)
        assert isinstance(runtime, AccountsRuntime)
        setattr(app.state, STATE_ATTRIBUTE, replace(runtime, identity=identity))
        set_turnstile(app, succeeds=True)
        yield app


@pytest.fixture
async def api(api_app: FastAPI) -> AsyncIterator[httpx2.AsyncClient]:
    """A client against `api_app`.

    An ASGI transport rather than `TestClient`, because the suite is async: `TestClient`
    drives the application through a blocking portal, which cannot be called from inside
    a running event loop without deadlocking one of them.
    """
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=api_app), base_url="http://testserver"
    ) as client:
        yield client


@pytest.fixture
def now() -> datetime:
    """One instant, so a test asserting on ordering is not racing the clock."""
    return datetime.now(UTC)


@pytest.fixture
async def subscribe(api_app: FastAPI) -> Callable[..., Awaitable[Subscription]]:
    """Put an account on a plan, the way a Stripe webhook would (§19.2).

    Through `transition` rather than by inserting a row, so every test that needs a
    paying student also exercises the audit row and the Track A outbox event that §19.5
    and §23.3 require to be written in the same transaction. A fixture that reached
    around those would let them rot.
    """
    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    assert isinstance(runtime, AccountsRuntime)

    async def apply(
        user_id: uuid.UUID,
        tier: Tier,
        status: SubscriptionStatus = SubscriptionStatus.ACTIVE,
        reason: TransitionReason = TransitionReason.CHECKOUT,
        stripe_customer_id: str | None = None,
    ) -> Subscription:
        async with runtime.database.session() as session:
            subscription = await transition(
                session,
                user_id,
                tier=tier,
                status=status,
                reason=reason,
                at=datetime.now(UTC),
                billing_interval=BillingInterval.YEAR,
                stripe_customer_id=stripe_customer_id,
            )
            session.expunge_all()
            return subscription

    return apply


@pytest.fixture
def emails_are_written(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """Fail a test in which the deliverer could not write a notification's email.

    `Notifier.deliver` logs that and keeps the row rather than failing its sender
    (`eulen/services/notifications.py`); a sender's own tests are where the drift is a defect.
    Used with `tests/eulen/services/written.py`'s `WritingMailer`."""
    yield
    unwritten = [
        record
        for record in caplog.records
        if record.getMessage().startswith("Notification email could not be written")
    ]
    assert not unwritten, [record.exc_text for record in unwritten]
