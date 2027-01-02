"""The platform analytics block's manifest (`EULEN_MODULAR_MONOLITH.md` §5).

The Tinybird streams, the signed one-way feed to Track A and its reconciliation counterpart, the
operational metrics and the account export (§23, §25.3, §25.4). Every route it serves is
machine-only, so it publishes none.
"""

from __future__ import annotations

from typing import Final

from eulen.analytics.jobs import (
    deliver_memory_events,
    deliver_outbound_events,
    ensure_analytics_schedules,
    reconcile_cost_ledger,
    roll_usage_windows,
    run_account_export,
    snapshot_health,
)
from eulen.analytics.router import router as internal_router
from eulen.blocks import BlockManifest, JobQueue, QueuedJob

MANIFEST: Final = BlockManifest(
    name="analytics",
    internal_routes=(internal_router,),
    jobs=(
        QueuedJob(deliver_outbound_events, JobQueue.SCHEDULED),
        QueuedJob(deliver_memory_events, JobQueue.SCHEDULED),
        QueuedJob(snapshot_health, JobQueue.SCHEDULED),
        QueuedJob(roll_usage_windows, JobQueue.SCHEDULED),
        QueuedJob(reconcile_cost_ledger, JobQueue.SCHEDULED),
        QueuedJob(run_account_export, JobQueue.LONG_RUNNING),
    ),
    # §23.3's outbox drain, §25.3's metrics and §4.5's usage rollups, all due immediately: an
    # outbox holding pending rows should drain on the first poll after a deploy rather than half a
    # minute later, and a fresh deployment's first health snapshot is the one that proves the
    # pipeline works at all.
    schedules=(ensure_analytics_schedules,),
    # The stream's own settings — the API URL, the token and the four datasources — are the
    # kernel's now, read by `accounts.events` (B3); a field no block claims is the kernel's (§5.1).
    settings=frozenset(
        {
            "analytics_account_export_rate_limit_per_minute",
            "analytics_reconciliation_rate_limit_per_minute",
            "track_a_shared_secret",
            "track_a_webhook_url",
        }
    ),
    # Imported: the tables the account export reads directly. Handed in: the rows agent,
    # workspace, billing, retention and kit contribute to it (D6).
    needs=frozenset(
        {"agent", "billing", "chat", "kit", "knowledge", "memory", "retention", "workspace"}
    ),
)
