"""The scheduled disposable-domain refresh (§5.1, §24.1, §24.3, §24.4).

Two properties carry this job, and both are about what happens when it goes wrong:

- **It schedules its successor before it does any work.** The dispatcher deletes a row
  once it has been enqueued, so a job that scheduled its next run at the end would lose
  the schedule entirely on a failure that exhausted ARQ's retries. Scheduling first makes
  the worst case a skipped refresh rather than a refresh that never happens again.
- **A failed fetch leaves the stored list alone.** A blocklist that emptied itself
  because an endpoint was rate-limited is a signal that failed invisibly.

Plus §24.3's standing requirement: every job is idempotent, because at-least-once
execution is assumed.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import Environment, load_settings
from config.base import AppSettings
from eulen.data.engine import Database
from eulen.data.scheduling import DueWork
from eulen.security.email_domains import (
    DisposableDomain,
    DisposableDomainRepository,
    UnusableDomainListError,
)
from eulen.security.jobs import (
    CONTEXT_DATABASE,
    CONTEXT_HTTP,
    CONTEXT_SETTINGS,
    REFRESH_DISPOSABLE_DOMAINS,
    ensure_system_schedules,
    refresh_disposable_domains,
)

LIST_BODY = "mailinator.com\nguerrillamail.com\n"


def _context(
    database: Database,
    handler: Callable[[httpx2.Request], httpx2.Response],
    settings: AppSettings | None = None,
) -> dict[str, Any]:
    return {
        CONTEXT_DATABASE: database,
        CONTEXT_HTTP: httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
        CONTEXT_SETTINGS: settings if settings is not None else load_settings(Environment.TEST),
    }


async def _rows(session: AsyncSession, model: Any) -> list[Any]:
    return list((await session.execute(select(model))).scalars().all())


# ------------------------------------------------------------------ the bootstrap ---


async def test_the_recurring_row_is_created_at_scheduler_startup(
    database: Database, session: AsyncSession
) -> None:
    """§24.4's system-owned rows convention: platform maintenance shares the one
    scheduling mechanism rather than getting a second."""
    await ensure_system_schedules(database, datetime.now(UTC))

    rows = await _rows(session, DueWork)
    assert len(rows) == 1
    assert rows[0].kind == REFRESH_DISPOSABLE_DOMAINS
    assert rows[0].reference == REFRESH_DISPOSABLE_DOMAINS
    assert rows[0].owner_user_id is None


async def test_the_bootstrap_is_idempotent(database: Database, session: AsyncSession) -> None:
    """Two replicas racing at boot insert one row between them (§30.1 sizes the
    scheduler at one to two, safe by construction)."""
    now = datetime.now(UTC)
    await ensure_system_schedules(database, now)
    await ensure_system_schedules(database, now + timedelta(hours=1))

    assert len(await _rows(session, DueWork)) == 1


async def test_the_first_run_is_due_immediately(database: Database, session: AsyncSession) -> None:
    """A fresh deployment would otherwise run with an empty blocklist for a day, and
    §5.1's signal is cheapest to have on the first signup rather than the thousandth."""
    now = datetime.now(UTC)
    await ensure_system_schedules(database, now)

    assert (await _rows(session, DueWork))[0].next_run_at == now


# --------------------------------------------------------------------- the refresh ---


async def test_the_job_stores_the_fetched_list(database: Database, session: AsyncSession) -> None:
    stored = await refresh_disposable_domains(
        _context(database, lambda _r: httpx2.Response(200, text=LIST_BODY))
    )

    assert stored == 2
    assert {row.domain for row in await _rows(session, DisposableDomain)} == {
        "mailinator.com",
        "guerrillamail.com",
    }


async def test_the_job_schedules_its_successor_before_working(
    database: Database, session: AsyncSession
) -> None:
    """The ordering that keeps a recurring schedule alive across a failure.

    Asserted through a handler that fails *after* the successor would have been
    scheduled: if the scheduling happened at the end, this row would not exist.
    """
    with pytest.raises(UnusableDomainListError):
        await refresh_disposable_domains(
            _context(database, lambda _r: httpx2.Response(200, text="<html>404</html>"))
        )

    rows = await _rows(session, DueWork)
    assert len(rows) == 1
    assert rows[0].kind == REFRESH_DISPOSABLE_DOMAINS


async def test_the_successor_is_due_one_interval_later(
    database: Database, session: AsyncSession
) -> None:
    settings = load_settings(Environment.TEST).model_copy(
        update={"disposable_domain_refresh_hours": 6}
    )
    before = datetime.now(UTC)

    await refresh_disposable_domains(
        _context(database, lambda _r: httpx2.Response(200, text=LIST_BODY), settings)
    )

    scheduled = (await _rows(session, DueWork))[0].next_run_at
    assert before + timedelta(hours=6) <= scheduled <= datetime.now(UTC) + timedelta(hours=6)


async def test_a_failed_fetch_leaves_the_stored_list_alone(
    database: Database, session: AsyncSession
) -> None:
    """A stale blocklist is a weaker signal; an emptied one is no signal at all."""
    async with database.session() as seeding:
        await DisposableDomainRepository(seeding).replace(["already-known.com"])

    with pytest.raises(httpx2.HTTPError):
        await refresh_disposable_domains(_context(database, lambda _r: httpx2.Response(503)))

    assert {row.domain for row in await _rows(session, DisposableDomain)} == {"already-known.com"}


async def test_running_the_job_twice_is_idempotent(
    database: Database, session: AsyncSession
) -> None:
    """§24.3: at-least-once execution is assumed, so a retry must produce one outcome."""

    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, text=LIST_BODY)

    assert await refresh_disposable_domains(_context(database, handler)) == 2
    assert await refresh_disposable_domains(_context(database, handler)) == 2

    assert len(await _rows(session, DisposableDomain)) == 2
    assert len(await _rows(session, DueWork)) == 1


async def test_the_list_url_comes_from_the_configuration_surface(
    database: Database,
) -> None:
    """§32.66: nothing outside `config/` reads the environment, and the maintained list
    is a URL a deployment can point elsewhere."""
    requested: list[str] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requested.append(str(request.url))
        return httpx2.Response(200, text=LIST_BODY)

    settings = load_settings(Environment.TEST).model_copy(
        update={"disposable_domain_list_url": "https://elsewhere.test/list.conf"}
    )
    await refresh_disposable_domains(_context(database, respond, settings))

    assert requested == ["https://elsewhere.test/list.conf"]


def test_the_default_list_url_is_a_real_maintained_list() -> None:
    """A default rather than a required variable, because the list is a *signal* and
    never a rejection (§5.1): a deployment that never sets it still gets one."""
    url = load_settings(Environment.TEST).disposable_domain_list_url

    assert url.startswith("https://")
    assert "disposable" in url
