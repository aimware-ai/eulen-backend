"""The scheduled disposable-domain list refresh (§5.1, §24.1, §24.4).

§24.1 puts "disposable-domain list refresh" in the scheduled class, and §24.4 gives the
system exactly one scheduling mechanism: a durable row in `due_work` with a
`next_run_at`, claimed by the dispatcher and handed to a worker. No cron, no periodic
scheduler.

**The job schedules its own successor before it does any work**, and that ordering is
the point. The dispatcher deletes a row once it has been enqueued (`DueWorkRepository`
does not resurrect rows — recurrence re-inserts), so a job that scheduled its next run at
the *end* would lose the schedule entirely on a failure that exhausted ARQ's retries.
Scheduling first means the worst case is a skipped refresh, not a refresh that never
happens again.

**A failed fetch leaves the stored list alone.** A list that emptied itself because an
endpoint was rate-limited would silently disarm the signal, which is worse than a stale
one — so `fetch_domain_list` refuses an empty parse and this job lets the exception
reach ARQ's retry (§24.3).

**Idempotent, as §24.3 requires of every job.** Running it twice replaces the same set
with the same set, and the successor insert is `ON CONFLICT DO NOTHING`.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx2

from config.base import AppSettings
from eulen.data.engine import Database
from eulen.data.scheduling import DueWorkRepository
from eulen.security.email_domains import (
    DisposableDomainRepository,
    fetch_domain_list,
)

logger = logging.getLogger(__name__)

REFRESH_DISPOSABLE_DOMAINS: Final = "refresh_disposable_domains"
"""The job's name.

The same string in three places by necessity — the ARQ registry, the `due_work.kind`
column the dispatcher enqueues by, and the `reference` that makes the recurring row
unique — so it is a constant rather than three literals that can drift apart.
"""

CONTEXT_DATABASE: Final = "database"
CONTEXT_HTTP: Final = "http"
CONTEXT_SETTINGS: Final = "settings"
"""Keys under which the worker's startup hook parks the collaborators a job needs.

ARQ passes one `ctx` dict to every job and builds it itself, so there is no constructor
to inject through; naming the keys here keeps the worker and the jobs agreeing on them.
"""


async def refresh_disposable_domains(ctx: dict[str, Any]) -> int:
    """Fetch the maintained list and make the stored blocklist match it.

    Returns how many domains the list now holds, which is what ARQ records as the job's
    result and what makes "the refresh ran and changed nothing" distinguishable from
    "the refresh ran" in the worker's own log.
    """
    database: Database = ctx[CONTEXT_DATABASE]
    client: httpx2.AsyncClient = ctx[CONTEXT_HTTP]
    settings: AppSettings = ctx[CONTEXT_SETTINGS]

    interval = timedelta(hours=settings.disposable_domain_refresh_hours)
    async with database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            REFRESH_DISPOSABLE_DOMAINS,
            datetime.now(UTC) + interval,
            reference=REFRESH_DISPOSABLE_DOMAINS,
        )

    domains = await fetch_domain_list(client, settings.disposable_domain_list_url)

    async with database.session() as session:
        stored = await DisposableDomainRepository(session).replace(domains)

    logger.info("Disposable-domain list refreshed", extra={"domain_count": stored})
    return stored


async def ensure_system_schedules(database: Database, now: datetime) -> None:
    """Make sure every recurring platform schedule has a pending row (§24.4).

    Called by the dispatcher at startup. It is a bootstrap *and* a self-heal: the first
    deploy has no row at all, and a row lost to a job that exhausted its retries comes
    back on the next restart rather than staying gone until someone notices the list is
    a year old.

    Due immediately on insert. The alternative — due one interval from now — would mean
    a fresh deployment ran with an empty blocklist for a day, and §5.1's signal is
    cheapest to have on the first signup rather than the thousandth.
    """
    async with database.session() as session:
        inserted = await DueWorkRepository(session).ensure_scheduled(
            REFRESH_DISPOSABLE_DOMAINS,
            now,
            reference=REFRESH_DISPOSABLE_DOMAINS,
        )
    if inserted:
        logger.info(
            "System schedule created",
            extra={"due_work_kind": REFRESH_DISPOSABLE_DOMAINS},
        )
