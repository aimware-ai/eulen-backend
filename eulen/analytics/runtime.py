"""The per-process analytics collaborators, assembled once (§23, §25.4).

One dataclass built in the application's lifespan and read off `app.state`, like every
other runtime. The Track A sender and the account-export surface both need a database and
an HTTP client, and rebuilding either per request would open a connection pool on a
machine-only endpoint that is called nightly.

**The two secrets here are different credentials for different counterparties**, and
keeping them apart is the point. `track_a_shared_secret` signs the outbound feed and
authenticates §23.4's reconciliation reads — Track A holds it. `admin_api_secret`
authenticates §25.4's account export — an Aimware operator holds it, and it is the same
credential §19.6's provisioning surface already uses. One secret for both would give
Track A the ability to extract a student's complete record.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from arq import ArqRedis
from fastapi import Request

from config.base import AppSettings
from eulen.accounts.events.streams import AnalyticsStreams
from eulen.analytics.sender import OutboxSender
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.security.ratelimit import RateLimiter

STATE_ATTRIBUTE: Final = "analytics"
"""Where the runtime lives on `app.state`."""


@dataclass(frozen=True, slots=True)
class AnalyticsRuntime:
    """Everything §23 and §25.4's surfaces need, built once per process."""

    database: Database
    storage: ObjectStorage
    streams: AnalyticsStreams
    sender: OutboxSender
    track_a_secret: str | None
    """§23.2's HMAC key, and §23.4's reconciliation credential. `None` means the feed and
    its counterpart are both unavailable — never open (§32.44)."""

    admin_secret: str | None
    """§25.4's operator credential. `None` means the account-export surface is refused
    outright, which is the correct posture for a deployment that performs no bulk-PII
    operations: it should not have to carry a credential that can assemble one."""

    queue: ArqRedis | None = None
    """Where an account export is dispatched, or `None` where no broker is reachable."""

    queue_of: Callable[[str], str] | None = None
    """Which queue a job is registered on — `eulen.worker.queue_of`, injected for the reason
    `ChatRuntime.queue_of` gives: the worker registers this package's jobs, so importing its
    registry here would be a cycle (`EULEN_MODULAR_MONOLITH.md` §4.3, B1)."""

    limiter: RateLimiter | None = None
    """§23.4's "machine-only, rate-limited", enforced by the same limiter the rest of the API
    uses (`eulen.security.ratelimit`).

    `None` only where the application has no Redis connection at all, which is the state a
    local checkout starts in. A surface with no limiter refuses rather than serving unbounded
    — an unavailable control is never an open one (§32.44, §21.1) — which is the same posture
    an absent secret already gets."""

    reconciliation_rate_limit_per_minute: int = 120
    """How many reconciliation reads one caller may make in a minute (`config.base`), read
    here rather than off `settings` so the number a route enforces is the one this process
    was built with."""

    account_export_rate_limit_per_minute: int = 30
    """The export surface's own window, for `reconciliation_rate_limit_per_minute`'s reason."""


def runtime_of(request: Request) -> AnalyticsRuntime:
    runtime = getattr(request.app.state, STATE_ATTRIBUTE, None)
    if not isinstance(runtime, AnalyticsRuntime):  # pragma: no cover — wiring defect
        raise RuntimeError(
            "The analytics runtime is not registered on this application; "
            "`create_app` builds it in the lifespan."
        )
    return runtime


def build_analytics_runtime(
    settings: AppSettings,
    database: Database,
    storage: ObjectStorage,
    streams: AnalyticsStreams,
    sender: OutboxSender,
    queue: ArqRedis | None,
    queue_of: Callable[[str], str] | None,
    limiter: RateLimiter | None,
) -> AnalyticsRuntime:
    """Assemble §23's collaborators from the settings surface."""
    return AnalyticsRuntime(
        database=database,
        storage=storage,
        streams=streams,
        sender=sender,
        track_a_secret=settings.track_a_shared_secret,
        admin_secret=settings.admin_api_secret,
        queue=queue,
        queue_of=queue_of,
        limiter=limiter,
        reconciliation_rate_limit_per_minute=(
            settings.analytics_reconciliation_rate_limit_per_minute
        ),
        account_export_rate_limit_per_minute=(
            settings.analytics_account_export_rate_limit_per_minute
        ),
    )


__all__ = [
    "STATE_ATTRIBUTE",
    "AnalyticsRuntime",
    "build_analytics_runtime",
    "runtime_of",
]
