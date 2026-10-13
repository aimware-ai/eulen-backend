"""The workspace's recurring system schedules (§24.4), in a module the scheduler can import.

Kept apart from `eulen/workspace/jobs.py`, which imports the ingestion pipeline: the scheduler
process installs no document-processing stack (`Procfile`), and seeding a schedule must not
depend on one.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Final

from eulen.data.engine import Database
from eulen.data.scheduling import DueWorkRepository

logger = logging.getLogger(__name__)

SWEEP_EXPORTS: Final = "sweep_exports"
"""The `due_work.kind` of the export recovery sweep, and its own system-owned reference."""

EXPORT_SWEEP_INTERVAL: Final = timedelta(minutes=5)
"""How often exports are looked at. A student waiting on a stalled export waits at most this on
top of the grace period; nothing is wrong between sweeps that a poll does not already show."""


async def ensure_workspace_schedules(database: Database, now: datetime) -> None:
    """Make sure the export recovery sweep has a pending row.

    Due at one interval rather than immediately: a fresh deployment has no export to recover.
    """
    async with database.session() as session:
        inserted = await DueWorkRepository(session).ensure_scheduled(
            SWEEP_EXPORTS, now + EXPORT_SWEEP_INTERVAL, reference=SWEEP_EXPORTS
        )
    if inserted:
        logger.info("System schedule created", extra={"due_work_kind": SWEEP_EXPORTS})


__all__ = ["EXPORT_SWEEP_INTERVAL", "SWEEP_EXPORTS", "ensure_workspace_schedules"]
