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

SWEEP_REFERENCE_CONNECTIONS: Final = "sweep_reference_connections"
"""The `due_work.kind` of the sweep that ends connections belonging to deleted accounts."""

REFERENCE_CONNECTION_SWEEP_INTERVAL: Final = timedelta(hours=6)
"""How often. The account-deletion hook removes a student's connections when they delete their
account; this finds the ones that hook never saw (accounts deleted before it existed, or a
deletion whose hook failed), so it is slow on purpose."""


async def ensure_workspace_schedules(database: Database, now: datetime) -> None:
    """Make sure each recovery sweep has a pending row.

    Due at one interval rather than immediately: a fresh deployment has nothing to recover.
    """
    for kind, interval in (
        (SWEEP_EXPORTS, EXPORT_SWEEP_INTERVAL),
        (SWEEP_REFERENCE_CONNECTIONS, REFERENCE_CONNECTION_SWEEP_INTERVAL),
    ):
        async with database.session() as session:
            inserted = await DueWorkRepository(session).ensure_scheduled(
                kind, now + interval, reference=kind
            )
        if inserted:
            logger.info("System schedule created", extra={"due_work_kind": kind})


__all__ = [
    "EXPORT_SWEEP_INTERVAL",
    "REFERENCE_CONNECTION_SWEEP_INTERVAL",
    "SWEEP_EXPORTS",
    "SWEEP_REFERENCE_CONNECTIONS",
    "ensure_workspace_schedules",
]
