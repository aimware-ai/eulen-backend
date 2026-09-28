"""The scheduled sweep that closes what metered work leaves open (§11.3, §18.5, §24.4).

Two kinds of open state outlive the work that made them, and both are credits a student
cannot spend until something closes them:

- **A turn's retention.** A settled chat turn keeps credits back for its memory judge and
  title (§11.3). They run after the answer and charge against it; what they leave is
  returned once `auxiliary_retention_seconds` has passed — here.
- **A stranded hold.** A process that dies mid-action leaves its hold open. Nothing this
  product runs outlives `metering_concurrency_lease_seconds`, so a hold still open past it
  will never be closed by its work; it is released in full, whatever it had recorded
  becoming Eulen's (`CreditService.release_stranded`).

**The job schedules its successor before it does any work** (§24.4), for the reason
`security/jobs.py` records: a job that exhausted its retries must cost one skipped sweep,
never the schedule. **Idempotent**: both closures lock the action's row and act only on
the state they expect.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from eulen.accounts.credits import CreditService
from eulen.data.engine import Database
from eulen.data.scheduling import DueWorkRepository
from eulen.security.jobs import CONTEXT_DATABASE

logger = logging.getLogger(__name__)

SWEEP_HOLDS: Final = "sweep_holds"
"""The job's name — the ARQ registry, `due_work.kind`, and the recurring row's
`reference`."""

SWEEP_INTERVAL: Final = timedelta(minutes=5)
"""How often the sweep runs: a retention is returned within five minutes of its expiry,
and a stranded hold within five minutes of its lease."""

CONTEXT_METERING: Final = "metering"
"""Key under which the worker parks the process's `CreditService`."""


async def sweep_holds(ctx: dict[str, Any]) -> str:
    """Return expired retentions and release stranded holds, then schedule the next sweep."""
    metering: CreditService = ctx[CONTEXT_METERING]
    database: Database = ctx[CONTEXT_DATABASE]
    now = datetime.now(UTC)
    async with database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            SWEEP_HOLDS, now + SWEEP_INTERVAL, reference=SWEEP_HOLDS
        )
    closed = await metering.close_retentions(now)
    released = await metering.release_stranded(now)
    if closed or released:
        logger.info(
            "Metering holds swept",
            extra={"retentions_closed": closed, "holds_released": released},
        )
    return f"retentions_closed={closed} holds_released={released}"


async def ensure_accounts_schedules(database: Database, now: datetime) -> None:
    """Make sure the hold sweep has a pending row (§24.4). Due immediately, so a restart
    after an incident returns what the incident stranded at once."""
    async with database.session() as session:
        inserted = await DueWorkRepository(session).ensure_scheduled(
            SWEEP_HOLDS, now, reference=SWEEP_HOLDS
        )
    if inserted:
        logger.info("System schedule created", extra={"due_work_kind": SWEEP_HOLDS})


__all__ = [
    "CONTEXT_METERING",
    "SWEEP_HOLDS",
    "SWEEP_INTERVAL",
    "ensure_accounts_schedules",
    "sweep_holds",
]
