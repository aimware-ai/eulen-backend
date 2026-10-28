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
from eulen.blocks import BlockManifest

MANIFEST: Final = BlockManifest(
    name="analytics",
    internal_routes=(internal_router,),
    jobs=(
        deliver_outbound_events,
        deliver_memory_events,
        snapshot_health,
        roll_usage_windows,
        reconcile_cost_ledger,
        run_account_export,
    ),
    # §23.3's outbox drain, §25.3's metrics and §4.5's usage rollups, all due immediately: an
    # outbox holding pending rows should drain on the first poll after a deploy rather than half a
    # minute later, and a fresh deployment's first health snapshot is the one that proves the
    # pipeline works at all.
    schedules=(ensure_analytics_schedules,),
    settings=frozenset(
        {
            "analytics_account_export_rate_limit_per_minute",
            "analytics_api_url",
            "analytics_cost_ledger_datasource",
            "analytics_memory_events_datasource",
            "analytics_reconciliation_rate_limit_per_minute",
            "analytics_retrieval_datasource",
            "analytics_token",
            "analytics_usage_rollup_datasource",
            "track_a_shared_secret",
            "track_a_webhook_url",
        }
    ),
)
